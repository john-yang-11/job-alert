"""Check community internship repos (see SOURCES) for new Summer 2027 US
listings and alert via Discord.

Runs every 30 min on GitHub Actions (see .github/workflows/check.yml).
State (seen listing IDs + ETag) lives in state/ and is committed back by the workflow.

Env vars:
  DISCORD_WEBHOOK_URL  channel webhook URL (if missing, runs in dry-run mode)
  WATCHLIST_CSV_URL    optional: published-to-web CSV URL of a Google Sheet;
                       falls back to watchlist.txt next to this script
"""

import csv
import io
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

# Windows consoles default to cp1252, which can't print the emoji in dry-run output
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Community internship repos to watch. Both publish the same listings.json schema
# (id/company_name/title/url/active/is_visible); we read them in one pass and
# dedup across them.
# Only Summer 2027 is tracked (see is_target_season below). SimplifyJobs opened
# its Summer2027 repo some time before 2026-07-31 and is back in; it is by far
# the larger feed (~14.6k listings vs ~330) and at the time it was re-added it
# carried 16 Summer-2027 watchlist matches the CSCareers repo did not have.
SOURCES = [
    ("Simplify", "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json"),
    ("CSCareers", "https://raw.githubusercontent.com/vanshb03/Summer2027-Internships/dev/.github/scripts/listings.json"),
]

ROOT = Path(__file__).parent
STATE_DIR = ROOT / "state"
SEEN_FILE = STATE_DIR / "seen.json"
ETAGS_FILE = STATE_DIR / "etags.json"   # {source_name: etag}
# Durable copy of the last alert, one per lane. The two workflows commit to the
# same repo, so a file both of them wrote would be the one place their rebases
# could collide -- same reason the priority lane has its own seen-file.
ALERT_FILE = STATE_DIR / "latest_alert.json"
PRIORITY_ALERT_FILE = STATE_DIR / "latest_alert_priority.json"
WATCHLIST_FILE = ROOT / "watchlist.txt"
# Every match, kept long enough for the once-a-day sheet sync to read it. The
# alert path is fire-and-forget -- a listing is announced and then only its id
# survives, in the seen-file -- so sheet_sync.py had no way to learn what was
# found between its runs. Both lanes append here; sheet_sync.py only reads.
FOUND_LOG = STATE_DIR / "found_log.json"
FOUND_LOG_MAX = 2000         # newest-last ring buffer; ~a month of matches

DISCORD_MSG_LIMIT = 2000     # Discord hard limit per message
# Alert on every new Summer 2027 US listing, not just watchlist companies.
# Set ALERT_ALL=0 to go back to watchlist-only.
ALERT_ALL = os.environ.get("ALERT_ALL", "1") != "0"

# local runs: load KEY=VALUE lines from a git-ignored .env (GitHub Actions uses secrets)
_env_file = ROOT / ".env"
if _env_file.exists():
    for _line in _env_file.read_text(encoding="utf-8-sig").splitlines():
        if "=" in _line and not _line.lstrip().startswith("#"):
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())


def clean_keyword(raw: str) -> str:
    # drop parenthetical notes like "(JSIP)jane street" -> "jane street"
    return re.sub(r"\([^)]*\)", "", raw).strip()


def load_watchlist() -> list[str]:
    csv_url = os.environ.get("WATCHLIST_CSV_URL")
    if csv_url:
        resp = requests.get(csv_url, timeout=30)
        resp.raise_for_status()
        rows = list(csv.reader(io.StringIO(resp.text)))
        # first column of each row; skip a header row if it looks like one
        keywords = []
        for i, row in enumerate(rows):
            if not row or not row[0].strip():
                continue
            cell = clean_keyword(row[0])
            if not cell:
                continue
            if i == 0 and any(w in cell.lower() for w in ("company", "keyword", "watchlist", "name")):
                continue
            keywords.append(cell)
        return keywords
    if WATCHLIST_FILE.exists():
        lines = WATCHLIST_FILE.read_text(encoding="utf-8").splitlines()
        cleaned = (clean_keyword(l) for l in lines if l.strip() and not l.strip().startswith("#"))
        return [k for k in cleaned if k]
    return []


def matches(listing: dict, keywords: list[str]) -> bool:
    # whole-word match so "visa" doesn't hit "TelevisaUnivision"
    haystack = f"{listing.get('company_name', '')} {listing.get('title', '')}".lower()
    return any(re.search(rf"\b{re.escape(kw.lower())}\b", haystack) for kw in keywords)


