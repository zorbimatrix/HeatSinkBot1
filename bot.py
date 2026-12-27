#!/usr/bin/env python3
"""HeatSink Bot: hourly PAPER trading with $100 of simulated cash. No broker, no real money.

  python3 bot.py --init     start a new $100 account (refuses if one exists)
  python3 bot.py            one check: fetch prices, apply the rules, save, log
  python3 bot.py --status   show the account without trading

Output starts with PING when there is something to tell the user, otherwise QUIET.
Files: state.json (account), trades.csv (every simulated fill), runs.csv (every check),
dashboard.json (what the dashboard shows, rebuilt from the other three after every check).
"""
import argparse
import csv
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

START_CASH = 100.0
HEAT_MIN = 0.80
SLICE_PCT = 0.15
MAX_SLICES = 3
TRIM_GAIN = 0.03
TRIM_FRACTION = 0.20
STOP_LOSS = -0.08
COOLDOWN = timedelta(minutes=30)
DAILY_LOSS_CAP = 20.0
SPREAD = {"crypto": 0.0075, "stock": 0.0005}  # per side
MAX_STOCK_QUOTE_AGE = timedelta(minutes=20)  # also catches holidays and early closes
MIN_RUN_GAP = timedelta(minutes=10)
OUTAGE_RUNS = 3
EPS = 1e-9

