"""
jobwatch.py v2 : your own private job board, now with Boolean alerts.

THE BIG IDEA (analogy):
A mail carrier checks many mailboxes every hour. Each mailbox is a place where
jobs are posted. Your ALERTS (written like Google Alerts / LinkedIn Boolean
strings) are the sorting rules: only letters that match a rule reach you.
A notebook (seen.json) remembers what was already delivered, so every job
reaches you once.

SOURCES (mailboxes)
  1. Simplify internship + new grad lists (broad, curated, a bit delayed)
  2. Greenhouse, Lever, Ashby company feeds (fast, direct from the company)
  3. Workday company feeds (many big companies and banks use Workday)
  4. SmartRecruiters company feeds
  5. Adzuna (a job search engine with a free API key, widest coverage)

RUN:  python jobwatch.py        (needs Python 3.9+ and: pip install requests)
"""

import json
import os
import re
import sys
import time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

# ======================================================================
# 1. YOUR ALERTS  (edit these, this is the part you will change most)
# ======================================================================
# Boolean rules, same as LinkedIn:
#   AND, OR, NOT must be UPPERCASE.   Quotes = exact phrase.   ( ) group.
#   Words with no operator between them count as AND.
#   A term matches the START of a word, so intern also finds internship.
# Each alert is checked against the job TITLE (plus the word "intern" or
# "new grad" for sources that are already early career).

ALERTS = {
    "Data/analytics interns": (
        '(intern OR internship OR "co-op") AND '
        '(data OR analytics OR "data analyst" OR "business analyst" OR "financial analyst" '
        'OR "machine learning" OR "business intelligence" OR BI OR AI OR quantitative) '
        'NOT (senior OR staff OR principal OR director OR phd OR mba OR master)'
    ),
    "Software interns": (
        '(intern OR internship) AND (software OR "full stack" OR backend OR "machine learning") '
        'NOT (senior OR staff OR principal OR phd OR mba OR master)'
    ),
    "New grad data/software": (
        '("new grad" OR "university graduate" OR "early career" OR "entry level" '
        'OR "engineer I" OR "analyst I" OR "developer I") AND '
        '(data OR analytics OR "data analyst" OR "business analyst" OR "financial analyst" '
        'OR software OR "machine learning" OR "business intelligence" OR AI) '
        'NOT (senior OR staff OR principal OR director OR manager OR phd OR mba)'
    ),
}

# Locations containing any of these are dropped (rough non US filter).
EXCLUDE_LOCATIONS = [
    "uk", "united kingdom", "canada", "india", "germany", "ireland",
    "singapore", "china", "australia", "france", "israel", "japan",
    "netherlands", "mexico", "brazil", "poland", "spain", "italy",
]

INTERN_TERM = "Summer 2027"          # Simplify internship list filter
MAX_AGE_HOURS = 24                   # never show a job older than this
SHOW_UNDATED = True                  # keep jobs with no date, marked "date unknown"

# Titles with these words are usually talent pools, not real openings.
GHOST_TITLE_WORDS = [
    "talent community", "talent network", "talent pool", "future opportunit",
    "general application", "join our team", "pipeline", "evergreen",
]
MAX_RESULTS_PER_RUN = 60
SEEN_FILE = Path("seen.json")
HEADERS = {"User-Agent": "Mozilla/5.0 personal-jobwatch/2.0"}

# ======================================================================
# 2. YOUR COMPANY LISTS  (add companies here over time)
# ======================================================================
# These are EXAMPLES. A wrong name only prints a warning. Check each one
# by opening the company's careers page and looking at the apply link.

