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

import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlparse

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
    "singapore", "china", "australia", "france", "israel",
    "netherlands", "mexico", "brazil", "poland", "spain", "italy",
    "japan", "tokyo", "toronto", "ontario", "quebec", "montreal", "british columbia",
    "london", "england", "scotland", "glasgow", "new south wales", "queensland", "warsaw", "krakow", "bengaluru", "bangalore", "hyderabad", "pune",
    "mumbai", "chennai", "gurgaon", "gurugram", "noida", "berlin", "munich", "sydney",
    "tel aviv", "seoul", "korea", "taiwan", "taipei", "hong kong", "shanghai", "beijing",
    "shenzhen", "vietnam", "philippines", "manila", "malaysia", "penang", "kuala lumpur",
    "thailand", "bangkok", "indonesia", "jakarta", "switzerland", "zurich", "sweden",
    "stockholm", "denmark", "copenhagen", "norway", "finland", "austria", "belgium",
    "romania", "bucharest", "portugal", "lisbon", "hungary", "budapest", "czech",
    "prague", "serbia", "belgrade", "ukraine", "greece", "turkey", "egypt", "uae",
    "united arab emirates", "dubai", "saudi arabia", "south africa", "new zealand",
    "argentina", "colombia", "chile", "peru", "costa rica", "barcelona", "madrid",
    "amsterdam",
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
DATES_FILE = Path("employer_dates.json")   # employer dates already looked up
DATE_RETRY_HOURS = 3                 # how long to wait before retrying a failed lookup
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
WORKDAY_SEARCH_TEXT = "intern"       # extra search for companies with too many new jobs to page through
WORKDAY_PAGES = 5                    # 20 jobs per page, newest first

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
AUTO_DISCOVER = True
AUTO_WORKDAY = True       # Workday is the biggest group and the most likely to block you
WORKERS = 16              # how many boards are read at the same time
WORKDAY_WORKERS = 6       # gentler, because many companies share Workday's servers
BOARD_MINUTES = 6         # stop reading company boards after this long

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
        if r.status_code == 429:   # "too many requests": wait as asked, try once more
            wait = r.headers.get("Retry-After", "")
            time.sleep(min(int(wait) if wait.isdigit() else 5, 15))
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
    """True if at least one of the job's locations looks like it is in the US."""
    def ok(place):
        words = " " + " ".join(re.findall(r"[^\W\d_]+", place.lower())) + " "
        words = words.replace(" new mexico ", " nm ")
        return not any(f" {x} " in words for x in EXCLUDE_LOCATIONS)
    return any(ok(p) for p in (loc or "").split(";"))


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
        # Day level only, so use the latest it could be: midnight US Eastern.
        return (time.time() - 5 * 3600) // 86400 * 86400 + 5 * 3600
    m = re.search(r"(\d+)\+?\s*day", t)
    return time.time() - int(m.group(1)) * 86400 if m else None


LISTING_SITES = ("Simplify", "Adzuna")   # not the employer, so dates need checking


def make_job(source, company, title, url, location, posted, job_id, tag=""):
    """Every source is converted to this one shape."""
    return {
        "key": f"{source}:{job_id}", "source": source, "company": company,
        "title": title, "url": url, "location": location, "posted": posted,
        "match_text": f"{title} {tag}",
        # Company feeds carry the employer's own date. Simplify and Adzuna
        # only say when THEY listed the job, so section 6 checks those.
        "confirmed": bool(posted) and not source.startswith(LISTING_SITES),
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


BOARD_NAMES = {}   # board -> company name as Simplify writes it


def board_name(b):
    return BOARD_NAMES.get(b, b)


def job_link_id(url):
    """The same job can have slightly different links. Boil them down to one."""
    url = re.sub(r"^https?://|[?#].*$", "", url or "").rstrip("/")
    url = re.sub(r"/(apply|application)$", "", url)
    url = re.sub(r"^boards\.", "job-boards.", url)
    return re.sub(r"/[a-z]{2}-[A-Z]{2}/", "/", url).lower()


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
                    board = m.groups() if kind == "workday" else m.group(1)
                    if board in ("embed", "company"):
                        continue
                    found[kind].add(board)
                    BOARD_NAMES[board] = j.get("company_name") or m.group(1)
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
        f"Greenhouse {b}", board_name(b), j.get("title", ""), j.get("absolute_url", ""),
        (j.get("location") or {}).get("name", ""),
        iso_to_epoch(j.get("first_published")), j["id"])
        for j in (data or {}).get("jobs", [])]