# --- Season / location rules: only Summer 2027, only US roles ---------------
TARGET_SEASON = "summer"
TARGET_YEAR = "2027"

US_STATE_ABBRS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS",
    "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC", "PR",
}
NON_US_HINTS = (
    "canada", "united kingdom", "england", "scotland", "wales", "ireland",
    "india", "germany", "france", "spain", "italy", "netherlands", "poland",
    "mexico", "brazil", "china", "japan", "singapore", "australia",
    "new zealand", "switzerland", "sweden", "norway", "denmark", "finland",
    "austria", "belgium", "portugal", "israel", "united arab emirates",
    "philippines", "vietnam", "indonesia", "malaysia", "thailand", "korea",
    "taiwan", "hong kong", "argentina", "chile", "colombia", "peru", "egypt",
    "south africa", "nigeria", "kenya", "romania", "ukraine", "russia",
    "turkey", "greece", "czech", "hungary", "pakistan", "bangladesh",
    # Latin America beyond the big three above. Mastercard's campus board is
    # mostly these, and without them "San-Jose-Costa-Rica" reads as US: the
    # hints miss it, then the trailing token isn't a state abbreviation, so it
    # falls through to the "unrecognized defaults to US" rule.
    # Deliberately omitting Panama and Jamaica -- Panama City FL and Jamaica NY
    # are real US locations, and a hint beats a state check in _is_us_text.
    "costa rica", "dominican republic", "el salvador", "guatemala",
    "honduras", "nicaragua", "uruguay", "paraguay", "bolivia", "ecuador",
    "venezuela",
    # Seen on current intern postings with no hint to catch them.
    "bulgaria", "croatia", "serbia", "slovakia", "slovenia", "lithuania",
    "latvia", "estonia", "luxembourg", "iceland", "morocco", "tunisia",
    "qatar", "saudi arabia", "jordan", "lebanon", "sri lanka", "nepal",
    "cambodia", "kazakhstan", "manila",
)

US_STATE_NAMES = (
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "hawaii", "idaho", "illinois",
    "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine", "maryland",
    "massachusetts", "michigan", "minnesota", "mississippi", "missouri",
    "montana", "nebraska", "nevada", "new hampshire", "new jersey",
    "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "west virginia", "wisconsin", "wyoming", "puerto rico",
    # Deliberately not "georgia": the country collides with the state, and the
    # state's own cities (Atlanta, Savannah) carry the signal anyway.
)

# Bare foreign city names, for postings that give a city and nothing else.
#
# Kept short and one-sided on purpose. Being wrong in the non-US direction
# drops a real US posting silently, which is the failure this file keeps being
# fixed for; being wrong the other way costs one noisy alert. So a city is only
# listed when its US namesake is a village at most -- Prague OK is ~2,400
# people, Milan and Lodz smaller still.
#
# Deliberately excluded despite appearing in current board data: Berlin
# (Berlin CT, ~20k), Amsterdam (Amsterdam NY, ~18k), Warsaw (Warsaw IN, ~16k)
# and Dublin (Dublin CA and Dublin OH, both large). Those keep defaulting to US.
NON_US_CITIES = (
    "prague", "milano", "kuala lumpur", "lodz", "tianjin", "wuxi", "oslo",
    "sofia", "toronto", "mississauga", "longueuil", "bengaluru", "gurgaon",
    "shenzhen", "guangzhou", "hyderabad", "pune", "zurich", "munich",
    "stockholm", "copenhagen", "helsinki", "lisbon", "budapest", "bucharest",
)

# Word-boundary matching, not substring. "india" is a substring of "Indiana",
# so every Indiana posting whose location lacked a "US" token -- the ordinary
# "Indianapolis, Indiana" shape Greenhouse and friends emit -- was classified
# non-US and dropped without a trace.
_HINT_RE = re.compile(
    r"\b(" + "|".join(re.escape(h) for h in NON_US_HINTS + NON_US_CITIES) + r")\b",
    re.IGNORECASE,
)
_STATE_RE = re.compile(
    r"\b(" + "|".join(re.escape(n) for n in US_STATE_NAMES) + r")\b",
    re.IGNORECASE,
)


