"""MULTI-BOOK + POLYMARKET PRICE SNAPSHOT (paper research only; no bets, no live-app changes).

Two slots a day (see .github/workflows/paper-books.yml):
  * morning  (~10:26 CT): The Odds API (US region; regulated + offshore books as returned), OddsPapi (Pinnacle and
    Polymarket US, one odds-by-tournaments call each), Polymarket international (Gamma API, public) for today's games.
  * nhl      (~4:35 PM CST): The Odds API NHL only + Polymarket NHL, so the nhl_multibook paper variant has extra
    second prices close to puck drop (the NHL paper rule logs 0-75 min before the game).
Output: fiveyear/live/snap/<date>/books.json.gz = {"date", "slots": {"morning": {...}, "nhl": {...}}}; every source has
its own fetched_at and the quota numbers it reported. Usage ledger: fiveyear/live/books_usage.json.

QUOTA GUARDS (keys come only from env vars ODDS_API_KEY / ODDSPAPI_KEY = the repo's GitHub secrets; never printed):
  * The Odds API (free 500 credits/month; cost of an /odds call = markets x regions; /sports and /events are free):
    paid calls only for sports that have games in the window (free /events check); morning budget 9 credits, NHL slot
    3 credits; a paid call is skipped if used + cost would pass 80% of the monthly limit (limit = used + remaining from
    the response headers, which count ALL use of the key).
  * OddsPapi (free plan 250/month; shadow_fair.py uses the same key, ~2/day so far, cap 230): 2 billable calls a
    day (morning; odds-by-tournaments takes ONE bookmaker per call: pinnacle, polymarket.us)
    plus a one-time participant-name lookup per sport (cached in fiveyear/live/cache/oddspapi/); each call is skipped
    when /v4/account (unmetered) says request_count + 1 > 80% of request_limit.
  python3 fiveyear/live/books_snap.py --slot morning|nhl [--date D] [--out DIR] [--dry]
"""
import argparse, datetime as dt, gzip, json, os, re, subprocess, sys, time, urllib.error, urllib.parse, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C

OA = "https://api.the-odds-api.com/v4"
OP = "https://api.oddspapi.io/v4"
GAMMA = "https://gamma-api.polymarket.com"
USAGE = os.path.join(C.LIVE, "books_usage.json")
OP_CACHE = os.path.join(C.LIVE, "cache", "oddspapi")
CAP_FRAC = 0.80
# priority order; (odds-api key, markets, ESPN sport, OddsPapi tournament id, Polymarket series id)
SPORTS = [
    ("NHL", "icehockey_nhl", "h2h,spreads,totals", 234, 10346),
    ("NBA", "basketball_nba", "h2h,spreads,totals", 132, 10345),
    ("NFL", "americanfootball_nfl", "h2h,spreads,totals", 31, 12185),
    ("MLB", "baseball_mlb", "h2h,spreads,totals", 109, 3),
    ("CFB", "americanfootball_ncaaf", "h2h,spreads,totals", 27653, 12756),
    ("CBB", "basketball_ncaab", "h2h,spreads,totals", 648, 10470),
    ("EPL", "soccer_epl", "h2h,totals", 17, 10188),
]
SLOT_BUDGET = {"morning": 9, "nhl": 3}
OP_BOOKS = ["pinnacle", "polymarket.us"]      # 2 calls a day (~62/month)


def log(*a):
    print(*a, flush=True)


def clean_err(e, key):
    s = repr(e)
    return s.replace(key, "***") if key else s


# ---------------- usage ledger ----------------
def usage_load(month):
    u = C.rjson(USAGE) or {}
    if u.get("month") != month:
        u = {"month": month, "oddsapi": {}, "oddspapi": {}, "days": {}}
    return u


