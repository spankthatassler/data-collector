"""Shared helpers for the FREE daily paper log (fiveyear/live). Public endpoints only (ESPN, Kalshi, NHL, DailyFaceoff);
no keys, no secrets. Read-only use of research code/data; anything new is written under fiveyear/live/.

Live caches (committed, so each GitHub run only fetches what is new):
  fiveyear/live/cache/results/<SPORT>/<date>.json.gz   ESPN scoreboard rows (same format as replay/data/results)
  fiveyear/live/cache/box/<SPORT>/<date>.json.gz       ESPN box scores (same format as fiveyear/data/box)
The research caches (replay/data/results, fiveyear/data/box) are read first and never written.
"""
import datetime as dt, gzip, json, os, re, sys, time, unicodedata, urllib.error, urllib.parse, urllib.request
from zoneinfo import ZoneInfo

LIVE = os.path.dirname(os.path.abspath(__file__))
FY = os.path.dirname(LIVE)
ROOT = os.path.dirname(FY)
sys.path.insert(0, os.path.join(ROOT, "replay", "models"))
sys.path.insert(0, FY)
import results as RES          # noqa: E402  (parse() only; its own cache is never written by these scripts)

CT = ZoneInfo("America/Chicago")
K = "https://api.elections.kalshi.com/trade-api/v2"
UA = {"User-Agent": "Mozilla/5.0 (paper-log)"}
MON = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
KFEE = 0.07