def _is_us_text(text: str) -> bool | None:
    """Classify one free-text location as US (True), non-US (False), or
    unrecognized (None). Handles both 'City, ST' and hyphenated
    'City-State-US' forms (Workday job paths use the latter)."""
    low = text.lower().replace("-", " ")
    if "united states" in low or re.search(r"\bus\b", low):
        return True
    if _HINT_RE.search(low):
        return False
    # Spelled-out state names count as a confident yes, not just the two-letter
    # codes. "Austin, Texas" used to fall through to the default-to-US rule,
    # which gave the right answer for the wrong reason and told us nothing.
    if _STATE_RE.search(low):
        return True
    last = re.split(r"[,\s]+", text.strip())[-1] if text.strip() else ""
    if last.upper() in US_STATE_ABBRS:
        return True
    return None


def is_us_location(locations: list[str], country: str = "") -> bool:
    """True unless there's a confident non-US signal. `country` (an ISO
    alpha-2/alpha-3 code or full name straight from a platform's own API), when
    given, is authoritative; otherwise falls back to free-text heuristics on
    `locations`. Unrecognized/missing input defaults to True -- a formatting
    quirk should never silently drop a real US posting."""
    if country:
        return country.strip().lower() in ("us", "usa", "united states", "united states of america")
    results = [_is_us_text(loc) for loc in locations if loc and loc.strip()]
    if any(r is True for r in results):
        return True
    if results and all(r is False for r in results):
        return False
    return True


def is_target_season(listing: dict) -> bool:
    """Only Summer 2027. Repo data doesn't reliably tag a year per-listing --
    e.g. vanshb03's cycle repo bundles Winter/Spring/Summer/Fall postings under
    one bare 'season' word with no year field -- so we trust the season word
    and only use an explicit year mention as a safety net to drop clearly
    stale listings."""
    terms = [t for t in (listing.get("terms") or []) if t and t.upper() != "N/A"]
    if not terms and listing.get("season"):
        terms = [str(listing["season"])]
    text = f"{' '.join(terms)} {listing.get('title', '')}".lower()
    if TARGET_SEASON not in text:
        return False
    years = re.findall(r"\b(?:19|20)\d{2}\b", text)
    return not years or TARGET_YEAR in years


SEASON_RANK = {"summer": 0, "fall": 1, "winter": 2, "spring": 3}


def content_key(listing: dict) -> str:
    """Cross-source dedup key: same real job in both repos gets the same key even
    though each repo assigns it a different id/url. Company + title, normalized."""
    c = re.sub(r"[^a-z0-9]", "", listing.get("company_name", "").lower())
    t = re.sub(r"[^a-z0-9]", "", listing.get("title", "").lower())
    return f"{c}|{t}"


def season(listing: dict) -> tuple[int, str]:
    """Return (sort_rank, display_label) — summer sorts first. Label prefers the
    term with its year (e.g. 'Summer 2026'); falls back to the title's season word."""
    terms = [t for t in (listing.get("terms") or []) if t and t.upper() != "N/A"]
    if not terms and listing.get("season"):   # CSCareers uses a bare season word
        terms = [str(listing["season"])]
    text = f"{' '.join(terms)} {listing.get('title', '')}".lower()
    for key in ("summer", "fall", "autumn", "winter", "spring"):
        if key in text:
            k = "fall" if key == "autumn" else key
            label = next((t for t in terms if k in t.lower()), k.capitalize())
            return SEASON_RANK[k], label
    return 9, (terms[0] if terms else "")


def format_listing(l: dict) -> str:
    # Discord: company, role as a masked link (no embed), then season
    line = f"**{l.get('company_name', '?')}** — [{l.get('title', '?')}]({l.get('url', '')})"
    label = season(l)[1]
    return f"{line} · {label}" if label else line


def format_listing_plain(l: dict) -> str:
    # Poke (text message): company, role, season — no URL
    line = f"{l.get('company_name', '?')} — {l.get('title', '?')}"
    label = season(l)[1]
    return f"{line} · {label}" if label else line


def send_discord(text: str) -> None:
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL")
    if not webhook_url:
        print("[dry-run] would send:\n" + text + "\n" + "-" * 40)
        return
    # chunk if over Discord's limit, splitting on listing boundaries where possible
    while text:
        if len(text) <= DISCORD_MSG_LIMIT:
            chunk, text = text, ""
        else:
            cut = text.rfind("\n", 0, DISCORD_MSG_LIMIT)
            if cut <= 0:
                cut = DISCORD_MSG_LIMIT
            chunk, text = text[:cut], text[cut:].lstrip("\n")
        # flags=4 (SUPPRESS_EMBEDS) stops Discord from unfurling each link into a preview card
        resp = requests.post(webhook_url, json={"content": chunk, "flags": 4}, timeout=30)
        if not resp.ok:
            print(f"Discord error {resp.status_code}: {resp.text}", file=sys.stderr)
            resp.raise_for_status()