# ---------------- The Odds API ----------------
class OddsAPI:
    def __init__(self, key):
        self.key, self.used, self.remaining, self.spent = key, None, None, 0
        self.calls = []

    def get(self, path, **q):
        q["apiKey"] = self.key
        url = OA + path + "?" + urllib.parse.urlencode(q)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "paper-log"}), timeout=40) as r:
                h = r.headers
                body = json.loads(r.read())
                st = r.status
        except urllib.error.HTTPError as e:
            h, body, st = e.headers, None, e.code
        except Exception as e:   # noqa: BLE001
            self.calls.append({"path": path, "error": clean_err(e, self.key)})
            return None
        last = h.get("x-requests-last")
        if h.get("x-requests-used") is not None:
            self.used = int(float(h.get("x-requests-used")))
            self.remaining = int(float(h.get("x-requests-remaining")))
        self.calls.append({"path": path, "status": st, "cost": int(float(last)) if last else 0, "used": self.used,
                           "remaining": self.remaining, "at": C.iso_s(C.now_utc())})
        if last:
            self.spent += int(float(last))
        return body

    def limit(self):
        return None if self.used is None else self.used + self.remaining

    def can_spend(self, cost):
        if self.used is None:
            return False
        return self.used + cost <= CAP_FRAC * self.limit()


def parse_oddsapi_event(ev):
    h, a = ev.get("home_team"), ev.get("away_team")
    books = {}
    for b in ev.get("bookmakers") or []:
        rec = {"last_update": b.get("last_update")}
        for m in b.get("markets") or []:
            oc = {o.get("name"): o for o in m.get("outcomes") or []}
            if m["key"] == "h2h":
                if h in oc and a in oc:
                    rec["ml"] = [oc[h]["price"], oc[a]["price"]] + ([oc["Draw"]["price"]] if "Draw" in oc else [])
            elif m["key"] == "spreads":
                if h in oc and a in oc:
                    rec["spread"] = [oc[h].get("point"), oc[h]["price"], oc[a]["price"]]
            elif m["key"] == "totals":
                if "Over" in oc and "Under" in oc:
                    rec["total"] = [oc["Over"].get("point"), oc["Over"]["price"], oc["Under"]["price"]]
        books[b["key"]] = rec
    return {"id": ev.get("id"), "home": h, "away": a, "commence": ev.get("commence_time"), "books": books}


# ---------------- OddsPapi ----------------
def op_get(path, key, **q):
    q["apiKey"] = key
    url = OP + path + "?" + urllib.parse.urlencode(q)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "paper-log"}), timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:300].decode("utf-8", "replace")
    except Exception as e:   # noqa: BLE001
        return None, clean_err(e, key)


def op_quota(acct):
    """(request_limit, request_count) of the current (else active) subscription in /v4/account (fields nested in
    subscriptions[]; the body also holds the api key, so it is never stored or printed)."""
    subs = acct.get("subscriptions") or []
    cur = [x for x in subs if x.get("subscription_id") == acct.get("current_subscription_id")] or \
          [x for x in subs if x.get("is_active")] or subs
    if cur:
        return cur[0].get("request_limit"), cur[0].get("request_count")
    return acct.get("request_limit"), acct.get("request_count")


def op_compact(fx, names):
    """keep main lines only: per book, market id -> outcome id -> [price, changedAt, line?]."""
    out = {"fixtureId": fx.get("fixtureId"), "tournamentId": fx.get("tournamentId"), "start": fx.get("startTime"),
           "p1": fx.get("participant1Id"), "p2": fx.get("participant2Id"),
           "p1_name": fx.get("participant1Name") or names.get(str(fx.get("participant1Id"))),
           "p2_name": fx.get("participant2Name") or names.get(str(fx.get("participant2Id"))), "books": {}}
    for b, data in (fx.get("bookmakerOdds") or {}).items():
        if not data:
            continue
        mk = {}
        for mid, m in (data.get("markets") or {}).items():
            oc = {}
            for oid, o in (m.get("outcomes") or {}).items():
                pl = (o.get("players") or {})
                p = pl.get("0") or next(iter(pl.values()), None)
                if not p or not p.get("price"):
                    continue
                if p.get("mainLine") is False:
                    continue
                em = p.get("exchangeMeta") or {}
                oc[oid] = [p.get("price"), p.get("changedAt"), p.get("active", True)]
                if em:
                    oc[oid].append({k: em.get(k) for k in ("back", "lay") if em.get(k)})
            if oc:
                mk[mid] = {"bmid": m.get("bookmakerMarketId"), "o": oc}
        out["books"][b] = {"suspended": data.get("suspended"), "markets": mk}
    return out