def lever_board(b):
    out = []
    for j in get_json(f"https://api.lever.co/v0/postings/{b}?mode=json") or []:
        created = j.get("createdAt")
        out.append(make_job(
            f"Lever {b}", board_name(b), j.get("text", ""), j.get("hostedUrl", ""),
            (j.get("categories") or {}).get("location", ""),
            created / 1000 if created else None, j["id"]))
    return out


def ashby_board(b):
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{b}")
    return [make_job(
        f"Ashby {b}", board_name(b), j.get("title", ""), j.get("jobUrl", ""),
        j.get("location", ""), iso_to_epoch(j.get("publishedAt")), j["id"])
        for j in (data or {}).get("jobs", [])]


def smart_board(b):
    data = get_json(
        f"https://api.smartrecruiters.com/v1/companies/{b}/postings",
        params={"limit": 100})
    out = []
    for j in (data or {}).get("content", []):
        loc = j.get("location") or {}
        if (loc.get("country") or "us").lower() != "us":
            continue
        place = ", ".join(x for x in [loc.get("city"), loc.get("region"), loc.get("country")] if x)
        out.append(make_job(
            f"SmartRecruiters {b}", board_name(b), j.get("name", ""),
            f"https://jobs.smartrecruiters.com/{b}/{j['id']}", place,
            iso_to_epoch(j.get("releasedDate")), j["id"]))
    return out


def workday_board(t):
    tenant, server, site = t
    base = f"https://{tenant}.{server}.myworkdayjobs.com"
    out = []

    def read_page(text, page):
        """Returns (jobs on the page, how many of those are from today or yesterday)."""
        data = post_json(
            f"{base}/wday/cxs/{tenant}/{site}/jobs",
            {"appliedFacets": {}, "limit": 20, "offset": page * 20, "searchText": text})
        posts = (data or {}).get("jobPostings") or []
        recent = 0
        for j in posts:
            path = j.get("externalPath") or ""
            place = j.get("locationsText") or ""
            if not place or re.match(r"\d+ Locations", place):   # the link names the main one
                m = re.match(r"/job/([^/]+)/", path)
                place = m.group(1).replace("-", " ") if m else place
            posted = workday_posted_to_epoch(j.get("postedOn"))
            recent += bool(posted and posted > time.time() - 48 * 3600)
            out.append(make_job(
                f"Workday {tenant}", board_name(t), j.get("title", ""),
                f"{base}/{site}{path}", place, posted, path))
        return len(posts), recent

    # With no search text Workday lists the newest first, so stop at the first
    # page that is not all recent.
    for page in range(WORKDAY_PAGES):
        count, recent = read_page("", page)
        if count < 20 or recent < count:
            return out
    # Very busy company: look for internships by name as well.
    for page in range(3):
        if read_page(WORKDAY_SEARCH_TEXT, page)[0] < 20:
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
# 6. THE EMPLOYER DATE CHECK
# ======================================================================
# Analogy: Simplify's date is when the letter reached the sorting office.
# This opens the letter and reads the date the employer wrote on it.
# Each lookup returns the LATEST moment the job could have been posted,
# or None when the employer does not say.