def send_poke(text: str) -> None:
    key = os.environ.get("POKE_API_KEY")
    if not key:
        print("[poke dry-run] would send:\n" + text + "\n" + "-" * 40)
        return
    # The inbound API drops this into your Poke chat "as if you texted it", so we
    # instruct the agent to relay it to your phone verbatim instead of just reading it.
    payload = (
        "Send me a notification with the following internship alert. Relay it "
        "exactly as written — do not summarize, rephrase, or add commentary:\n\n" + text
    )
    # Poke has no documented length limit; iMessage/SMS split long texts on delivery.
    # Best-effort: Poke is a flaky secondary sink (an expired key 401'd every run in
    # Dec 2026). Raising here failed the run, so state never saved and Discord got the
    # same alerts again on every pass. Log and move on; Discord/buffer still fail loud.
    try:
        resp = requests.post(
            "https://poke.com/api/v1/inbound/api-message",
            headers={"Authorization": f"Bearer {key}"},
            json={"message": payload},
            timeout=30,
        )
    except requests.RequestException as e:
        print(f"WARNING: Poke request failed, skipping: {e}", file=sys.stderr)
        return
    if not resp.ok:
        print(f"WARNING: Poke error {resp.status_code}, skipping: {resp.text}", file=sys.stderr)


def alert_payload(text: str) -> dict:
    """The alert as both sinks store it.

    Carries its own timestamp so the buffer can tell which of its two copies --
    the pushed one or the committed one -- is actually the more recent, rather
    than assuming the one it happens to be holding is current.
    """
    return {"content": text, "written_at": datetime.now(timezone.utc).isoformat()}


def write_alert_file(text: str, path: Path = ALERT_FILE) -> None:
    """Mirror the alert into state/, which the workflow commits back to the repo.

    The buffer's own copies both die with its process: on a free-tier host the
    instance sleeps after ~15 min idle and wakes with memory cleared and its
    disk reset. An alert pushed at 23:15 was therefore gone by ~23:31 -- long
    before you'd think to ask Poke about it. This committed file is the copy
    that survives, and it's what makes a read hours later actually return
    something.
    """
    STATE_DIR.mkdir(exist_ok=True)
    path.write_text(json.dumps(alert_payload(text), indent=1), encoding="utf-8")


# Whether a title is a software-engineering internship. Lives here rather than in
# check_companies.py because both lanes need it now: the board lane to decide what
# to alert on, and log_found's callers to keep non-software roles (marketing, PM,
# electrical) out of the spreadsheet. check_companies.py imports it back from here.
SWE_RE = re.compile(
    r"\b(software engineer(ing)?|swe|sde|"
    # Bare "software development" / "software dev" count too. The old form was
    # "software dev(elopment)? engineer", which required the word "engineer" and
    # so missed Intel's "Software Development Graduate Intern" outright.
    r"software dev(eloper|elopment)?|"
    r"full[- ]?stack|back[- ]?end engineer|front[- ]?end engineer|"
    r"site reliability engineer|platform engineer|"
    # Adjacent roles worth hearing about, nearly all at companies already on the
    # watchlist: AMD firmware, TikTok/ByteDance ML, IBM data engineering. Kept
    # tight on purpose -- a bare "embedded" or "data" would drag in the hardware
    # and analytics reqs these boards are full of.
    r"machine learning|ml engineer|ai engineer|applied ai|"
    r"data engineer|firmware|embedded (software|systems|engineer))\b",
    re.IGNORECASE,
)
INTERN_RE = re.compile(r"\bintern(ship)?\b", re.IGNORECASE)


def is_swe_intern(title: str) -> bool:
    return bool(INTERN_RE.search(title) and SWE_RE.search(title))