# ---------------- Polymarket (Gamma, public) ----------------
def curl_json(url):
    try:
        r = subprocess.run(["curl", "-s", "--compressed", "--max-time", "40", "-A", "Mozilla/5.0", url], capture_output=True, timeout=60)
        return json.loads(r.stdout)
    except Exception:   # noqa: BLE001
        return None


def polymarket(series_id, dates, prefix):
    out, off = [], 0
    for _ in range(6):
        d = curl_json("%s/events?series_id=%s&closed=false&limit=100&offset=%d" % (GAMMA, series_id, off))
        if not isinstance(d, list):
            break
        for e in d:
            if not any(e.get("slug", "").endswith(x) for x in dates):
                continue
            ms = []
            for m in e.get("markets") or []:
                if m.get("sportsMarketType") not in ("moneyline", "spreads", "totals") or m.get("closed"):
                    continue
                fs = m.get("feeSchedule") or {}
                if not m.get("acceptingOrders"):
                    continue
                ms.append({"type": m.get("sportsMarketType"), "line": m.get("line"),
                           "outcomes": json.loads(m.get("outcomes") or "[]"), "bid0": m.get("bestBid"), "ask0": m.get("bestAsk"),
                           "last": m.get("lastTradePrice"), "liq": round(float(m.get("liquidityNum") or 0)),
                           "fee": [fs.get("rate"), fs.get("exponent")] if m.get("feesEnabled") else [0, 1]})
            out.append({"slug": e.get("slug"), "title": e.get("title"), "start": e.get("startTime"), "markets": ms})
        if len(d) < 100:
            break
        off += 100
    return out


# ---------------- ESPN matching ----------------
def _n(s):
    return C.norm(s).replace("st ", "state ")


def team_match(name, t):
    n = _n(name)
    if not n:
        return False
    cands = {_n(t.get("name")), _n(t.get("short")), _n(t.get("nick")), _n(t.get("loc"))} - {""}
    return n in cands or _n(t.get("name")) in n or n in _n(t.get("name")) or (
        _n(t.get("nick")) and _n(t.get("nick")) in n.split()[-1:] and _n(t.get("loc"))[:4] == n[:4])


def espn_match(rows, home, away, start):
    best = None
    for g in rows:
        try:
            dtm = abs((C.parse_iso(g["start"]) - C.parse_iso(start)).total_seconds()) / 3600
        except Exception:   # noqa: BLE001
            dtm = 0
        if dtm > 4:
            continue
        if team_match(home, g["home"]) and team_match(away, g["away"]):
            return g["id"]
        if best is None and team_match(home, g["away"]) and team_match(away, g["home"]):
            best = g["id"] + "|swapped"
    return best


def pm_match(rows, ev):
    """Polymarket event -> ESPN gid via moneyline outcome names (team nicknames / schools) and start time."""
    ml = next((m for m in ev["markets"] if m["type"] == "moneyline" and len(m["outcomes"]) >= 2), None)
    if not ml or not ev.get("start"):
        return None
    a, b = ml["outcomes"][0], ml["outcomes"][1]
    for g in rows:
        if abs((C.parse_iso(g["start"]) - C.parse_iso(ev["start"])).total_seconds()) > 4 * 3600:
            continue
        if team_match(a, g["away"]) and team_match(b, g["home"]):
            return g["id"] + "|o0=away"
        if team_match(a, g["home"]) and team_match(b, g["away"]):
            return g["id"] + "|o0=home"
    return None