# boards.greenhouse.io/NAME
GREENHOUSE = []   # add names here later if you want direct company feeds
# jobs.lever.co/NAME
LEVER = []
# jobs.ashbyhq.com/NAME
ASHBY = []
# jobs.smartrecruiters.com/NAME  (case sensitive)
SMARTRECRUITERS = []
# Workday: from a link like https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite
# the three parts are (tenant, server, site) = ("nvidia", "wd5", "NVIDIAExternalCareerSite")
WORKDAY = []
WORKDAY_SEARCH_TEXT = "intern"       # Workday searches for this word first
WORKDAY_PAGES = 3                    # 20 jobs per page

# Adzuna: free key at developer.adzuna.com. Put the values in environment
# variables ADZUNA_ID and ADZUNA_KEY (GitHub: repo Settings > Secrets).
# Without them this source is skipped quietly.
ADZUNA_SEARCHES = [
    "data analyst intern", "data science intern", "analytics intern",
    "software engineer intern", "new grad data analyst",
]
ADZUNA_MAX_DAYS_OLD = 2

# BROAD NET: read company names out of the Simplify links. Simplify's links
# point at Greenhouse, Lever, Ashby, Workday and SmartRecruiters boards, so
# every company Simplify has ever listed gets watched directly, which is
# faster than waiting for Simplify to add the new posting.
AUTO_DISCOVER = False
AUTO_WORKDAY = True       # Workday is the biggest group and the most likely to block you
WORKERS = 16              # how many boards are read at the same time

# Optional instant phone push through ntfy.sh (free, no account).
# Pick a long random topic name, install the ntfy app, subscribe to it, and
# set it as the NTFY_TOPIC environment variable / GitHub secret.
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")

# ======================================================================
# 3. THE BOOLEAN ENGINE
# ======================================================================
# Analogy: a small machine that reads your alert string and answers
# "does this job title pass? yes or no".

TOKEN_RE = re.compile(r'"[^"]*"|\(|\)|[^\s()"]+')


def tokenize(query):
    return TOKEN_RE.findall(query)


class Parser:
    """Turns tokens into a yes/no function. Order of strength: NOT, AND, OR."""

    def __init__(self, tokens):
        self.t = tokens
        self.i = 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else None

    def take(self):
        tok = self.peek()
        self.i += 1
        return tok

    def parse(self):
        node = self.parse_or()
        if self.peek() is not None:
            raise ValueError(f"Unexpected '{self.peek()}' in alert")
        return node

    def parse_or(self):
        left = self.parse_and()
        while self.peek() == "OR":
            self.take()
            right = self.parse_and()
            left = ("or", left, right)
        return left

    def parse_and(self):
        left = self.parse_not()
        while True:
            p = self.peek()
            if p == "AND":
                self.take()
                left = ("and", left, self.parse_not())
            elif p is not None and p not in ("OR", ")"):
                # implicit AND, also handles "A NOT B"
                left = ("and", left, self.parse_not())
            else:
                return left

    def parse_not(self):
        if self.peek() == "NOT":
            self.take()
            return ("not", self.parse_not())
        return self.parse_atom()

    def parse_atom(self):
        tok = self.take()
        if tok is None:
            raise ValueError("Alert ended too early")
        if tok == "(":
            node = self.parse_or()
            if self.take() != ")":
                raise ValueError("Missing closing )")
            return node
        return ("term", tok.strip('"').rstrip("*").lower())


def evaluate(node, text):
    kind = node[0]
    if kind == "term":
        # Start-of-word match, so "intern" finds "internship".
        # If the LAST word is 3 letters or fewer (BI, AI, I) it must be a
        # whole word, so "BI" does not match "Biologics".
        term = node[1]
        pattern = r"\b" + re.escape(term)
        if len(term.split()[-1]) <= 3:
            pattern += r"\b"
        return re.search(pattern, text) is not None
    if kind == "not":
        return not evaluate(node[1], text)
    if kind == "and":
        return evaluate(node[1], text) and evaluate(node[2], text)
    if kind == "or":
        return evaluate(node[1], text) or evaluate(node[2], text)
    raise ValueError(kind)


