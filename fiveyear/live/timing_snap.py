"""Free multi-time price snapshot (no API keys): ESPN scoreboard odds, Polymarket game markets, Kalshi game and
NBA prop markets, for today and tomorrow (Chicago). Run several times a day; each run writes one file
<out>/<date>/<HHMM>.json.gz with its own fetched_at, so the same market can be compared across times of day."""
import argparse, concurrent.futures as cf, datetime as dt, json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C            # noqa: E402
import books_snap as B        # noqa: E402

CORE = "https://sports.core.api.espn.com/v2/sports"
PROP_SPORTS = ("NBA", "NHL", "NFL", "CBB")
KALSHI = ["KXNBAGAME", "KXNHLGAME", "KXNFLGAME", "KXNCAAMBGAME", "KXNCAAFGAME", "KXMLBGAME", "KXEPLGAME",
          "KXNBAPTS", "KXNBAREB", "KXNBAAST", "KXNBA3PT"]


def espn(sport, date):
    try:
        _, evs = C.scoreboard(sport, date)
    except Exception as e:   # noqa: BLE001
        return {"error": str(e)[:200]}
    out = []
    for ev in evs:
        comp = (ev.get("competitions") or [{}])[0]
        out.append({"id": ev.get("id"), "date": ev.get("date"), "status": (ev.get("status") or {}).get("type", {}).get("state"),
                    "teams": [(c.get("homeAway"), (c.get("team") or {}).get("abbreviation")) for c in comp.get("competitors") or []],
                    "odds": [{k: v for k, v in o.items() if k not in ("provider", "links")} | {"book": (o.get("provider") or {}).get("name")}
                             for o in comp.get("odds") or [] if isinstance(o, dict)]})
    return out


def props(sport, ev):
    """DraftKings player props for one ESPN event (raw, compact): [athlete id, market type, line, price, open price]."""
    path = C.RES.PATH[sport].split("?")[0]
    comp = ((ev.get("competitions") or [{}])[0]).get("id") or ev.get("id")
    url = "%s/%s/events/%s/competitions/%s/odds/100/propBets?lang=en&region=us&limit=1000" % (
        CORE, path.replace("/", "/leagues/", 1), ev.get("id"), comp)
    out = []
    for page in range(1, 6):
        try:
            d = C.http_json(url + "&page=%d" % page, tries=2)
        except Exception:   # noqa: BLE001
            d = None
        if not d:
            break
        for it in d.get("items") or []:
            o = it.get("odds") or {}
            ref = ((it.get("athlete") or {}).get("$ref") or "")
            out.append([ref.split("/athletes/")[-1].split("?")[0] if ref else None, (it.get("type") or {}).get("name"),
                        (o.get("total") or {}).get("value"), (o.get("american") or {}).get("value"),
                        (o.get("american") or {}).get("open")])
        if page >= int(d.get("pageCount") or 1):
            break
    return out


def injuries(sport):
    try:
        d = C.http_json("https://site.api.espn.com/apis/site/v2/sports/%s/injuries" % C.RES.PATH[sport].split("?")[0], tries=2) or {}
    except Exception:   # noqa: BLE001
        return []
    out = []
    for t in d.get("injuries") or []:
        for i in t.get("injuries") or []:
            a = i.get("athlete") or {}
            out.append([t.get("displayName"), a.get("id") or ((a.get("links") or [{}])[0].get("href") or "")[-12:],
                        a.get("displayName"), i.get("status"), i.get("date"), (i.get("shortComment") or "")[:160]])
    return out


def kalshi(series):
    try:
        ms = C.kmarkets(series=series, status="open")
    except Exception as e:   # noqa: BLE001
        return {"error": str(e)[:200]}
    keep = ("ticker", "event_ticker", "yes_bid", "yes_ask", "no_bid", "no_ask", "last_price", "volume", "open_interest",
            "liquidity", "close_time", "floor_strike", "yes_sub_title")
    return [{k: m.get(k) for k in keep if k in m} for m in ms or []]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    now = C.now_utc()
    today = C.today_ct()
    tom = (dt.date.fromisoformat(today) + dt.timedelta(days=1)).isoformat()
    doc = {"fetched_at": C.iso_s(now), "today": today, "espn": {}, "polymarket": {}, "kalshi": {}, "props": {}, "injuries": {}}
    raw = {}
    for sport, _, _, _, pm_series in B.SPORTS:
        doc["espn"][sport] = {}
        for d in (today, tom):
            try:
                _, evs = C.scoreboard(sport, d)
            except Exception:   # noqa: BLE001
                evs = []
            raw[(sport, d)] = evs
            doc["espn"][sport][d] = espn(sport, d)
        doc["injuries"][sport] = injuries(sport)
        try:
            doc["polymarket"][sport] = B.polymarket(pm_series, [today, tom], "")
        except Exception as e:   # noqa: BLE001
            doc["polymarket"][sport] = {"error": str(e)[:200]}
    todo = [(sp, ev) for (sp, d), evs in raw.items() if sp in PROP_SPORTS for ev in evs
            if ((ev.get("status") or {}).get("type") or {}).get("state") == "pre"]
    with cf.ThreadPoolExecutor(8) as ex:
        for (sp, ev), pr in zip(todo, ex.map(lambda x: props(*x), todo)):
            if pr:
                doc["props"].setdefault(sp, {})[ev.get("id")] = pr
    for s in KALSHI:
        doc["kalshi"][s] = kalshi(s)
    hhmm = now.astimezone(C.CT).strftime("%H%M")
    p = os.path.join(a.out, today, hhmm + ".json.gz")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    C.wgz(p, doc)
    print("espn", sum(len(v) for x in doc["espn"].values() for v in x.values() if isinstance(v, list)),
          "polymarket", sum(len(v) for v in doc["polymarket"].values() if isinstance(v, list)),
          "kalshi", sum(len(v) for v in doc["kalshi"].values() if isinstance(v, list)),
          "prop games", sum(len(v) for v in doc["props"].values()), "props", sum(len(x) for v in doc["props"].values() for x in v.values()),
          "injuries", sum(len(v) for v in doc["injuries"].values()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