# ---------------- main ----------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", choices=["morning", "nhl"], required=True)
    ap.add_argument("--date", default=None)
    ap.add_argument("--out", default=os.path.join(C.LIVE, "snap"))
    ap.add_argument("--dry", action="store_true", help="no paid calls (free endpoints + Polymarket only)")
    ap.add_argument("--sources", default="oddsapi,oddspapi,polymarket", help="comma list (tests)")
    ap.add_argument("--force", action="store_true", help="TEST: refetch the given sources into an existing slot")
    a = ap.parse_args()
    date = a.date or C.today_ct()
    now = C.now_utc()
    month = now.astimezone(C.CT).strftime("%Y-%m")
    p_out = os.path.join(a.out, date, "books.json.gz")
    doc = C.rgz(p_out) or {"date": date, "slots": {}}
    if a.slot in doc["slots"] and not a.dry and not a.force:
        log("slot", a.slot, "already saved for", date); return 0
    src = set(a.sources.split(","))
    slot = {"started_at": C.iso_s(now), "oddsapi": {}, "oddspapi": {}, "polymarket": {}, "errors": []}
    if a.force and a.slot in doc["slots"]:
        old = doc["slots"][a.slot]
        slot = {k: v for k, v in old.items() if not any(k.startswith(x) for x in src)}
        slot.update({x: {} for x in src}); slot["errors"] = []; slot["refetched_at"] = C.iso_s(now)
    sports = SPORTS if a.slot == "morning" else [s for s in SPORTS if s[0] == "NHL"]
    U = usage_load(month)
    d0 = dt.date.fromisoformat(date)
    # window: from now (or the board time for back-dated runs) to 6 AM CT the next day; NHL slot: next 7 hours
    t_from = max(now, C.board_dt(date, "00:00")) if date >= C.today_ct() else C.board_dt(date, "00:00")
    t_to = C.board_dt((d0 + dt.timedelta(days=1)).isoformat(), "06:00") if a.slot == "morning" else now + dt.timedelta(hours=7)
    fmt = lambda t: t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    espn = {}
    for sp, *_ in sports:
        try:
            espn[sp] = [g for g in C.scoreboard(sp, date)[0]]
        except Exception as e:   # noqa: BLE001
            espn[sp] = []; slot["errors"].append("espn %s %r" % (sp, e))

    # ---- The Odds API ----
    key = os.environ.get("ODDS_API_KEY", "").strip()
    if "oddsapi" not in src:
        pass
    elif key:
        O = OddsAPI(key)
        O.get("/sports")                       # free: reads the quota headers
        budget = SLOT_BUDGET[a.slot]
        for sp, okey, markets, _, _ in sports:
            ncost = len(markets.split(","))
            rec = {"markets": markets}
            ev = O.get("/sports/%s/events" % okey, commenceTimeFrom=fmt(t_from), commenceTimeTo=fmt(t_to), dateFormat="iso")
            rec["n_events"] = len(ev) if isinstance(ev, list) else None
            if not ev:
                rec["skipped"] = "no games in window"
            elif a.dry:
                rec["skipped"] = "dry run"
            elif ncost > budget:
                rec["skipped"] = "slot budget used (%d left, cost %d)" % (budget, ncost)
            elif not O.can_spend(ncost):
                rec["skipped"] = "monthly 80%% guard (used %s of %s)" % (O.used, O.limit())
            else:
                body = O.get("/sports/%s/odds" % okey, regions="us", markets=markets, oddsFormat="decimal",
                             commenceTimeFrom=fmt(t_from), commenceTimeTo=fmt(t_to), dateFormat="iso")
                rec["fetched_at"] = C.iso_s(C.now_utc())
                rec["cost"] = O.calls[-1].get("cost")
                budget -= rec["cost"] or ncost
                if isinstance(body, list):
                    games = []
                    for e in body:
                        g = parse_oddsapi_event(e)
                        g["espn"] = espn_match(espn.get(sp, []), g["home"], g["away"], g["commence"]) if espn.get(sp) else None
                        games.append(g)
                    rec["games"] = games
                else:
                    rec["error"] = "no body (status %s)" % O.calls[-1].get("status")
            slot["oddsapi"][sp] = rec
            log("odds-api", sp, {k: v for k, v in rec.items() if k != "games"}, "games", len(rec.get("games") or []))
        slot["oddsapi_quota"] = {"used": O.used, "remaining": O.remaining, "limit": O.limit(), "spent_this_run": O.spent,
                                 "cap_frac": CAP_FRAC, "calls": O.calls}
        U["oddsapi"] = {"used": O.used, "remaining": O.remaining, "limit": O.limit(), "at": C.iso_s(C.now_utc())}
        U["days"].setdefault(date, {})["oddsapi_%s" % a.slot] = O.spent
        log("odds-api quota: used %s remaining %s (this run %d credits)" % (O.used, O.remaining, O.spent))
    else:
        slot["errors"].append("ODDS_API_KEY not set - Odds API skipped")

    # ---- OddsPapi (morning only; 1 billable call) ----
    pkey = os.environ.get("ODDSPAPI_KEY", "").strip()
    if "oddspapi" not in src:
        pass
    elif a.slot == "morning" and pkey:
        st, acct = op_get("/account", pkey)          # unmetered
        lim = cnt = None
        if isinstance(acct, dict):
            lim, cnt = op_quota(acct)
        rec = {"account_status": st, "request_limit": lim, "request_count_before": cnt}
        if st != 200 and not isinstance(acct, dict):
            rec["account_note"] = str(acct)[:200]
        try:
            lim_i, cnt_i = int(lim), int(cnt)
        except (TypeError, ValueError):
            lim_i = cnt_i = None
        if a.dry:
            rec["skipped"] = "dry run"
        elif lim_i is None:
            rec["skipped"] = "could not read OddsPapi quota from /account - not spending"
        elif cnt_i + 1 > CAP_FRAC * lim_i:
            rec["skipped"] = "monthly 80%% guard (%d of %d)" % (cnt_i, lim_i)
        else:
            os.makedirs(OP_CACHE, exist_ok=True)
            pnames = C.rgz(os.path.join(OP_CACHE, "participants.json.gz")) or C.rjson(os.path.join(OP_CACHE, "participants.json")) or {}
            tids = [s[3] for s in sports if espn.get(s[0])]
            if tids:
                merged, rec["calls"], rec["per_book"] = {}, 0, {}
                for bk in OP_BOOKS:            # the endpoint takes exactly ONE bookmaker per call
                    if cnt_i + rec["calls"] + 1 > CAP_FRAC * lim_i:
                        rec["per_book"][bk] = "skipped: monthly 80% guard"; continue
                    st2, body = op_get("/odds-by-tournaments", pkey, tournamentIds=",".join(map(str, tids)), bookmaker=bk,
                                       oddsFormat="decimal")
                    rec["calls"] += 1
                    lst = body if isinstance(body, list) else (body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), list) else None)
                    rec["per_book"][bk] = {"status": st2, "fixtures": len(lst) if lst is not None else None,
                                           "fetched_at": C.iso_s(C.now_utc())}
                    if lst is None:
                        rec["per_book"][bk]["error"] = str(body)[:300]; continue
                    for f in lst:
                        m = merged.setdefault(f.get("fixtureId"), dict(f, bookmakerOdds={}))
                        m["bookmakerOdds"].update(f.get("bookmakerOdds") or {})
                    time.sleep(1.1)            # endpoint cooldown 1000 ms
                rec["fetched_at"] = C.iso_s(C.now_utc())
                fx = list(merged.values()) if merged else None
                if fx is None:
                    rec["error"] = "no odds returned"
                else:
                    t_lo, t_hi = fmt(t_from)[:16], fmt(t_to)[:16]
                    keep = [f for f in fx if t_lo <= str(f.get("startTime") or "")[:16] <= t_hi]
                    # one-time participant names per sport (cached; at most 2 lookups a run)
                    missing = sorted({f.get("sportId") for f in keep for pid in (f.get("participant1Id"), f.get("participant2Id"))
                                      if not f.get("participant1Name") and str(pid) not in pnames} - {None})
                    for sid in missing[:2]:
                        if cnt_i + rec["calls"] + 1 > CAP_FRAC * lim_i:
                            break
                        time.sleep(1.2)        # cooldown (a 2nd quick call got 429 on Dec 16)
                        st3, pb = op_get("/participants", pkey, sportId=sid)
                        rec["calls"] += 1
                        if isinstance(pb, dict):
                            for k, v in pb.items():
                                pnames[str(k)] = v if isinstance(v, str) else (v or {}).get("name")
                        elif isinstance(pb, list):
                            for p in pb:
                                pnames[str(p.get("participantId") or p.get("id"))] = p.get("participantName") or p.get("name")
                        rec.setdefault("participant_lookups", []).append({"sportId": sid, "status": st3})
                    C.wgz(os.path.join(OP_CACHE, "participants.json.gz"), pnames)
                    sp_of = {s[3]: s[0] for s in sports}
                    games = []
                    for f in keep:
                        g = op_compact(f, pnames)
                        sp = sp_of.get(g["tournamentId"])
                        g["sport"] = sp
                        if sp and espn.get(sp) and g["p1_name"] and g["p2_name"]:
                            g["espn"] = espn_match(espn[sp], g["p1_name"], g["p2_name"], g["start"])
                        games.append(g)
                    rec["n_fixtures_all"] = len(fx); rec["games"] = games
            else:
                rec["skipped"] = "no games today in these sports"
            st4, acct2 = op_get("/account", pkey)
            if isinstance(acct2, dict):
                rec["request_count_after"] = op_quota(acct2)[1]
        slot["oddspapi"] = rec
        U["oddspapi"] = {"request_limit": lim, "request_count": rec.get("request_count_after", cnt), "at": C.iso_s(C.now_utc())}
        U["days"].setdefault(date, {})["oddspapi"] = rec.get("calls", 0)
        log("oddspapi", {k: v for k, v in rec.items() if k != "games"}, "games", len(rec.get("games") or []))
    elif a.slot == "morning":
        slot["errors"].append("ODDSPAPI_KEY not set - OddsPapi skipped")

    # ---- Polymarket international (public Gamma API) ----
    dates = [date, (d0 + dt.timedelta(days=1)).isoformat()]
    for sp, _, _, _, ser in sports:
        if not espn.get(sp) or "polymarket" not in src:
            continue
        t = C.iso_s(C.now_utc())
        evs = polymarket(ser, dates, sp)
        for e in evs:
            e["espn"] = pm_match(espn[sp], e)
        evs = [e for e in evs if e["espn"]]
        slot["polymarket"][sp] = {"fetched_at": t, "events": evs}
        log("polymarket", sp, len(evs), "events,", sum(1 for e in evs if e["espn"]), "matched to ESPN")

    slot["finished_at"] = C.iso_s(C.now_utc())
    if a.dry:
        log("dry run: nothing written"); return 0
    doc["slots"][a.slot] = slot
    C.wgz(p_out, doc)
    U["days"] = {k: v for k, v in sorted(U["days"].items())[-40:]}
    C.wjson(USAGE, U)
    log("saved", p_out, "%.1f KB" % (os.path.getsize(p_out) / 1024))
    return 0


if __name__ == "__main__":
    sys.exit(main())