# ---------------- time ----------------
def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    """ESPN-comparable UTC ISO string (minute precision), e.g. 2026-12-17T00:30Z"""
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def iso_s(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_ct():
    return now_utc().astimezone(CT).date().isoformat()


def board_dt(date, hhmm="10:26"):
    d = dt.date.fromisoformat(date)
    h, m = map(int, hhmm.split(":"))
    return dt.datetime(d.year, d.month, d.day, h, m, tzinfo=CT).astimezone(dt.timezone.utc)


def parse_iso(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


# ---------------- io ----------------
def rgz(p):
    try:
        return json.load(gzip.open(p, "rt"))
    except (FileNotFoundError, EOFError, OSError, json.JSONDecodeError):
        return None


def wgz(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with gzip.open(p + ".tmp", "wt") as fh:
        json.dump(obj, fh, separators=(",", ":"))
    os.replace(p + ".tmp", p)


def wjson(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w") as fh:
        json.dump(obj, fh, indent=1)
    os.replace(p + ".tmp", p)


def rjson(p):
    try:
        return json.load(open(p))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


# ---------------- http ----------------
def http_json(url, tries=5, params=None):
    """JSON, or None for 4xx (except 429). Raises after repeated network / 5xx failures."""
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 and e.code != 429:
                return None
            last = e
        except Exception as e:   # noqa: BLE001
            last = e
        time.sleep(1.5 * (i + 1))
    raise RuntimeError("network failure %r %s" % (last, url))


def http_text(url, tries=4):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:   # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError("network failure %r %s" % (last, url))


# ---------------- Kalshi ----------------
def kget(path, params=None):
    return http_json(K + path, tries=6, params=params)


def kmarkets(series=None, event=None, status="open"):
    """every market of a series (or one event), paged. Prices: *_dollars strings."""
    out, cur = [], None
    while True:
        p = {"limit": 1000}
        if series:
            p["series_ticker"] = series
        if event:
            p["event_ticker"] = event
        if status:
            p["status"] = status
        if cur:
            p["cursor"] = cur
        d = kget("/markets", p) or {}
        out += d.get("markets") or []
        cur = d.get("cursor")
        if not cur or not d.get("markets"):
            return out


def fnum(x):
    try:
        return None if x in (None, "") else float(x)
    except (TypeError, ValueError):
        return None


def kq(m):
    """(yes_bid, yes_ask) in dollars from a market dict (new *_dollars fields; old cent fields as fallback)."""
    yb, ya = fnum(m.get("yes_bid_dollars")), fnum(m.get("yes_ask_dollars"))
    if yb is None and m.get("yes_bid") is not None:
        yb = m["yes_bid"] / 100
    if ya is None and m.get("yes_ask") is not None:
        ya = m["yes_ask"] / 100
    return yb, ya


def kfee(p):
    return KFEE * p * (1 - p)


def tradeable(yb, ya, lo=0.03, hi=0.97, max_spread=0.10):
    return yb is not None and ya is not None and lo <= yb <= hi and lo <= ya <= hi and ya - yb <= max_spread + 1e-9 and ya > yb - 1e-9


def kdate(date):
    """2026-12-16 -> 26DEC16 (Kalshi event-ticker date code)"""
    d = dt.date.fromisoformat(date)
    return "%02d%s%02d" % (d.year % 100, MON[d.month - 1], d.day)


def tick_date(event_ticker):
    m = re.search(r"-(\d\d)([A-Z]{3})(\d\d)", event_ticker or "")
    if not m:
        return None
    return "20%s-%02d-%s" % (m.group(1), MON.index(m.group(2)) + 1, m.group(3))


KALIAS = {"NBA": {"GS": "GSW", "NY": "NYK", "SA": "SAS", "NO": "NOP", "UTAH": "UTA", "WSH": "WAS"},
          "NHL": {"UTAH": "UTA"}}


def kab(sport, ab):
    return KALIAS.get(sport, {}).get(ab, ab)


# ---------------- names ----------------
def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z ]", " ", s)
    return " ".join(w for w in s.split() if w not in ("jr", "sr", "ii", "iii", "iv"))


# ---------------- ESPN results / box with live cache ----------------
SHARED_RES = os.path.join(ROOT, "replay", "data", "results")
SHARED_BOX = os.path.join(FY, "data", "box")
LIVE_RES = os.path.join(LIVE, "cache", "results")
LIVE_BOX = os.path.join(LIVE, "cache", "box")


def scoreboard(sport, date):
    """live (uncached) ESPN scoreboard: (rows in results.py format, raw events)"""
    d = http_json("https://site.api.espn.com/apis/site/v2/sports/%s/scoreboard?dates=%s%s"
                  % (RES.PATH[sport], date.replace("-", ""), RES.EXTRA.get(sport, ""))) or {}
    rows = []
    for ev in d.get("events", []):
        rows += RES.parse(ev, sport)
    return rows, d.get("events", [])


def results(sport, date):
    """ESPN results for an ESPN (US) date: research cache, else live cache, else fetch (cached once the date is
    at least 2 days old in Chicago time, so scores are final)."""
    p = os.path.join(SHARED_RES, sport, date + ".json.gz")
    rows = rgz(p)
    if rows is not None and (not rows or "al" in rows[0]):
        return rows
    p2 = os.path.join(LIVE_RES, sport, date + ".json.gz")
    rows = rgz(p2)
    if rows is not None:
        return rows
    rows, _ = scoreboard(sport, date)
    if date <= (dt.date.fromisoformat(today_ct()) - dt.timedelta(days=2)).isoformat():
        wgz(p2, rows)
    return rows


def history(sport, start, end):
    out, d = [], dt.date.fromisoformat(start)
    while d <= dt.date.fromisoformat(end):
        out += results(sport, d.isoformat())
        d += dt.timedelta(days=1)
    return out


def box_day(sport, date, fetch=True):
    """{gid: {start, home, away, players}} for finished games of an ESPN date; research cache first, else live cache,
    else fetched (cached when every game of the day is final, or the date is 2+ days old)."""
    p = os.path.join(SHARED_BOX, sport, date + ".json.gz")
    d = rgz(p)
    if d is not None:
        return d
    p2 = os.path.join(LIVE_BOX, sport, date + ".json.gz")
    d = rgz(p2)
    if d is not None or not fetch:
        return d or {}
    import fetch_box as FB
    gs = results(sport, date)
    done = [g for g in gs if g.get("done")]
    res = {}
    for g in done:
        res[g["id"]] = {"start": g["start"], "home": g["home"]["id"], "away": g["away"]["id"], "players": FB.box(sport, g["id"])}
    old = date <= (dt.date.fromisoformat(today_ct()) - dt.timedelta(days=2)).isoformat()
    if old or (gs and len(done) == len(gs)) or not gs:
        if all(v["players"] is not None for v in res.values()):
            wgz(p2, res)
    return res


def box_range(sport, start, end, fetch_from=None):
    """{date: box_day} for start..end. Days before fetch_from are read only from caches (no network)."""
    out, d = {}, dt.date.fromisoformat(start)
    while d <= dt.date.fromisoformat(end):
        ds = d.isoformat()
        out[ds] = box_day(sport, ds, fetch=(fetch_from is None or ds >= fetch_from))
        d += dt.timedelta(days=1)
    return out


def last_shared_box(sport):
    fs = sorted(os.listdir(os.path.join(SHARED_BOX, sport)))
    return fs[-1][:10] if fs else "2024-01-01"


# ---------------- ESPN odds (per book) ----------------
CORE = {"NBA": "basketball/nba", "WNBA": "basketball/wnba", "NHL": "hockey/nhl", "NFL": "football/nfl",
        "MLB": "baseball/mlb", "CBB": "basketball/mens-college-basketball", "CFB": "football/college-football",
        "EPL": "soccer/eng.1", "LALIGA": "soccer/esp.1", "SERIEA": "soccer/ita.1", "BUNDESLIGA": "soccer/ger.1",
        "LIGUE1": "soccer/fra.1", "UCL": "soccer/uefa.champions", "UEL": "soccer/uefa.europa", "MLS": "soccer/usa.1",
        "LIGAMX": "soccer/mex.1", "UFC": "mma/ufc"}


def espn_odds_raw(sport, gid, event=None):
    sp, lg = CORE[sport].split("/")
    return http_json("https://sports.core.api.espn.com/v2/sports/%s/leagues/%s/events/%s/competitions/%s/odds?limit=60"
                     % (sp, lg, event or gid, gid)) or {}


def book_stages(sport, raw):
    """{book: {"open": {...}, "current": {...}, "close": {...}, "top": {...}}} using fetch_odds' parsers
    (decimal prices; lines validated)."""
    import fetch_odds as FO
    out = {}
    for it in raw.get("items", []):
        book = (it.get("provider") or {}).get("name") or "?"
        if book.lower() in FO.SKIP_BOOKS or "live odds" in book.lower():
            continue
        rec = {}
        for st in ("open", "current", "close", "top"):
            s = FO.stage(it, st)
            if s:
                for k in ("tot", "sp_h"):
                    if s.get(k) is not None and not FO.ok_line(sport, k, s[k]):
                        s[k] = None
                if any(v is not None for v in s.values()):
                    rec[st] = s
        out[book] = rec
    return out


def espn_pred(sport, gid):
    """ESPN predictor gameProjection {home, away, tie} or None."""
    import fetch_pred as FP
    try:
        return FP.pred(sport, gid)
    except Exception:   # noqa: BLE001
        return None
