import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bot

T0 = datetime(2026, 12, 28, 18, 0, tzinfo=timezone.utc)  # Monday 10:00 Pacific


def q(price, heat=0.9):
    """A quote at the given price whose position in its range is `heat`."""
    return {"price": price, "low": price - heat, "high": price + 1 - heat, "source": "test"}


def held(sym="BTC", price=100.0):
    s = bot.new_state()
    bot.step(s, {sym: q(price)}, T0)
    return s


def price_for(sym, state, target):
    """Market price that puts the position at `target` gain after costs."""
    p = state["positions"][sym]
    return p["cost"] * (1 + target) / p["qty"] / (1 - bot.SPREAD[bot.KIND[sym]])


def later(h=1):
    return T0 + timedelta(hours=h)


class Rules(unittest.TestCase):
    def test_entry_needs_heat_above_080(self):
        s = bot.new_state()
        flat = {"price": 80, "low": 0.0001, "high": 100.0, "source": "t"}
        self.assertEqual(bot.step(s, {"BTC": flat}, T0), [])
        t = bot.step(s, {"BTC": q(100, 0.81)}, later())
        self.assertEqual([(x["action"], x["dollars"]) for x in t], [("BUY", 15.0)])

    def test_spread_both_sides(self):
        for sym, spread in (("BTC", 0.0075), ("NVDA", 0.0005)):
            s = held(sym)
            self.assertAlmostEqual(s["positions"][sym]["qty"], 15 / (100 * (1 + spread)))
            self.assertAlmostEqual(bot.equity(s), 85 + 15 * (1 - spread) / (1 + spread))

    def test_add_only_in_profit_max_three(self):
        s = held()
        self.assertEqual(bot.step(s, {"BTC": q(101)}, later(1)), [])  # up 1% but down after costs
        p = price_for("BTC", s, 0.01)
        self.assertEqual(bot.step(s, {"BTC": q(p)}, later(2))[0]["action"], "ADD")
        s["positions"]["BTC"]["trimmed"] = True
        bot.step(s, {"BTC": q(p * 1.05)}, later(3))
        self.assertEqual(s["positions"]["BTC"]["slices"], 3)
        self.assertEqual(bot.step(s, {"BTC": q(p * 1.2)}, later(4)), [])

    def test_no_add_when_cold(self):
        s = held()
        self.assertEqual(bot.step(s, {"BTC": q(price_for("BTC", s, 0.01), 0.5)}, later()), [])

    def test_trim_once_keeps_80_percent(self):
        s = held()
        qty = s["positions"]["BTC"]["qty"]
        self.assertEqual(bot.step(s, {"BTC": q(price_for("BTC", s, 0.029), 0.5)}, later(1)), [])
        t = bot.step(s, {"BTC": q(price_for("BTC", s, 0.03), 0.5)}, later(2))
        self.assertEqual(t[0]["action"], "TRIM")
        self.assertAlmostEqual(s["positions"]["BTC"]["qty"], qty * 0.8)
        self.assertAlmostEqual(t[0]["realized_pnl"], 0.09)
        self.assertEqual(bot.step(s, {"BTC": q(price_for("BTC", s, 0.10), 0.5)}, later(3)), [])

    def test_stop_and_cooldown(self):
        s = held()
        self.assertEqual(bot.step(s, {"BTC": q(price_for("BTC", s, -0.079))}, later(1)), [])
        p = price_for("BTC", s, -0.08)
        t = bot.step(s, {"BTC": q(p)}, later(2))
        self.assertEqual([x["action"] for x in t], ["STOP"])
        self.assertAlmostEqual(s["cash"], 100 - 1.2)
        self.assertEqual(bot.step(s, {"BTC": q(p)}, later(2) + timedelta(minutes=29)), [])
        self.assertEqual(bot.step(s, {"BTC": q(p)}, later(2) + timedelta(minutes=30))[0]["action"], "BUY")

    def test_daily_cap_pauses_until_next_pacific_day(self):
        s = bot.new_state()
        s["last_equity"] = 120.0  # so today opens $20 above the current $100
        self.assertEqual(bot.step(s, {"BTC": q(100)}, T0), [])
        self.assertTrue(s["buys_paused"])
        self.assertEqual(bot.step(s, {"BTC": q(100)}, later(13)), [])  # 23:00 Pacific
        self.assertEqual(len(bot.step(s, {"BTC": q(100)}, later(14))), 1)  # midnight

    def test_stops_still_work_while_paused(self):
        s = held()
        s["buys_paused"] = True
        self.assertEqual(bot.step(s, {"BTC": q(50)}, later())[0]["action"], "STOP")

    def test_cash_never_negative_hottest_first(self):
        s = bot.new_state()
        quotes = {sym: q(100, 0.81 + i / 100) for i, sym in enumerate(bot.KRAKEN)}
        t = bot.step(s, quotes, T0)
        self.assertEqual([x["symbol"] for x in t], list(bot.KRAKEN)[:-7:-1])
        self.assertAlmostEqual(s["cash"], 10)

    def test_no_quote_no_action(self):
        s = held()
        self.assertEqual(bot.step(s, {}, later()), [])
        self.assertIn("BTC", s["positions"])


