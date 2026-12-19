"""Past game results from ESPN's free scoreboard, one cached file per sport per date.

results(sport, date) -> list of {"id", "start" (ISO UTC), "away", "home" (team dicts like the engine's), "as", "hs"
(final scores or None), "done", "neutral", "league"}. Used only for games that STARTED before the replay time.
Sports: NBA NHL NFL CBB CFB, soccer leagues EPL LALIGA SERIEA BUNDESLIGA LIGUE1 UCL UEL MLS LIGAMX, UFC, ATP WTA.
"""
import datetime as dt, gzip, json, os, time, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, "data", "results")
PATH = {"NBA": "basketball/nba", "NHL": "hockey/nhl", "NFL": "football/nfl", "MLB": "baseball/mlb", "WNBA": "basketball/wnba",
        "CBB": "basketball/mens-college-basketball", "CFB": "football/college-football",
        "EPL": "soccer/eng.1", "LALIGA": "soccer/esp.1", "SERIEA": "soccer/ita.1", "BUNDESLIGA": "soccer/ger.1",
        "LIGUE1": "soccer/fra.1", "UCL": "soccer/uefa.champions", "UEL": "soccer/uefa.europa", "MLS": "soccer/usa.1",
        "LIGAMX": "soccer/mex.1", "UFC": "mma/ufc", "ATP": "tennis/atp", "WTA": "tennis/wta"}
EXTRA = {"CBB": "&groups=50&limit=500", "CFB": "&groups=80&limit=500"}


def get(url):
    for i in range(5):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            return json.load(urllib.request.urlopen(req, timeout=30))
        except Exception:
            if i == 4:
                raise
            time.sleep(2 * (i + 1))


def team(c):
    t = c.get("team") or c.get("athlete") or {}
    # UFC/tennis: the athlete id is the competitor's own id
    return {"id": str(t.get("id") or c.get("id") or ""), "name": t.get("displayName") or t.get("fullName") or "",
            "short": t.get("shortDisplayName") or t.get("shortName") or "", "loc": t.get("location") or "",
            "nick": t.get("name") or "", "ab": t.get("abbreviation") or ""}


def lines(x):
    """Per-period scores (quarters, halves, periods, tennis set games; OT periods appended)."""
    out = []
    for l in x.get("linescores") or []:
        try:
            out.append(float(l.get("value", l.get("displayValue"))))
        except (TypeError, ValueError):
            out.append(None)
    return out


def parse(ev, league):
    out = []
    comps = ev.get("competitions") or []
    for c in comps:          # UFC / tennis: one event, many bouts or matches
        cs = c.get("competitors") or []
        if len(cs) != 2:
            continue
        by = {x.get("homeAway"): x for x in cs}
        if "home" not in by or "away" not in by:
            by = {"away": cs[0], "home": cs[1]}
        st = (c.get("status") or ev.get("status") or {}).get("type") or {}
        def sc(x):
            try:
                return float(x.get("score")) if x.get("score") not in (None, "") else None
            except (TypeError, ValueError):
                return None
        out.append({"id": str(c.get("id") or ev.get("id")), "event": str(ev.get("id")),
                    "start": c.get("date") or ev.get("date"), "league": league,
                    "away": team(by["away"]), "home": team(by["home"]), "as": sc(by["away"]), "hs": sc(by["home"]),
                    "aw": by["away"].get("winner"), "hw": by["home"].get("winner"),
                    "al": lines(by["away"]), "hl": lines(by["home"]),
                    "done": bool(st.get("completed")), "neutral": bool(c.get("neutralSite")),
                    "surface": (c.get("venue") or {}).get("court") or ev.get("surface")})
    return out


def results(sport, date):
    """All games ESPN lists for that local date (yyyy-mm-dd)."""
    p = os.path.join(CACHE, sport, date + ".json.gz")
    if os.path.exists(p):
        rows = json.load(gzip.open(p, "rt"))
        if not rows or "al" in rows[0]:        # v2 cache (with per-period scores); else refetch once
            return rows
    d = get("https://site.api.espn.com/apis/site/v2/sports/%s/scoreboard?dates=%s%s"
            % (PATH[sport], date.replace("-", ""), EXTRA.get(sport, "")))
    rows = []
    for ev in d.get("events", []):
        rows += parse(ev, sport)
    if sport == "CFB":    # FCS too
        d2 = get("https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard?dates=%s&groups=81&limit=500"
                 % date.replace("-", ""))
        ids = {r["id"] for r in rows}
        for ev in d2.get("events", []):
            rows += [r for r in parse(ev, sport) if r["id"] not in ids]
    today = dt.date.today().isoformat()
    if date < today:     # never cache today or later (scores still changing)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with gzip.open(p + ".tmp", "wt") as fh:
            json.dump(rows, fh)
        os.replace(p + ".tmp", p)
    return rows


def history(sport, start, end):
    """Every game from start to end inclusive (dates as yyyy-mm-dd)."""
    out, d = [], dt.date.fromisoformat(start)
    while d <= dt.date.fromisoformat(end):
        out += results(sport, d.isoformat())
        d += dt.timedelta(days=1)
    return out


def before(games, t_iso):
    """Finished games that started strictly before t_iso (UTC ISO). The point-in-time guard for every model."""
    return [g for g in games if g["done"] and g["as"] is not None and g["hs"] is not None
            and (g["start"] or "9999") < t_iso]


if __name__ == "__main__":
    import sys
    sport, a, b = sys.argv[1:4]
    n = len(history(sport, a, b))
    print(sport, a, b, n, "games")