PACIFIC = ZoneInfo("America/Los_Angeles")
# our symbol -> possible Kraken result keys (the first is the one we request)
KRAKEN = {
    "BTC": ("XBTUSD", "XXBTZUSD"), "ETH": ("ETHUSD", "XETHZUSD"),
    "XRP": ("XRPUSD", "XXRPZUSD"), "SOL": ("SOLUSD",),
    "DOGE": ("XDGUSD", "XXDGZUSD"), "ADA": ("ADAUSD",), "LINK": ("LINKUSD",),
    "AVAX": ("AVAXUSD",), "LTC": ("LTCUSD", "XLTCZUSD"), "DOT": ("DOTUSD",),
}
STOCKS = ["NVDA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "AVGO", "TSLA", "BRK-B", "JPM"]
KIND = {**{s: "crypto" for s in KRAKEN}, **{s: "stock" for s in STOCKS}}


# ---------- prices ----------

def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.load(resp)
        except Exception:
            if attempt:
                raise
            time.sleep(1)


def quote(price, low, high, source):
    price, low, high = float(price), float(low), float(high)
    if not (price > 0 and low > 0 and high >= low):
        raise ValueError(f"bad quote price={price} low={low} high={high}")
    return {"price": price, "low": low, "high": high, "source": source}


def kraken_quotes(fetch):
    data = fetch("https://api.kraken.com/0/public/Ticker?pair=" + ",".join(k[0] for k in KRAKEN.values()))
    if data.get("error"):
        raise ValueError(f"Kraken: {data['error']}")
    out = {}
    for sym, keys in KRAKEN.items():
        row = next((data["result"][k] for k in keys if k in data["result"]), None)
        if row:
            try:
                out[sym] = quote(row["c"][0], row["l"][1], row["h"][1], "kraken")  # [1] = last 24h
            except (ValueError, KeyError, IndexError):
                pass
    return out


def coinbase_quote(sym, fetch):
    d = fetch(f"https://api.exchange.coinbase.com/products/{sym}-USD/stats")
    return quote(d["last"], d["low"], d["high"], "coinbase")


def check_age(when, now):
    if not timedelta(minutes=-5) <= now - when <= MAX_STOCK_QUOTE_AGE:
        raise ValueError(f"stale stock quote from {when.isoformat()}")


def yahoo_quote(sym, fetch, now):
    d = fetch(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=1d")
    m = d["chart"]["result"][0]["meta"]
    check_age(datetime.fromtimestamp(m["regularMarketTime"], timezone.utc), now)
    return quote(m["regularMarketPrice"], m["regularMarketDayLow"], m["regularMarketDayHigh"], "yahoo")


def cnbc_quote(sym, fetch, now):
    d = fetch("https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol?symbols="
              f"{sym.replace('-', '.')}&requestMethod=itv&noform=1&output=json")
    q = d["FormattedQuoteResult"]["FormattedQuote"][0]
    check_age(datetime.strptime(q["last_time"], "%Y-%m-%dT%H:%M:%S.%f%z"), now)
    return quote(*(q[k].replace(",", "") for k in ("last", "low", "high")), "cnbc")


def stocks_open(now):
    t = now.astimezone(PACIFIC)
    return t.weekday() < 5 and (6, 30) <= (t.hour, t.minute) < (13, 0)


def fetch_quotes(now, fetch=get_json):
    """Returns ({symbol: quote}, [error, ...]). A symbol with no good quote is left out."""
    quotes, errors = {}, []
    try:
        quotes.update(kraken_quotes(fetch))
    except Exception as e:
        errors.append(f"kraken: {e}")
    for sym in KRAKEN:
        if sym not in quotes:
            try:
                quotes[sym] = coinbase_quote(sym, fetch)
            except Exception as e:
                errors.append(f"{sym} coinbase: {e}")
    if stocks_open(now):
        for sym in STOCKS:
            fails = []
            for source in (yahoo_quote, cnbc_quote):
                try:
                    quotes[sym] = source(sym, fetch, now)
                    break
                except Exception as e:
                    fails.append(f"{sym} {source.__name__}: {e}")
            else:
                errors += fails
    return quotes, errors


# ---------- account ----------

def new_state():
    return {"cash": START_CASH, "positions": {}, "cooldown_until": {}, "realized": 0.0,
            "day": None, "day_start_equity": START_CASH, "buys_paused": False,
            "last_equity": START_CASH, "last_run": None, "failed_runs": 0}


def value(sym, pos):
    """What selling the whole position would bring in now, after the spread."""
    return pos["qty"] * pos["last_price"] * (1 - SPREAD[KIND[sym]])


def gain(sym, pos):
    return value(sym, pos) / pos["cost"] - 1


def equity(state):
    return state["cash"] + sum(value(s, p) for s, p in state["positions"].items())


def heat(q):
    if q["high"] <= q["low"]:
        return None
    return min(1.0, max(0.0, (q["price"] - q["low"]) / (q["high"] - q["low"])))


def buy(state, sym, q, dollars, now, h):
    fill = q["price"] * (1 + SPREAD[KIND[sym]])
    pos = state["positions"].setdefault(
        sym, {"qty": 0.0, "cost": 0.0, "slices": 0, "trimmed": False, "opened": now.isoformat()})
    action = "ADD" if pos["slices"] else "BUY"
    pos["qty"] += dollars / fill
    pos["cost"] += dollars
    pos["slices"] += 1
    pos["last_price"] = q["price"]
    state["cash"] -= dollars
    return trade(now, action, sym, dollars / fill, fill, dollars, None,
                 f"heat {h:.2f}, slice {pos['slices']} of {MAX_SLICES}", q["source"])


def sell(state, sym, q, fraction, now, action):
    pos = state["positions"][sym]
    reason = f"{gain(sym, pos):+.1%} after costs"
    fill = q["price"] * (1 - SPREAD[KIND[sym]])
    qty, cost = pos["qty"] * fraction, pos["cost"] * fraction
    proceeds = qty * fill
    state["cash"] += proceeds
    state["realized"] += proceeds - cost
    if fraction >= 1:
        del state["positions"][sym]
    else:
        pos["qty"] -= qty
        pos["cost"] -= cost
    return trade(now, action, sym, qty, fill, proceeds, proceeds - cost, reason, q["source"])


def trade(now, action, sym, qty, fill, dollars, pnl, reason, source):
    return {"time": now.isoformat(timespec="seconds"), "action": action, "symbol": sym, "qty": qty,
            "fill_price": fill, "dollars": round(dollars, 4),
            "realized_pnl": "" if pnl is None else round(pnl, 4), "reason": reason, "source": source}


def step(state, quotes, now):
    """Apply the rules once. At most one trade per symbol. Changes state, returns the trades."""
    trades = []
    day = now.astimezone(PACIFIC).date().isoformat()
    if state["day"] != day:  # yesterday's last equity is today's baseline
        state.update(day=day, day_start_equity=state["last_equity"], buys_paused=False)

    for sym, pos in state["positions"].items():
        if sym in quotes:
            pos["last_price"] = quotes[sym]["price"]

    for sym in list(state["positions"]):
        if sym not in quotes:
            continue
        pos, g = state["positions"][sym], gain(sym, state["positions"][sym])
        if g <= STOP_LOSS + EPS:
            trades.append(sell(state, sym, quotes[sym], 1, now, "STOP"))
            state["cooldown_until"][sym] = (now + COOLDOWN).isoformat()
        elif g >= TRIM_GAIN - EPS and not pos["trimmed"]:
            trades.append(sell(state, sym, quotes[sym], TRIM_FRACTION, now, "TRIM"))
            pos["trimmed"] = True

    eq = equity(state)
    if state["day_start_equity"] - eq >= DAILY_LOSS_CAP - EPS:
        state["buys_paused"] = True  # stays on until the next Pacific day

    if not state["buys_paused"]:
        done = {t["symbol"] for t in trades}
        hot = sorted(((heat(q) or 0.0, s) for s, q in quotes.items()), reverse=True)
        for h, sym in hot:
            if h <= HEAT_MIN:
                break
            until = state["cooldown_until"].get(sym)
            if sym in done or (until and now < datetime.fromisoformat(until)):
                continue
            pos = state["positions"].get(sym)
            if pos and (pos["slices"] >= MAX_SLICES or gain(sym, pos) <= 0):
                continue
            dollars = SLICE_PCT * eq
            if dollars > state["cash"]:  # full slices only
                break
            trades.append(buy(state, sym, quotes[sym], dollars, now, h))

    state["cooldown_until"] = {s: u for s, u in state["cooldown_until"].items()
                               if datetime.fromisoformat(u) > now}
    state["last_equity"] = equity(state)
    state["last_run"] = now.isoformat()
    return trades


# ---------- files and output ----------

def save_state(path, state):
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def append_csv(path, rows):
    if not rows:
        return
    fresh = not path.exists()
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        if fresh:
            w.writeheader()
        w.writerows(rows)


def read_csv(path):
    if not path.exists():
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def dashboard(folder, state):
    """Everything the dashboard shows. Kept small: hourly history for 30 days, daily before that."""
    runs, trades = read_csv(folder / "runs.csv"), read_csv(folder / "trades.csv")
    eq = equity(state)
    history, cutoff = {}, datetime.fromisoformat(state["last_run"]) - timedelta(days=30)
    watch = {s: {"symbol": s, "kind": k, "heat": None, "time": None} for s, k in KIND.items()}
    for r in runs:
        t = datetime.fromisoformat(r["time"])
        key = r["time"] if t >= cutoff else t.astimezone(PACIFIC).date().isoformat()
        history[key] = {"time": r["time"], "equity": float(r["equity"])}  # a day keeps its last check
        for pair in r["heat"].split():
            sym, h = pair.split("=")
            watch[sym].update(heat=float(h), time=r["time"])
    return {
        "account": {
            "equity": round(eq, 2), "since_start": round(eq - START_CASH, 2),
            "today": round(eq - state["day_start_equity"], 2), "cash": round(state["cash"], 2),
            "realized": round(state["realized"], 2), "open_positions": len(state["positions"]),
            "total_trades": len(trades), "total_checks": len(runs),
            "buys_paused": state["buys_paused"], "last_check": state["last_run"]},
        "positions": [{"symbol": s, "value": round(value(s, p), 2), "cost": round(p["cost"], 2),
                       "gain_pct": round(gain(s, p) * 100, 2), "slices": p["slices"],
                       "trimmed": "yes" if p["trimmed"] else "no", "last_price": p["last_price"]}
                      for s, p in state["positions"].items()],
        "watch": list(watch.values()),
        "history": list(history.values()),
        "trades": [{"n": n, "time": t["time"], "action": t["action"], "symbol": t["symbol"],
                    "dollars": round(float(t["dollars"]), 2), "fill_price": float(t["fill_price"]),
                    "realized_pnl": round(float(t["realized_pnl"]), 2) if t["realized_pnl"] else None,
                    "reason": t["reason"]} for n, t in enumerate(trades, 1)][-200:][::-1],
        "runs": [{"n": n, "time": r["time"], "equity": round(float(r["equity"]), 2), "quotes": int(r["quotes"]),
                  "trades": int(r["trades"]), "errors": r["errors"][:200]}
                 for n, r in enumerate(runs, 1)][-168:][::-1],  # one week
    }


def account_lines(state):
    eq = equity(state)
    lines = [f"Account ${eq:.2f} ({eq - START_CASH:+.2f} since start, "
             f"{eq - state['day_start_equity']:+.2f} today), cash ${state['cash']:.2f}, "
             f"realized {state['realized']:+.2f}"
             + (", BUYS PAUSED for today" if state["buys_paused"] else "")]
    for s, p in state["positions"].items():
        lines.append(f"  {s}: ${value(s, p):.2f}, {gain(s, p):+.1%} after costs, "
                     f"{p['slices']} slice(s){', trimmed' if p['trimmed'] else ''}")
    return lines


def run(folder, now, fetch=get_json, force=False):
    path = folder / "state.json"
    if not path.exists():
        # never silently restart at $100: a missing file may be a storage problem
        return 1, ["PING state.json is missing, so no check was made. Use --init only for a new account."]
    state = json.loads(path.read_text())
    if state["last_run"] and not force and now - datetime.fromisoformat(state["last_run"]) < MIN_RUN_GAP:
        return 0, ["QUIET skipped: the last check was under 10 minutes ago"]

    was_paused = state["buys_paused"]
    quotes, errors = fetch_quotes(now, fetch)
    trades = step(state, quotes, now)
    missing = [s for s in KIND if s not in quotes and (KIND[s] == "crypto" or stocks_open(now))]
    held_blind = [s for s in missing if s in state["positions"]]
    bad = not quotes or bool(held_blind)
    state["failed_runs"] = state["failed_runs"] + 1 if bad else 0

    save_state(path, state)
    append_csv(folder / "trades.csv", trades)
    append_csv(folder / "runs.csv", [{
        "time": now.isoformat(timespec="seconds"), "equity": round(state["last_equity"], 4),
        "cash": round(state["cash"], 4), "positions": len(state["positions"]), "quotes": len(quotes),
        "trades": len(trades), "buys_paused": state["buys_paused"],
        "heat": " ".join(f"{s}={heat(q) or 0:.2f}" for s, q in quotes.items()),
        "errors": " | ".join(errors)}])
    (folder / "dashboard.json").write_text(json.dumps(dashboard(folder, state)))

    news = [f"{t['action']} {t['symbol']} ${t['dollars']:.2f} at {t['fill_price']:.6g} ({t['reason']})"
            + (f", realized {t['realized_pnl']:+.2f}" if t["realized_pnl"] != "" else "") for t in trades]
    if state["buys_paused"] and not was_paused:
        news.append("Daily loss cap hit: new buys are paused until midnight Pacific")
    if state["failed_runs"] == OUTAGE_RUNS:  # once per outage
        news.append(f"Prices unavailable for {OUTAGE_RUNS} checks in a row: {', '.join(held_blind or missing)}")
    head = "PING" if news else "QUIET"
    return (0 if quotes else 1), [f"{head} {len(quotes)} prices, {len(trades)} trades", *news,
                                  *account_lines(state), *(f"  error: {e}" for e in errors)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--force", action="store_true", help="run even if the last check was under 10 minutes ago")
    ap.add_argument("--dir", type=Path, default=Path(__file__).resolve().parent)
    a = ap.parse_args()
    path = a.dir / "state.json"
    if a.init:
        if any((a.dir / f).exists() for f in ("state.json", "trades.csv", "runs.csv")):
            sys.exit("An account or its logs already exist here; move them away first.")
        save_state(path, new_state())
        print("Started a new account with $100.00 of simulated cash")
        return 0
    if a.status:
        print("\n".join(account_lines(json.loads(path.read_text()))))
        return 0
    code, lines = run(a.dir, datetime.now(timezone.utc), force=a.force)
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    sys.exit(main())