class Feeds(unittest.TestCase):
    def fetch(self, down=(), age=60, now=T0):
        def f(url):
            if any(d in url for d in down):
                raise OSError("down")
            if "kraken" in url:
                return {"error": [], "result": {k[-1]: {"c": ["9.5", "1"], "l": ["1", "5"], "h": ["99", "10"]}
                                                for k in bot.KRAKEN.values()}}
            if "coinbase" in url:
                return {"last": "9", "low": "5", "high": "10"}
            when = now - timedelta(seconds=age)
            if "yahoo" in url:
                return {"chart": {"result": [{"meta": {
                    "regularMarketTime": int(when.timestamp()), "regularMarketPrice": 9.5,
                    "regularMarketDayLow": 5, "regularMarketDayHigh": 10}}]}}
            return {"FormattedQuoteResult": {"FormattedQuote": [{
                "last": "1,009.00", "low": "1,000.00", "high": "1,010.00",
                "last_time": when.strftime("%Y-%m-%dT%H:%M:%S.000+0000")}]}}
        return f

    def sources(self, *a, now=T0, **k):
        quotes, _ = bot.fetch_quotes(now, self.fetch(*a, now=now, **k))
        return {v["source"] for v in quotes.values()}, len(quotes)

    def test_primary_and_24h_fields(self):
        self.assertEqual(self.sources(), ({"kraken", "yahoo"}, 20))
        quotes, _ = bot.fetch_quotes(T0, self.fetch())
        self.assertAlmostEqual(bot.heat(quotes["BTC"]), 0.9)

    def test_backups(self):
        self.assertEqual(self.sources(down=("kraken", "yahoo")), ({"coinbase", "cnbc"}, 20))

    def test_stock_hours_and_holidays(self):
        for now, n in ((datetime(2026, 12, 28, 14, 29, tzinfo=timezone.utc), 10),
                       (datetime(2026, 12, 28, 14, 30, tzinfo=timezone.utc), 20),
                       (datetime(2026, 12, 28, 20, 59, tzinfo=timezone.utc), 20),
                       (datetime(2026, 12, 28, 21, 0, tzinfo=timezone.utc), 10),
                       (datetime(2026, 12, 27, 18, 0, tzinfo=timezone.utc), 10)):
            self.assertEqual(self.sources(now=now)[1], n, now)
        self.assertEqual(self.sources(age=86400)[1], 10)  # stale quote, as on a holiday

    def test_runs_are_logged_and_guarded(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            self.assertEqual(bot.run(d, T0, self.fetch())[0], 1)  # no account: refuse
            bot.save_state(d / "state.json", bot.new_state())
            _, out = bot.run(d, T0, self.fetch())
            self.assertTrue(out[0].startswith("PING"))
            self.assertIn("skipped", bot.run(d, T0 + timedelta(minutes=5), self.fetch())[1][0])
            heads = [bot.run(d, later(h), self.fetch(down=("http",)))[1][0][:5] for h in (1, 2, 3, 4)]
            self.assertEqual(heads, ["QUIET", "QUIET", "PING ", "QUIET"])
            self.assertEqual(len((d / "runs.csv").read_text().splitlines()), 6)
            self.assertEqual(len((d / "trades.csv").read_text().splitlines()), 7)
            self.assertEqual(json.loads((d / "state.json").read_text())["failed_runs"], 4)
            dash = json.loads((d / "dashboard.json").read_text())
            self.assertEqual((len(dash["runs"]), len(dash["trades"]), len(dash["history"])), (5, 6, 5))
            self.assertEqual(dash["account"]["equity"], round(dash["history"][-1]["equity"], 2))
            self.assertEqual(sum(w["heat"] is not None for w in dash["watch"]), 20)

    def test_dashboard_stays_small_after_years(self):
        with tempfile.TemporaryDirectory() as d:
            d, s = Path(d), held()
            s["last_run"] = (T0 + timedelta(hours=26280)).isoformat()
            bot.append_csv(d / "runs.csv", [{
                "time": (T0 + timedelta(hours=h)).isoformat(), "equity": 100, "cash": 100, "positions": 0,
                "quotes": 20, "trades": 0, "buys_paused": False,
                "heat": " ".join(f"{x}=0.50" for x in bot.KIND), "errors": "e" * 200} for h in range(26281)])
            self.assertLess(len(json.dumps(bot.dashboard(d, s))), 250_000)


if __name__ == "__main__":
    unittest.main()
