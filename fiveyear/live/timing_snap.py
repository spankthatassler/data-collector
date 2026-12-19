"""Free multi-time price snapshot (no API keys): ESPN scoreboard odds, Polymarket game markets, Kalshi game and
NBA prop markets, for today and tomorrow (Chicago). Run several times a day; each run writes one file
<out>/<date>/<HHMM>.json.gz with its own fetched_at, so the same market can be compared across times of day."""
import argparse, datetime as dt, json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C            # noqa: E402
import books_snap as B        # noqa: E402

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
    doc = {"fetched_at": C.iso_s(now), "today": today, "espn": {}, "polymarket": {}, "kalshi": {}}
    for sport, _, _, _, pm_series in B.SPORTS:
        doc["espn"][sport] = {d: espn(sport, d) for d in (today, tom)}
        try:
            doc["polymarket"][sport] = B.polymarket(pm_series, [today, tom], "")
        except Exception as e:   # noqa: BLE001
            doc["polymarket"][sport] = {"error": str(e)[:200]}
    for s in KALSHI:
        doc["kalshi"][s] = kalshi(s)
    hhmm = now.astimezone(C.CT).strftime("%H%M")
    p = os.path.join(a.out, today, hhmm + ".json.gz")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    C.wgz(p, doc)
    print("espn", sum(len(v) for x in doc["espn"].values() for v in x.values() if isinstance(v, list)),
          "polymarket", sum(len(v) for v in doc["polymarket"].values() if isinstance(v, list)),
          "kalshi", sum(len(v) for v in doc["kalshi"].values() if isinstance(v, list)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