COMPILED_ALERTS = {name: Parser(tokenize(q)).parse() for name, q in ALERTS.items()}


def matching_alerts(text):
    text = text.lower()
    return [n for n, node in COMPILED_ALERTS.items() if evaluate(node, text)]

# ======================================================================
# 4. HELPERS
# ======================================================================

FAILS = []   # urls that could not be read this run


def note_fail(url, e):
    FAILS.append(url)
    if len(FAILS) <= 3:   # only show the first few, there can be hundreds
        print(f"WARNING: could not read {url} ({str(e)[:100]})", file=sys.stderr)


def get_json(url, **kw):
    try:
        r = requests.get(url, headers=HEADERS, timeout=30, **kw)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        note_fail(url, e)
        return None


def post_json(url, body):
    try:
        r = requests.post(url, json=body, headers=HEADERS, timeout=30)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        note_fail(url, e)
        return None


def run_parallel(fn, items, workers=WORKERS):
    """Run fn on every item at the same time and join the results.
    Analogy: sixteen mail carriers instead of one."""
    items = list(items)
    if not items:
        return []
    out = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for part in pool.map(fn, items):
            out += part
    return out


def location_ok(loc):
    l = " " + (loc or "").lower().replace(",", " ").replace(";", " ") + " "
    return not any(f" {x} " in l for x in EXCLUDE_LOCATIONS)


