"""Offline tests. Chart: made-up prices from make_demo.py, no market data."""
import contextlib, io, os, sys, tempfile, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import india as I


class T(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.addCleanup(self.t.cleanup)

    def run_(self, *args, now="2026-12-31 10:15"):
        o = io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(o):
            rc = I.main(list(args) + ["--dir", self.t.name, "--now", now, "--offline", os.path.join(HERE, "charts")])
        return rc, o.getvalue()

    def put(self, name, doc):
        I.save(os.path.join(self.t.name, name), doc)

    def order(self, **kw):
        return dict({"symbol": "ABC", "date": "2027-01-04", "entry": 200.0, "stop": 195.0, "target": 210.0,
                     "qty": 10, "max_loss": 52.0, "flat_by": "15:05"}, **kw)

    def chk(self, now="2027-01-04 10:15", log=(), cfg=None, **kw):
        o = self.order(**kw)
        return I.check(o, o["qty"], dict(I.DEFAULTS, **(cfg or {})), list(log), list(log), I.parse_now(now))

    def test_calendar(self):
        d = I.dt.date
        self.assertEqual(I.closed_reason(d(2027, 1, 26)), "Republic Day")
        self.assertEqual(I.closed_reason(d(2027, 1, 2)), "weekend")
        self.assertIsNone(I.closed_reason(d(2027, 1, 4)))
        self.assertEqual(I.next_open(I.parse_now("2027-01-01 16:00")), d(2027, 1, 4))
        self.assertEqual(I.next_open(I.parse_now("2027-01-04 08:00")), d(2027, 1, 4))
        with self.assertRaises(I.Err):
            I.closed_reason(d(2028, 1, 4))

    def test_symbols(self):
        self.assertEqual([I.symbol(x) for x in ("reliance.ns", "M&M", "BAJAJ-AUTO", "360ONE")],
                         ["RELIANCE", "M&M", "BAJAJ-AUTO", "360ONE"])
        for bad in ("TCS.BO", "", "A B", "../X"):
            with self.assertRaises(I.Err):
                I.symbol(bad)

    def test_ticks(self):
        self.assertEqual([str(I.tick(p)) for p in (249.99, 250, 1000, 1000.1, 5000, 5001, 15000, 20001)],
                         ["0.01", "0.05", "0.05", "0.10", "0.10", "0.50", "1.00", "5.00"])
        self.assertEqual(I.to_tick(1230.699951171875), 1230.7)
        self.assertEqual(I.to_tick(499.99, "down"), 499.95)
        self.assertEqual(I.to_tick(1230.7, "down"), 1230.7)

    def test_charges_by_hand(self):
        # brokerage 6, txn .614, sebi .02, gst 1.19412, stt 2.5, stamp .3
        self.assertAlmostEqual(I.charges(10000, 10000), 10.62812, places=5)
        self.assertLess(I.charges(1e6, 1e6), I.charges(1e5, 1e5) * 10)  # brokerage caps at Rs 20

    def test_bars(self):
        res = I.chart("DEMO", "60d", type("A", (), {"offline": os.path.join(HERE, "charts")}))
        done = I.sessions(res, I.parse_now("2027-01-01 18:00"))
        self.assertEqual(len(done), 60)
        self.assertEqual(len(done["2027-01-01"]), 75)
        self.assertNotIn(73, done["2026-12-04"])  # F&O stocks stopped at 15:15 until 2026-12-07
        part = I.sessions(res, I.parse_now("2026-12-31 10:12"))["2026-12-31"]
        self.assertEqual(max(part), 10)  # 10:05 bar is done at 10:10, the 10:10 bar is still forming
        self.assertNotIn("2027-01-01", I.sessions(res, I.parse_now("2026-12-31 10:12")))

    def test_orb_needs_a_close(self):
        b = lambda h, l, c: {"o": c, "h": h, "l": l, "c": c, "v": 1}
        D = {0: b(101, 99, 100), 1: b(102, 99, 101), 2: b(101, 98, 100), 3: b(105, 100, 102), 4: b(104, 101, 103)}
        self.assertEqual(I.orb_trigger(D), (102, 98, 4))  # bar 3 only poked above
        del D[1]
        self.assertIsNone(I.orb_trigger(D))

    def test_limits(self):
        self.assertEqual(self.chk(), [])
        cases = [({"qty": 24}, "budget"), ({"stop": 140.0, "target": 400.0}, "could lose"), ({"target": 203.0}, "reward"),
                 ({"date": "2027-01-01"}, "plan is from"), ({"qty": 0}, "whole shares"), ({"stop": 201.0}, "below the entry")]
        for kw, word in cases:
            self.assertTrue(any(word in x for x in self.chk(**kw)), (kw, self.chk(**kw)))
        for now, word in (("2027-01-04 09:20", "window"), ("2027-01-04 14:31", "window"), ("2027-01-26 10:15", "Republic"),
                          ("2027-01-04 16:00", "closed")):
            self.assertTrue(any(word in x for x in self.chk(now=now)), now)
        prev = {"date": "2027-01-04", "side": "buy", "symbol": "XYZ", "qty": 10, "price": 300.0, "max_loss": 430}
        got = " ".join(self.chk(log=[prev]))
        for word in ("today's buying", "possible loss", "already today"):
            self.assertIn(word, got)
        self.assertTrue(any("blocked list" in x for x in self.chk(cfg={"blocked": ["abc"]})))

    def test_loss_limit_includes_charges(self):
        # 46 x 10 = 460 at the stop exactly, but charges push it over
        self.assertTrue(any("could lose" in x for x in self.chk(qty=46, entry=100.0, stop=90.0, target=130.0)))

    def test_whole_flow(self):
        D = I.sessions(I.chart("DEMO", "60d", type("A", (), {"offline": os.path.join(HERE, "charts")})),
                       I.parse_now("2027-01-01 18:00"))
        day = next(d for d in sorted(D, reverse=True) if I.orb_trigger(D[d])[2] is not None
                   and 3 <= I.orb_trigger(D[d])[2] < 50)
        self.assertEqual(day[:4], "2026" if day < "2027" else "2027")
        I.HOLIDAYS.setdefault(2026, {})
        self.addCleanup(I.HOLIDAYS.pop, 2026, None)
        hi, lo, k = I.orb_trigger(D[day])
        now = day + " " + I.clock(I.bar_end(k))
        rc, out = self.run_("entry", "DEMO", now=now)
        self.assertEqual(rc, 0, out)
        before = day + " " + I.clock(I.bar_end(k) - 1)
        if k > 3:
            self.assertEqual(self.run_("entry", "DEMO", now=before)[0], 1)
            self.assertEqual(self.run_("entry", "DEMO", now=now)[0], 0)
        rc, out = self.run_("plan", now=now)
        self.assertEqual(rc, 0, out)
        p = I.load(os.path.join(self.t.name, "plan.json"))
        self.assertLess(p["stop"], p["entry"])
        a, b = self.run_("replay", "--replays", "500", now=now), self.run_("replay", "--replays", "500", now=now)
        self.assertEqual(a[0], 0, a[1])
        self.assertEqual(a, b)
        rc, out = self.run_("size", now=now)
        self.assertEqual(rc, 0, out)
        o = I.load(os.path.join(self.t.name, "order.json"))
        self.assertLessEqual(o["qty"] * o["entry"], 4600)
        self.assertLessEqual(o["max_loss"], 460)
        rc, out = self.run_("ticket", now=now)
        self.assertEqual(rc, 0, out)
        self.assertIn("PASS", out)
        q = str(o["qty"])
        self.assertEqual(self.run_("log", "buy", "DEMO", "--qty", q, "--price", str(o["entry"]), now=now)[0], 0)
        self.assertEqual(self.run_("ticket", now=now)[0], 1)  # second trade the same day
        rc, out = self.run_("watch", now=day + " 15:06")
        self.assertEqual(rc, 0)
        self.assertIn("Close DEMO now", out)
        self.assertEqual(self.run_("log", "sell", "DEMO", "--qty", "99", "--price", "1300", now=now)[0], 2)
        self.assertEqual(self.run_("log", "sell", "DEMO", "--qty", q, "--price", "1300", now=now)[0], 0)
        self.assertEqual(self.run_("watch", now=now)[0], 1)

    # ---- the gate

    def bars(self, *rows):
        return {i: dict(zip("ohlc", r), v=1) for i, r in enumerate(rows)}

    def test_outcome(self):
        flat = (100, 101, 99, 100)
        D = self.bars(flat, flat, (100, 111, 94, 105), flat, flat)
        self.assertEqual(I.outcome(D, 0, 95, 110, 4), ("stop", 95))  # both touched: the stop
        D[2] = dict(o=90, h=92, l=89, c=91, v=1)
        self.assertEqual(I.outcome(D, 0, 95, 110, 4), ("stop", 90))  # gap: fills at the open
        D[2] = dict(o=100, h=111, l=99, c=110, v=1)
        self.assertEqual(I.outcome(D, 0, 95, 110, 4), ("target", 110))
        self.assertEqual(I.outcome(D, 2, 95, 110, 4, first_partial=True), ("open", 100))  # may predate the fill
        self.assertIsNone(I.outcome({0: D[0]}, 0, 95, 110, 40))

    def test_t_cutoffs(self):  # textbook values
        for alpha, df, want in ((.025, 19, 2.093), (.025, 29, 2.045), (.025, 99, 1.984), (.0125, 29, 2.364), (.05, 29, 1.699)):
            self.assertAlmostEqual(I.t_crit(alpha, df), want, delta=0.01)

    def trades(self, rs_, method="m"):
        return [{"side": "buy", "symbol": "ABC", "date": "d%d" % i, "counts": True, "method": method, "graded": {"res": "x", "r": r}}
                for i, r in enumerate(rs_)]

    def test_gate_rules(self):
        good, flat = [1.9, -1.1, 1.9] * 10, [1.05, -1.1] * 15
        st = lambda log, m="m": I.gate_status(log, m)[m]["ok"]
        self.assertFalse(st([]))
        self.assertFalse(st(self.trades(good[:29])))
        self.assertTrue(st(self.trades(good)))
        self.assertFalse(st(self.trades(flat)))
        self.assertFalse(st(self.trades(flat + good[:12])))           # 42 trades: no peeking between checks
        self.assertFalse(st(self.trades(good + [-1.0] * 25)))         # locks again
        self.assertFalse(st(self.trades(good), "another method"))     # proof does not carry over
        pending = self.trades(good) + [{"side": "buy", "symbol": "X", "date": "z", "counts": True, "method": "m"}]
        self.assertFalse(st(pending))                                 # no hiding an ungraded trade
        edge = [1.9, -1.1, 1.9, -1.1, 1.9, .3] * 5
        one, many = self.trades(edge), self.trades(edge)
        for i in range(40):
            many += self.trades([-1.0], "try%d" % i)
        self.assertTrue(st(one))
        self.assertFalse(st(many))                                    # many methods tried: a higher bar

    def test_methods(self):
        m = I.method_of
        self.assertEqual(m("or-mid", "2R", "orb"), m("or-mid", "2.0r", "orb"))
        self.assertEqual(m("price:10", "price:20", "orb"), m("price:11", "price:25", "orb"))
        self.assertNotEqual(m("or-mid", "1R", "orb"), m("or-mid", "2R", "orb"))

    def real(self):
        I.ALLOW_PINNED = True
        self.addCleanup(setattr, I, "ALLOW_PINNED", False)

    def paper_buy(self, now="2027-01-01 09:55", price="1229.70"):
        self.assertEqual(self.run_("entry", "DEMO", now="2027-01-01 09:55")[0], 0)
        self.assertEqual(self.run_("plan", now="2027-01-01 09:55")[0], 0)
        self.assertEqual(self.run_("size", now="2027-01-01 09:55")[0], 0)
        rc, out = self.run_("log", "buy", "DEMO", "--qty", "3", "--price", price, now=now)
        self.assertEqual(rc, 0, out)
        return out

    def log_(self):
        return I.load(os.path.join(self.t.name, "log.json"))

    def test_grade_real_day(self):
        self.real()
        self.paper_buy()
        hits = [{"symbol": "DEMO", "price": 1229.7, "time": "09:55", "or_high": 1226.0, "or_low": 1220.2, "last": 1}]
        a = type("A", (), {"dir": self.t.name})
        I.record_signals(a, hits, I.parse_now("2027-01-01 10:15"))
        I.record_signals(a, [dict(hits[0], price=1.0)], I.parse_now("2027-01-01 11:00"))
        self.assertEqual(self.run_("grade", now="2027-01-01 15:40")[0], 1)  # not over yet
        rc, out = self.run_("grade", now="2027-01-01 18:00")
        self.assertEqual(rc, 0, out)
        buy, sell = self.log_()
        # worked out separately from the bars
        D = I.sessions(I.chart("DEMO", "60d", type("A", (), {"offline": os.path.join(HERE, "charts")})),
                       I.parse_now("2027-01-01 18:00"))["2027-01-01"]
        first = next((("stop" if D[k]["l"] <= 1223.1 else "target") for k in range(8, 70)
                      if D[k]["l"] <= 1223.1 or D[k]["h"] >= 1242.9), "open")
        self.assertEqual(buy["graded"]["res"], first)
        self.assertEqual((sell["side"], sell["qty"], sell["auto"]), ("sell", 3, True))
        s = I.load(os.path.join(self.t.name, "signals.json"))["2027-01-01"]["DEMO"]
        self.assertEqual(s["price"], 1229.7)  # the first sighting stays
        self.assertEqual(s["graded"]["res"], first)
        self.assertEqual(self.run_("grade", now="2027-01-01 18:01")[0], 1)  # graded once only
        rc, out = self.run_("gate", now="2027-01-01 18:01")
        self.assertIn("LOCKED", out)
        self.assertIn("1 of 30", out)

    def test_cheating_does_not_count(self):
        self.real()
        self.paper_buy(price="1240")  # never traded there
        self.run_("grade", now="2027-01-01 18:00")
        self.assertEqual(self.log_()[0]["graded"]["res"], "not counted")

    def test_hindsight_does_not_count(self):
        self.real()
        self.assertIn("not count", self.paper_buy(now="2027-01-01 18:00"))

    def test_pinned_clock_does_not_count(self):
        self.assertIn("not count", self.paper_buy())

    def test_sell_price_typed_in_is_ignored(self):
        self.real()
        self.paper_buy()
        self.run_("log", "sell", "DEMO", "--qty", "3", "--price", "1500", now="2027-01-01 11:00")
        self.run_("grade", now="2027-01-01 18:00")
        log = self.log_()
        self.assertEqual(len(log), 2)  # already closed: no second sell
        self.assertLess(log[0]["graded"]["r"], 2)

    def test_real_money_is_locked(self):
        self.paper_buy()
        os.remove(os.path.join(self.t.name, "log.json"))
        now = "2027-01-01 09:55"
        self.assertEqual(self.run_("ticket", now=now)[0], 0)
        self.put("config.json", {"paper": False})
        rc, out = self.run_("ticket", now=now)
        self.assertEqual(rc, 1)
        self.assertIn("LOCKED", out)
        self.put("log.json", [dict(x, date="2026-12-01", qty=0, price=1, max_loss=0)
                              for x in self.trades([1.9, -1.1, 1.9] * 10, "orb, stop or-mid, target 2R")])
        rc, out = self.run_("ticket", now=now)
        self.assertEqual(rc, 0, out)
        self.assertIn("REAL MONEY", out)
        self.put("config.json", {"paper": "no"})
        self.assertEqual(self.run_("ticket", now=now)[0], 2)

    def test_random_pick_comparison(self):
        sig = {"d%02d" % i: {"A": {"graded": {"r": 2.0}}, "B": {"graded": {"r": -1.0}}} for i in range(25)}
        pick = lambda s: [{"side": "buy", "date": d, "symbol": s, "counts": True} for d in sig]
        e = I.evidence(sig, pick("A"))
        self.assertAlmostEqual(e["all"], 0.5)
        self.assertAlmostEqual(e["random"], 0.5)
        self.assertGreater(e["beats"], 0.99)
        self.assertLess(I.evidence(sig, pick("B"))["beats"], 0.01)

    def test_after_hours(self):
        for now in ("2027-01-01 15:31", "2027-01-01 09:20", "2027-01-02 10:15"):
            self.assertEqual(self.run_("entry", "DEMO", now=now)[0], 2, now)
        rc, out = self.run_("entry", "DEMO", now="2027-01-01 14:45")
        self.assertEqual(rc, 1, out)

    def test_refusals(self):
        self.assertEqual(self.run_("size")[0], 2)
        self.assertEqual(self.run_("ticket")[0], 2)
        n = "2027-01-04 10:15"
        for stop in ("price:300", "price:299.90", "or-mid", "junk"):
            self.assertEqual(self.run_("plan", "--symbol", "ABC", "--entry", "300", "--stop", stop, now=n)[0], 2, stop)
        self.assertEqual(self.run_("plan", "--symbol", "MRF", "--entry", "130000", "--stop", "pct:1", now=n)[0], 0)
        rc, out = self.run_("size", now=n)
        self.assertEqual(rc, 2)
        self.assertIn("one share costs", out)
        self.put("config.json", {"max_los_per_trade": 5})
        self.assertEqual(self.run_("size", now=n)[0], 2)  # a typo must not silently fall back


if __name__ == "__main__":
    unittest.main()