def log_found(entries: list[dict]) -> None:
    """Append matched listings to FOUND_LOG for the daily sheet sync to drain.

    Called on every alerting run of either lane. Deliberately not deduped here:
    both lanes can legitimately find the same role, and sheet_sync.py already
    has to dedup against the spreadsheet itself -- one dedup in one place beats
    two that can disagree.
    """
    if not entries:
        return
    STATE_DIR.mkdir(exist_ok=True)
    log: list[dict] = []
    if FOUND_LOG.exists():
        try:
            log = json.loads(FOUND_LOG.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, ValueError):
            print("found_log.json unreadable, starting a fresh one", file=sys.stderr)
    stamp = datetime.now(timezone.utc).isoformat()
    log.extend({**e, "found_at": stamp} for e in entries)
    FOUND_LOG.write_text(json.dumps(log[-FOUND_LOG_MAX:], indent=1), encoding="utf-8")
    print(f"logged {len(entries)} match(es) for the sheet sync")


def send_buffer(text: str) -> None:
    # push the latest alert to the buffer MCP server so Poke can poll it.
    # best-effort: a buffer outage must not fail the run or block Discord/Poke.
    #
    # The buffer only sees traffic when an alert fires, so on a free-tier host it
    # is usually asleep by then and the first request pays a ~50s cold start.
    # A short timeout here silently drops exactly the pushes we care about, so
    # wake it first, then post with room to spare, and retry once.
    url = os.environ.get("BUFFER_URL")
    if not url:
        return
    headers = {}
    token = os.environ.get("BUFFER_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    wake_buffer()
    payload = alert_payload(text)
    for attempt in (1, 2):
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=90)
            if resp.ok:
                return
            print(f"Buffer push got {resp.status_code}: {resp.text[:200]}", file=sys.stderr)
        except Exception as e:
            print(f"Buffer push attempt {attempt} failed: {e}", file=sys.stderr)
    # not fatal any more: the committed state/latest_alert.json is the buffer's
    # fallback, so Poke still reads this alert once the workflow pushes state.
    print("WARNING: buffer push failed; Poke will read it from the committed "
          "state file instead (slower, waits for this run's commit)", file=sys.stderr)


def wake_buffer() -> None:
    """Nudge the buffer's /health so the cold start happens before the real POST."""
    url = os.environ.get("BUFFER_URL")
    if not url:
        return
    health = url.rsplit("/", 1)[0] + "/health"
    try:
        requests.get(health, timeout=90)
    except Exception as e:
        print(f"Buffer wake failed (continuing): {e}", file=sys.stderr)


def send_all(discord_text: str, plain_text: str, alert_file: Path = ALERT_FILE) -> None:
    """Fan one alert out to every sink, each attempt independent.

    send_discord raises on a bad response (send_poke is best-effort and never
    raises), and the buffer
    push used to sit last in a bare sequence -- so a hiccup in either one meant
    the buffer silently never saw an alert that had already reached Discord.
    Give every sink its own attempt, then re-raise at the end so a delivery
    failure still fails the run (which leaves state unsaved, and the alert is
    retried on the next pass).
    """
    failures = []
    for name, fn, text in (
        # state file first: it's a local write with no network to fail on, and
        # it's the copy that outlives everything else.
        ("state file", lambda t: write_alert_file(t, alert_file), plain_text),
        ("discord", send_discord, discord_text),
        ("poke", send_poke, plain_text),
        ("buffer", send_buffer, plain_text),
    ):
        try:
            fn(text)
        except Exception as e:
            print(f"{name} alert failed: {e}", file=sys.stderr)
            failures.append(name)
    if failures:
        raise RuntimeError("alert delivery failed for: " + ", ".join(failures))


def load_state() -> tuple[set, set, bool]:
    """Return (seen_ids, seen_keys, needs_reseed). The old on-disk format was a
    bare list of ids; detect it and trigger a one-time silent reseed so adding a
    second source doesn't fire a flood of alerts for jobs we'd otherwise re-see."""
    if not SEEN_FILE.exists():
        return set(), set(), False
    raw = json.loads(SEEN_FILE.read_text())
    if isinstance(raw, list):                      # legacy: ids only, no keys
        return set(raw), set(), True
    return set(raw.get("ids", [])), set(raw.get("keys", [])), False


def save_state(seen_ids: set, seen_keys: set, etags: dict) -> None:
    SEEN_FILE.write_text(json.dumps(
        {"version": 2, "ids": sorted(seen_ids), "keys": sorted(seen_keys)}))
    ETAGS_FILE.write_text(json.dumps(etags))