def iso_to_epoch(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def workday_posted_to_epoch(text):
    """Workday says things like 'Posted Today' or 'Posted 3 Days Ago'."""
    if not text:
        return None
    t = text.lower()
    if "today" in t:
        return time.time()
    if "yesterday" in t:
        return time.time() - 23 * 3600   # day level only, so we guess 23h
    m = re.search(r"(\d+)\+?\s*day", t)
    return time.time() - int(m.group(1)) * 86400 if m else None


def make_job(source, company, title, url, location, posted, job_id, tag=""):
    """Every source is converted to this one shape."""
    return {
        "key": f"{source}:{job_id}", "source": source, "company": company,
        "title": title, "url": url, "location": location, "posted": posted,
        "match_text": f"{title} {tag}",
    }

# ======================================================================
# 5. SOURCES
# ======================================================================

SIMPLIFY = {
    "Simplify Internships": (
        "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json",
        True, "intern"),
    "Simplify New Grad": (
        "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/.github/scripts/listings.json",
        False, "new grad"),
}
_RAW = {}   # downloaded once per run, used by two functions


def simplify_raw(name):
    if name not in _RAW:
        _RAW[name] = get_json(SIMPLIFY[name][0]) or []
    return _RAW[name]


def fetch_simplify():
    jobs = []
    for name, (url, need_term, tag) in SIMPLIFY.items():
        for j in simplify_raw(name):
            if not (j.get("active") and j.get("is_visible")):
                continue
            if need_term and INTERN_TERM not in (j.get("terms") or []):
                continue
            degrees = j.get("degrees") or []
            if degrees and "Bachelor's" not in degrees:
                continue
            jobs.append(make_job(
                name, j.get("company_name", "?"), j.get("title", ""),
                j.get("url", ""), "; ".join(j.get("locations") or []),
                j.get("date_posted"), j["id"], tag))
    return jobs


# How to spot each system inside a job link.
LINK_PATTERNS = {
    "greenhouse": re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/([^/?#]+)"),
    "lever": re.compile(r"jobs\.lever\.co/([^/?#]+)"),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/([^/?#]+)"),
    "smart": re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([^/?#]+)"),
    "workday": re.compile(r"https?://([^./]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)"),
}


def discover_boards():
    """Read every Simplify link and collect the company boards inside them."""
    found = {k: set() for k in LINK_PATTERNS}
    for name in SIMPLIFY:
        for j in simplify_raw(name):
            if not j.get("active"):
                continue
            url = j.get("url", "")
            for kind, pat in LINK_PATTERNS.items():
                m = pat.search(url)
                if m:
                    found[kind].add(m.groups() if kind == "workday" else m.group(1))
    return found


def all_boards():
    """Your manual lists plus (optionally) everything discovered."""
    boards = {
        "greenhouse": set(GREENHOUSE), "lever": set(LEVER), "ashby": set(ASHBY),
        "smart": set(SMARTRECRUITERS), "workday": set(WORKDAY),
    }
    if AUTO_DISCOVER:
        for kind, names in discover_boards().items():
            if kind == "workday" and not AUTO_WORKDAY:
                continue
            boards[kind] |= names
    return boards


def gh_board(b):
    data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{b}/jobs")
    return [make_job(
        f"Greenhouse {b}", b, j.get("title", ""), j.get("absolute_url", ""),
        (j.get("location") or {}).get("name", ""),
        iso_to_epoch(j.get("updated_at")), j["id"])
        for j in (data or {}).get("jobs", [])]


def lever_board(b):
    out = []
    for j in get_json(f"https://api.lever.co/v0/postings/{b}?mode=json") or []:
        created = j.get("createdAt")
        out.append(make_job(
            f"Lever {b}", b, j.get("text", ""), j.get("hostedUrl", ""),
            (j.get("categories") or {}).get("location", ""),
            created / 1000 if created else None, j["id"]))
    return out


def ashby_board(b):
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{b}")
    return [make_job(
        f"Ashby {b}", b, j.get("title", ""), j.get("jobUrl", ""),
        j.get("location", ""), iso_to_epoch(j.get("publishedAt")), j["id"])
        for j in (data or {}).get("jobs", [])]


def smart_board(b):
    data = get_json(
        f"https://api.smartrecruiters.com/v1/companies/{b}/postings",
        params={"limit": 100})
    out = []
    for j in (data or {}).get("content", []):
        loc = j.get("location") or {}
        place = ", ".join(x for x in [loc.get("city"), loc.get("region"), loc.get("country")] if x)
        out.append(make_job(
            f"SmartRecruiters {b}", b, j.get("name", ""),
            f"https://jobs.smartrecruiters.com/{b}/{j['id']}", place,
            iso_to_epoch(j.get("releasedDate")), j["id"]))
    return out


def workday_board(t):
    tenant, server, site = t
    base = f"https://{tenant}.{server}.myworkdayjobs.com"
    out = []
    for page in range(WORKDAY_PAGES):
        data = post_json(
            f"{base}/wday/cxs/{tenant}/{site}/jobs",
            {"appliedFacets": {}, "limit": 20, "offset": page * 20,
             "searchText": WORKDAY_SEARCH_TEXT})
        posts = (data or {}).get("jobPostings", [])
        for j in posts:
            path = j.get("externalPath", "")
            out.append(make_job(
                f"Workday {tenant}", tenant, j.get("title", ""),
                f"{base}/{site}{path}", j.get("locationsText", ""),
                workday_posted_to_epoch(j.get("postedOn")), path))
        if len(posts) < 20:
            break
    return out


def fetch_adzuna():
    app_id, app_key = os.environ.get("ADZUNA_ID"), os.environ.get("ADZUNA_KEY")
    if not (app_id and app_key):
        return []
    jobs = []
    for q in ADZUNA_SEARCHES:
        data = get_json(
            "https://api.adzuna.com/v1/api/jobs/us/search/1",
            params={"app_id": app_id, "app_key": app_key, "results_per_page": 50,
                    "what": q, "max_days_old": ADZUNA_MAX_DAYS_OLD,
                    "sort_by": "date", "content-type": "application/json"})
        for j in (data or {}).get("results", []):
            jobs.append(make_job(
                "Adzuna", (j.get("company") or {}).get("display_name", "?"),
                j.get("title", ""), j.get("redirect_url", ""),
                (j.get("location") or {}).get("display_name", ""),
                iso_to_epoch(j.get("created")), j["id"]))
    return jobs

# ======================================================================
# 6. NOTEBOOK + MAIN
# ======================================================================

def load_seen():
    return set(json.loads(SEEN_FILE.read_text())) if SEEN_FILE.exists() else None


def push_phone(new_jobs):
    """Send a quick push to your phone through ntfy.sh (optional)."""
    if not NTFY_TOPIC:
        return
    top = new_jobs[:5]
    body = "\n".join(f"{j['company']}: {j['title']}" for j in top)
    try:
        requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}", data=body.encode("utf-8"),
            headers={"Title": f"{len(new_jobs)} new jobs", "Click": top[0]["url"]},
            timeout=15)
    except Exception as e:
        print(f"WARNING: phone push failed ({e})", file=sys.stderr)


def main():
    started = time.time()
    boards = all_boards()
    print("Watching boards: " + ", ".join(f"{k} {len(v)}" for k, v in boards.items()),
          file=sys.stderr)

    # Fastest sources first, so the dedupe step keeps the fastest copy.
    all_jobs = []
    all_jobs += run_parallel(gh_board, sorted(boards["greenhouse"]))
    all_jobs += run_parallel(lever_board, sorted(boards["lever"]))
    all_jobs += run_parallel(ashby_board, sorted(boards["ashby"]))
    all_jobs += run_parallel(smart_board, sorted(boards["smart"]))
    all_jobs += run_parallel(workday_board, sorted(boards["workday"]), workers=6)
    all_jobs += fetch_adzuna()
    all_jobs += fetch_simplify()
    print(f"Read {len(all_jobs)} jobs in {time.time() - started:.0f}s, "
          f"{len(FAILS)} requests failed", file=sys.stderr)

    # Keep only jobs that pass at least one alert and the location rule.
    matched = []
    for j in all_jobs:
        hits = matching_alerts(j["match_text"])
        if hits and location_ok(j["location"]):
            j["alerts"] = hits
            matched.append(j)

    # Ghost filter 1: drop talent pool style titles.
    matched = [j for j in matched
               if not any(w in j["title"].lower() for w in GHOST_TITLE_WORDS)]

    # Ghost filter 2: the same company + title from two sources counts once.
    # Sources are in order of speed, so the first copy kept is the fastest one.
    unique, seen_pairs = [], set()
    for j in matched:
        pair = (j["company"].lower().strip(), j["title"].lower().strip(), j["location"].lower())
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            unique.append(j)
    matched = unique

    seen = load_seen() or set()
    new_jobs = [j for j in matched if j["key"] not in seen]

    # Freshness rule: nothing older than MAX_AGE_HOURS.
    cutoff = time.time() - MAX_AGE_HOURS * 3600
    new_jobs = [j for j in new_jobs
                if (j["posted"] and j["posted"] >= cutoff)
                or (j["posted"] is None and SHOW_UNDATED)]

    new_jobs.sort(key=lambda j: j["posted"] or 0, reverse=True)
    seen.update(j["key"] for j in matched)
    SEEN_FILE.write_text(json.dumps(sorted(seen)))

    if not new_jobs:
        print("No new matching jobs this run.")
        return

    push_phone(new_jobs)
    print(f"{len(new_jobs)} new matching jobs\n")
    for j in new_jobs[:MAX_RESULTS_PER_RUN]:
        age = ""
        if j["posted"]:
            h = (time.time() - j["posted"]) / 3600
            age = f"{h:.0f}h ago"
        else:
            age = "date unknown"
        print(f"{j['company']} | {j['title']}")
        print(f"  {j['location']} | {age} | {j['source']} | {', '.join(j['alerts'])}")
        print(f"  {j['url']}\n")
    if len(new_jobs) > MAX_RESULTS_PER_RUN:
        print(f"...and {len(new_jobs) - MAX_RESULTS_PER_RUN} more.")


if __name__ == "__main__":
    main()