GH_JOB_RE = re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/([^/?#]+)/jobs/(\d+)")
LEVER_JOB_RE = re.compile(r"jobs\.lever\.co/([^/?#]+)/([0-9a-f-]{36})")
ASHBY_JOB_RE = re.compile(r"jobs\.ashbyhq\.com/([^/?#]+)/([0-9a-f-]{36})")
SMART_JOB_RE = re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([^/?#]+)/(\d+)")
WD_JOB_RE = re.compile(
    r"https?://(([^./]+)\.wd\d+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)(/job/[^?#]+)")
WD_SITE_JOB_RE = re.compile(
    r"https?://(wd\d+\.myworkdaysite\.com)/(?:[a-z]{2}-[A-Z]{2}/)?recruiting/([^/?#]+)/([^/?#]+)(/job/[^?#]+)")
ADP_JOB_RE = re.compile(r"workforcenow\.adp\.com/.*recruitment\.html\?")
ORACLE_JOB_RE = re.compile(
    r"https?://([^/]+\.oraclecloud\.com)/hcmUI/CandidateExperience/[^/]+/sites/([^/?#]+)/job/(\d+)")
# SuccessFactors: <meta itemprop="datePosted" content="Tue Dec 22 08:00:00 UTC 2026">
META_DATE_RE = re.compile(r"""itemprop=["']datePosted["']\s+content=["']([^"']+)["']""", re.I)
# UltiPro / UKG keep the job as JSON inside the page.
UKG_DATE_RE = re.compile(r'CandidateOpportunityDetail\(.*?"PostedDate":"([^"]+)"', re.S)
LD_JSON_RE = re.compile(
    r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.S | re.I)


def latest_epoch(s):
    """Turn an employer's date into the latest moment it could mean.
    A bare day like 2026-12-24 could be any time that day, so use its end
    (US Eastern) and give the job the benefit of the doubt."""
    s = str(s or "").strip()
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:T00:00(?::00(?:\.0+)?)?(?:Z|[+-]\d\d:?\d\d)?)?$", s)
    if m:
        try:
            day = datetime(*map(int, m.groups()), tzinfo=timezone.utc)
        except ValueError:
            return None
        return (day + timedelta(days=1, hours=5)).timestamp()
    try:
        when = datetime.strptime(s, "%a %b %d %H:%M:%S UTC %Y").replace(tzinfo=timezone.utc)
    except ValueError:
        return iso_to_epoch(s)
    # Midnight in a US time zone also means "some time that day".
    if when.hour <= 8 and when.minute == when.second == 0:
        when += timedelta(days=1)
    return when.timestamp()


def find_job_postings(node):
    """Collect every schema.org JobPosting inside a JSON-LD block."""
    if isinstance(node, list):
        return [p for x in node for p in find_job_postings(x)]
    if not isinstance(node, dict):
        return []
    kind = node.get("@type")
    if "JobPosting" in (kind if isinstance(kind, list) else [kind]):
        return [node]
    return [p for x in node.values() for p in find_job_postings(x)]


def page_date(text):
    """Many career pages hide a JobPosting block for Google with datePosted."""
    dates = set()
    for block in LD_JSON_RE.findall(text):
        for raw in (block, html.unescape(block)):
            try:
                data = json.loads(raw, strict=False)
            except ValueError:
                continue
            dates |= {str(p["datePosted"]) for p in find_job_postings(data) if p.get("datePosted")}
            break
    if not dates:
        dates = set(META_DATE_RE.findall(text)) or set(UKG_DATE_RE.findall(text))
    # Several different dates means a list of jobs, so we can't tell which is ours.
    return latest_epoch(dates.pop()) if len(dates) == 1 else None


def lookup_employer_date(url):
    def get(link):
        r = requests.get(link, headers=HEADERS, timeout=15)
        r.raise_for_status()
        return r

    m = WD_JOB_RE.search(url) or WD_SITE_JOB_RE.search(url)
    if m:
        host, tenant, site, path = m.groups()
        path = re.sub(r"/apply.*$", "", path.rstrip("/"))
        info = get(f"https://{host}/wday/cxs/{tenant}/{site}{path}").json().get("jobPostingInfo") or {}
        return latest_epoch(info.get("startDate")) or workday_posted_to_epoch(info.get("postedOn"))
    m = GH_JOB_RE.search(url)
    if m:
        return latest_epoch(get(
            "https://boards-api.greenhouse.io/v1/boards/{}/jobs/{}".format(*m.groups())
        ).json().get("first_published"))
    m = LEVER_JOB_RE.search(url)
    if m:
        created = get("https://api.lever.co/v0/postings/{}/{}".format(*m.groups())).json().get("createdAt")
        return created / 1000 if created else None
    m = ASHBY_JOB_RE.search(url)
    if m:
        jobs = get(f"https://api.ashbyhq.com/posting-api/job-board/{m.group(1)}").json().get("jobs", [])
        return next((latest_epoch(j.get("publishedAt")) for j in jobs if j.get("id") == m.group(2)), None)
    m = SMART_JOB_RE.search(url)
    if m:
        return latest_epoch(get(
            "https://api.smartrecruiters.com/v1/companies/{}/postings/{}".format(*m.groups())
        ).json().get("releasedDate"))
    if ADP_JOB_RE.search(url):
        q = parse_qs(urlparse(url).query)
        return latest_epoch(get(
            "https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1/"
            f"job-requisitions/{q['jobId'][0]}?cid={q['cid'][0]}").json().get("postDate"))
    m = ORACLE_JOB_RE.search(url)
    if m:
        host, site, job = m.groups()
        items = get(
            f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
            f"?expand=all&onlyData=true&finder=ById;Id=%22{job}%22,siteNumber={site}"
        ).json().get("items") or [{}]
        return latest_epoch(items[0].get("ExternalPostedStartDate"))
    return page_date(get(url).text)


def check_employer_dates(jobs):
    """Replace listing-site dates with the employer's own date where we can.
    Answers are kept in employer_dates.json so each job is looked up once."""
    try:
        cache = json.loads(DATES_FILE.read_text())
    except (OSError, ValueError):
        cache = {}
    now = time.time()

    def stale(url):
        hit = cache.get(url)
        return not hit or (hit["date"] is None and now - hit["checked"] > DATE_RETRY_HOURS * 3600)

    def one(url):
        try:
            date = lookup_employer_date(url)
        except Exception as e:
            print(f"No employer date: {url} ({str(e)[:100]})", file=sys.stderr)
            date = None
        if date and date > now + 2 * 86400:   # a future date is a mistake
            date = None
        return [(url, {"date": date, "checked": int(now)})]

    # Adzuna links go to Adzuna's own page, so they can't be confirmed.
    todo = [j for j in jobs if not j["confirmed"] and j["source"] != "Adzuna" and j["url"]]
    cache.update(run_parallel(one, sorted({j["url"] for j in todo if stale(j["url"])})))

    # Workday only says "Today" or "Yesterday". Remember the first answer, so a
    # job keeps its time instead of looking brand new on every run.
    for j in jobs:
        if j["source"].startswith("Workday ") and j["posted"]:
            hit = cache.setdefault(j["url"], {"date": None, "checked": int(now)})
            hit["date"] = j["posted"] = min(j["posted"], hit["date"] or now)

    for j in todo:
        date = cache[j["url"]]["date"]
        if date:
            j["posted"] = min(date, j["posted"] or now, now)
            j["confirmed"] = True
    print(f"Employer date confirmed for {sum(j['confirmed'] for j in jobs)} of {len(jobs)} jobs",
          file=sys.stderr)

    keep = {u: v for u, v in cache.items() if now - v["checked"] < 7 * 86400}
    DATES_FILE.write_text(json.dumps(keep, indent=0, sort_keys=True))

# ======================================================================
# 7. NOTEBOOK + MAIN
# ======================================================================

def load_seen():
    return set(json.loads(SEEN_FILE.read_text())) if SEEN_FILE.exists() else None


# ======================================================================
# 8. THE README TABLE  (README.md, the repo home page)
# ======================================================================
# GitHub shows README.md on the front page of your repo. The script rewrites
# it each run with a table of fresh matches, the same idea as the Simplify
# repo. Times are fixed clock times, not "3h ago", so the file only changes
# when the job list changes and your repo history stays clean.

README_MAX_ROWS = 150


def md_clean(text):
    """Make text safe inside a markdown table cell."""
    return (text or "").replace("|", "/").replace("[", "(").replace("]", ")").replace("\n", " ").strip()


def md_link(url):
    """Parentheses and spaces break markdown links, so encode them."""
    return (url or "").replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def readme_row(j, tz, new_keys):
    if j["posted"]:
        when = datetime.fromtimestamp(j["posted"], tz).strftime("%b %d, %I:%M %p").replace(" 0", " ")
    else:
        when = "date unknown"
    tag = " 🆕" if j["key"] in new_keys else ""
    return (f"| {md_clean(j['company'])}{tag} | {md_clean(j['title'])} | "
            f"{md_clean(j['location'])} | {when} | [Apply]({md_link(j['url'])}) |")


def write_readme(jobs, new_keys):
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/New_York")
    except Exception:
        tz = None
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    page = ""
    if "/" in repo:
        owner, name = repo.split("/", 1)
        page = f"https://{owner}.github.io/{name}/"

    jobs = sorted(jobs, key=lambda j: j["posted"] or 0, reverse=True)
    rows = [j for j in jobs if j["confirmed"]][:README_MAX_ROWS]
    unsure = [j for j in jobs if not j["confirmed"]][:README_MAX_ROWS]
    lines = [
        "# Jobwatch",
        "",
        "My private job board. A script checks for new internships and new grad roles about "
        "every 10 minutes and lists what matches my alerts from the last "
        f"{MAX_AGE_HOURS} hours, newest first.",
        "",
    ]
    if page:
        lines += [f"**Live board with search and filters: {page}**", ""]
    lines += [
        f"**{len(rows)} open matches** (times are Eastern). A New tag means it appeared in the latest check.",
        "",
        "| Company | Role | Location | Posted | Apply |",
        "| --- | --- | --- | --- | --- |",
    ]
    lines += [readme_row(j, tz, new_keys) for j in rows]
    if not rows:
        lines.append("| No matches right now | | | | |")
    if unsure:
        lines += [
            "",
            f"<details><summary><b>Date not confirmed ({len(unsure)})</b></summary>",
            "",
            "The employer's own posting date could not be read. The time is when Simplify or "
            "Adzuna listed the job, so these may be much older.",
            "",
            "| Company | Role | Location | Listed | Apply |",
            "| --- | --- | --- | --- | --- |",
        ]
        lines += [readme_row(j, tz, new_keys) for j in unsure]
        lines += ["", "</details>"]
    lines += ["", "Built from company job boards and the public Simplify lists, filtered with Boolean alerts.", ""]
    Path("README.md").write_text("\n".join(lines), encoding="utf-8")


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


# ======================================================================
# 9. THE JOB BOARD PAGE  (docs/index.html)
# ======================================================================
# Every run writes a small web page listing every match from the last
# 24 hours with its Apply link. GitHub Pages publishes it at
# https://YOURNAME.github.io/REPONAME/  , so you can bookmark it on your phone.
# The page is plain HTML plus a little JavaScript. The data sits inside it
# as JSON and the browser draws the table, so ages stay correct even if the
# page was built a few minutes ago.

PAGE_DIR = Path("docs")

PAGE_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="300">
<title>My Job Board</title>
<style>
  :root { color-scheme: dark; }
  body { font-family: system-ui, sans-serif; background:#0b0f14; color:#e6edf3;
         margin:0; padding:16px; max-width:1000px; margin-inline:auto; }
  h1 { font-size:1.3rem; margin:0 0 4px; }
  .sub { color:#8b98a5; font-size:.85rem; margin-bottom:12px; }
  .bar { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:12px; }
  input, select, button { background:#151b23; color:#e6edf3; border:1px solid #2d3743;
         border-radius:8px; padding:8px 10px; font-size:.95rem; }
  input { flex:1; min-width:180px; }
  .job { display:grid; grid-template-columns: 1fr auto; gap:6px 12px; padding:12px;
         border:1px solid #232c36; border-radius:10px; margin-bottom:8px; background:#10161d; }
  .job.done { opacity:.45; }
  .co { font-weight:700; }
  .ti { color:#c9d4df; }
  .meta { color:#8b98a5; font-size:.82rem; grid-column:1 / -1; }
  .age { font-weight:700; }
  .hot { color:#ff7b72; } .warm { color:#e3b341; } .cool { color:#56d364; }
  .new { background:#1f6feb; color:#fff; border-radius:6px; padding:1px 6px;
         font-size:.7rem; margin-left:6px; }
  a.apply { background:#238636; color:#fff; text-decoration:none; padding:8px 14px;
            border-radius:8px; font-weight:700; align-self:center; }
  .empty { color:#8b98a5; padding:30px; text-align:center; }
</style></head><body>
<h1>My Job Board</h1>
<div class="sub" id="sub"></div>
<div class="bar">
  <input id="q" placeholder="Search company, title, or place">
  <select id="kind"><option value="">All alerts</option></select>
  <label style="align-self:center"><input type="checkbox" id="hide" style="min-width:0"> hide applied</label>
  <label style="align-self:center"><input type="checkbox" id="unsure" style="min-width:0"> <span id="unsureText"></span></label>
</div>
<div id="list"></div>
<script>
const JOBS = __DATA__;
const BUILT = __BUILT__;
const done = new Set(JSON.parse(localStorage.getItem("applied") || "[]"));
const $ = id => document.getElementById(id);

[...new Set(JOBS.flatMap(j => j.a))].sort().forEach(a => {
  const o = document.createElement("option"); o.value = a; o.textContent = a; $("kind").appendChild(o);
});

function age(ms) {
  if (!ms) return {text: "date unknown", cls: ""};
  const h = (Date.now() - ms) / 3600000;
  const text = h < 1 ? Math.max(1, Math.round(h * 60)) + " min ago" : Math.round(h) + "h ago";
  return {text, cls: h < 6 ? "cool" : h < 16 ? "warm" : "hot"};
}

function draw() {
  const q = $("q").value.toLowerCase(), kind = $("kind").value, hide = $("hide").checked;
  const list = $("list"); list.textContent = "";
  let shown = 0;
  // Checked in the browser too, because the page can be hours old.
  const live = JOBS.filter(j => !j.p || Date.now() - j.p < __HOURS__ * 3600000);
  const sure = live.filter(j => j.v), pool = $("unsure").checked ? live : sure;
  $("unsureText").textContent = "show date not confirmed (" + (live.length - sure.length) + ")";
  pool.forEach(j => {
    const text = (j.c + " " + j.t + " " + j.l).toLowerCase();
    if (q && !text.includes(q)) return;
    if (kind && !j.a.includes(kind)) return;
    if (hide && done.has(j.k)) return;
    shown++;
    const row = document.createElement("div");
    row.className = "job" + (done.has(j.k) ? " done" : "");
    const left = document.createElement("div");
    const co = document.createElement("span"); co.className = "co"; co.textContent = j.c;
    const ti = document.createElement("div"); ti.className = "ti"; ti.textContent = j.t;
    left.append(co);
    if (j.n) { const n = document.createElement("span"); n.className = "new"; n.textContent = "NEW"; left.append(n); }
    left.append(ti);
    const ap = document.createElement("a");
    ap.className = "apply"; ap.href = j.u; ap.target = "_blank"; ap.rel = "noopener noreferrer"; ap.textContent = "Apply";
    const meta = document.createElement("div"); meta.className = "meta";
    const a = age(j.p);
    const ageEl = document.createElement("span"); ageEl.className = "age " + a.cls; ageEl.textContent = a.text;
    if (j.p && !j.v) {
      ageEl.textContent = "listed " + a.text; ageEl.className = "age";
      ageEl.title = "The employer's own posting date could not be read, so this job may be older.";
      ageEl.append(" (employer date unconfirmed)");
    }
    meta.append(ageEl, " | " + (j.l || "location not listed") + " | " + j.a.join(", ") + " | ");
    const btn = document.createElement("a"); btn.href = "#"; btn.style.color = "#8b98a5";
    btn.textContent = done.has(j.k) ? "undo applied" : "mark applied";
    btn.onclick = e => { e.preventDefault(); done.has(j.k) ? done.delete(j.k) : done.add(j.k);
      localStorage.setItem("applied", JSON.stringify([...done])); draw(); };
    meta.append(btn);
    row.append(left, ap, meta); list.append(row);
  });
  if (!shown) { const e = document.createElement("div"); e.className = "empty"; e.textContent = "Nothing matches right now."; list.append(e); }
  $("sub").textContent = shown + " of " + pool.length + " matches from the last " + __HOURS__ + " hours. Page built " + new Date(BUILT).toLocaleTimeString() + ".";
}
["q", "kind", "hide", "unsure"].forEach(id => $(id).addEventListener("input", draw));
draw();
</script></body></html>
"""


def write_page(jobs, new_keys):
    """Write docs/index.html with every fresh match."""
    data = [{
        "k": j["key"], "c": j["company"], "t": j["title"], "l": j["location"],
        "p": int(j["posted"] * 1000) if j["posted"] else None,
        "a": j["alerts"], "u": j["url"], "n": j["key"] in new_keys, "v": j["confirmed"],
    } for j in jobs]
    data.sort(key=lambda d: d["p"] or 0, reverse=True)
    blob = json.dumps(data).replace("</", "<\\/")   # keeps the script tag safe
    page = (PAGE_TEMPLATE.replace("__DATA__", blob)
            .replace("__BUILT__", str(int(time.time() * 1000)))
            .replace("__HOURS__", str(MAX_AGE_HOURS)))
    PAGE_DIR.mkdir(exist_ok=True)
    (PAGE_DIR / "index.html").write_text(page, encoding="utf-8")


def main():
    started = time.time()
    boards = all_boards()
    print("Watching boards: " + ", ".join(f"{k} {len(v)}" for k, v in boards.items()),
          file=sys.stderr)

    def in_time(fn):
        """Skip boards once the time budget is spent, so a run always finishes."""
        return lambda b: fn(b) if time.time() - started < BOARD_MINUTES * 60 else []

    # Fastest sources first, so the dedupe step keeps the fastest copy.
    all_jobs = []
    all_jobs += run_parallel(in_time(gh_board), sorted(boards["greenhouse"]))
    all_jobs += run_parallel(in_time(lever_board), sorted(boards["lever"]))
    all_jobs += run_parallel(in_time(ashby_board), sorted(boards["ashby"]))
    all_jobs += run_parallel(in_time(smart_board), sorted(boards["smart"]))
    all_jobs += run_parallel(in_time(workday_board), sorted(boards["workday"]), workers=WORKDAY_WORKERS)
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
    unique, seen_pairs, seen_links = [], set(), set()
    for j in matched:
        pair = (j["company"].lower().strip(), j["title"].lower().strip(), j["location"].lower())
        link = job_link_id(j["url"])
        if pair not in seen_pairs and link not in seen_links:
            seen_pairs.add(pair)
            seen_links.add(link)
            unique.append(j)
    matched = unique

    seen = load_seen() or set()

    # Freshness rule: nothing older than MAX_AGE_HOURS.
    cutoff = time.time() - MAX_AGE_HOURS * 3600

    def is_fresh(j):
        return j["posted"] >= cutoff if j["posted"] else SHOW_UNDATED

    # First by the listing site's date (free), then by the employer's own date.
    fresh = [j for j in matched if is_fresh(j)]
    check_employer_dates(fresh)
    fresh = [j for j in fresh if is_fresh(j)]

    # Job board page: everything fresh, not only the new ones. Alerts are only
    # for confirmed jobs; the rest go in a separate "date not confirmed" list.
    new_jobs = [j for j in fresh if j["confirmed"] and j["key"] not in seen]
    new_jobs.sort(key=lambda j: j["posted"] or 0, reverse=True)
    new_keys = {j["key"] for j in new_jobs}
    write_page(fresh, new_keys)
    write_readme(fresh, new_keys)

    # Leave unconfirmed jobs out, so they still alert if a later check confirms them.
    unconfirmed = {j["key"] for j in fresh if not j["confirmed"]}
    seen.update(j["key"] for j in matched if j["key"] not in unconfirmed)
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