def fetch_source(name: str, url: str, etag: str | None) -> tuple[list | None, str | None]:
    """Fetch one source's listings. Returns (listings, etag); listings is None on
    a 304 (unchanged). Sends If-None-Match only when we have a prior etag."""
    headers = {"If-None-Match": etag} if etag else {}
    resp = requests.get(url, headers=headers, timeout=120)
    if resp.status_code == 304:
        print(f"{name}: 304 unchanged")
        return None, etag
    resp.raise_for_status()
    data = resp.json()
    print(f"{name}: {len(data)} listings")
    return data, resp.headers.get("ETag") or etag


def main() -> None:
    STATE_DIR.mkdir(exist_ok=True)

    seen_ids, seen_keys, needs_reseed = load_state()
    first_run = not SEEN_FILE.exists()
    seed_only = first_run or needs_reseed   # onboard silently, don't alert this run
    etags = json.loads(ETAGS_FILE.read_text()) if ETAGS_FILE.exists() else {}

    # Fetch every source. On a seeding run, force a full fetch (ignore etags) so we
    # capture all current ids/keys. A failing source is skipped, not fatal.
    fetched: list[dict] = []
    any_changed = False
    for name, url in SOURCES:
        try:
            data, etag = fetch_source(name, url, None if seed_only else etags.get(name))
        except Exception as e:
            print(f"{name}: fetch failed ({e}), skipping", file=sys.stderr)
            continue
        if etag:
            etags[name] = etag
        if data is not None:
            any_changed = True
            fetched.extend(data)

    if not any_changed and not seed_only:
        print("all sources unchanged, nothing to do")
        return

    if seed_only:
        for l in fetched:
            if l.get("id"):
                seen_ids.add(l["id"])
            seen_keys.add(content_key(l))
        n_active = sum(1 for l in fetched if l.get("active"))
        if first_run:
            msg = f"✅ Internship alert bot is live — watching {n_active} active listings across {len(SOURCES)} sources."
        else:
            msg = f"✅ Now also watching the CSCareers repo — {n_active} active listings across {len(SOURCES)} sources."
        send_discord(msg)
        send_poke(msg)
        save_state(seen_ids, seen_keys, etags)
        print("state seeded")
        return

    # Every new Summer 2027 US listing is alerted on, watchlist or not (ALERT_ALL).
    # The watchlist now only decides which ones get a star in Discord and which go
    # to the found-log for the sheet sync. ~50 such listings land on a weekday.
    keywords = load_watchlist()
    if not keywords and not ALERT_ALL:
        print("WARNING: watchlist is empty — no alerts will be sent", file=sys.stderr)
    matched: list[dict] = []
    starred: set[int] = set()     # id() of listings that are also watchlist matches
    batch_keys: set = set()
    for l in fetched:
        if l.get("id") in seen_ids:
            continue
        if not (l.get("active") and l.get("is_visible", True)):
            continue
        key = content_key(l)
        if key in seen_keys or key in batch_keys:   # same job from either repo
            continue
        on_list = bool(keywords) and matches(l, keywords)
        if not (ALERT_ALL or on_list):
            continue
        if not is_target_season(l):
            continue
        if not is_us_location(l.get("locations") or []):
            continue
        matched.append(l)
        batch_keys.add(key)
        if on_list:
            starred.add(id(l))
    print(f"{len(matched)} new listings across sources ({len(starred)} on watchlist)")

    if matched:
        # watchlist companies first, then summer-first within each group
        matched.sort(key=lambda l: (id(l) not in starred, season(l)[0]))
        plural = "s" if len(matched) != 1 else ""
        header = f"🔔 {len(matched)} new internship{plural} on Simplify ({len(starred)} ⭐ watchlist):"
        plain = header + "\n" + "\n".join(
            ("⭐ " if id(l) in starred else "") + format_listing_plain(l) for l in matched)
        discord = header + "\n" + "\n".join(
            ("⭐ " if id(l) in starred else "") + format_listing(l) for l in matched)
        # Log before alerting: send_all raises if a sink is down, and a match
        # should still reach the sheet on a run where Discord was flaky. Only
        # watchlist software roles go to the sheet, as before ALERT_ALL.
        log_found([
            {"company": l.get("company_name", ""), "title": l.get("title", ""),
             "url": l.get("url", ""), "source": "repo"}
            for l in matched if id(l) in starred and is_swe_intern(l.get("title", ""))
        ])
        send_all(discord, plain)

    # persist every id and content-key we've now seen (across both sources)
    for l in fetched:
        if l.get("id"):
            seen_ids.add(l["id"])
        seen_keys.add(content_key(l))
    save_state(seen_ids, seen_keys, etags)
    print("state updated")


if __name__ == "__main__":
    main()
