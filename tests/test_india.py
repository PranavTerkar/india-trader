"""Offline tests. Chart: made-up prices from make_demo.py, no market data."""
import contextlib, io, os, random, sys, tempfile, unittest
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

    # ---- the backtest

    def days(self, *paths):
        """Packed days from lists of (high, low, close) after a 98-102 opening range (midpoint 100)."""
        out = {}
        for i, path in enumerate(paths):
            rows = [(100, 102, 98, 100)] * 3 + [(c, h, l, c) for h, l, c in path]
            rows += [(path[-1][2],) * 4] * (75 - len(rows))
            out["2026-12-%02d" % (i + 1)] = I.pack(self.bars(*rows))
        return out

    def test_pack(self):
        D = self.bars((1, 2, 0.5, 1.5), (3, 4, 2, 3.5))
        D[70] = D.pop(1)
        self.assertEqual(I.unpack(I.pack(D)), D)

    def test_backtest_by_hand(self):
        c = dict(I.DEFAULTS, slippage_pct=0)
        up, down = (103, 101, 103), (103, 100.5, 103)          # breaks out at 103: stop 100, target 109
        bars = {"WIN": self.days([up, (110, 103, 109.5)]), "LOSE": self.days([down, (103, 99, 100.5)]),
                "FLAT": self.days([(101, 99, 100)])}
        tardy = {"TARDY": self.days([(101, 99, 100)] * 62 + [up])}
        self.assertEqual(I.backtest(tardy, c, 4600)[0], [])    # broke out after 14:30
        rows, no_plan, missing = I.backtest(bars, c, 4600)
        got = {x["symbol"]: x for x in rows}
        self.assertEqual(set(got), {"WIN", "LOSE"})            # FLAT never broke out
        self.assertEqual((got["WIN"]["res"], got["LOSE"]["res"]), ("target", "stop"))
        self.assertAlmostEqual(got["WIN"]["gross"], 2)
        self.assertAlmostEqual(got["LOSE"]["gross"], -1)
        q = 4600 // 103
        self.assertAlmostEqual(got["WIN"]["rupees"], q * 6 - I.charges(q * 103, q * 109))
        self.assertAlmostEqual(got["LOSE"]["rupees"], -q * 3 - I.charges(q * 103, q * 100))
        self.assertNotIn("late", got["WIN"])                   # over within five minutes: no late trade
        self.assertLess(got["WIN"]["control"], 0)              # a flat stock loses only the charges
        self.assertGreater(got["WIN"]["control"], -0.1)
        self.assertEqual(I.backtest(bars, c, 102)[0], [])      # over the price cap

    def test_backtest_matches_grading(self):
        res = I.chart("DEMO", "60d", type("A", (), {"offline": os.path.join(HERE, "charts")}))
        D = I.sessions(res, I.parse_now("2027-01-01 18:00"))
        rows, _, _ = I.backtest({"DEMO": {d: I.pack(x) for d, x in D.items()}}, I.DEFAULTS, 4600)
        self.assertGreater(len(rows), 20)
        for x in rows:
            hi, lo, k = I.orb_trigger(D[x["date"]])
            s = {"price": D[x["date"]][k]["c"], "time": x["time"], "or_high": hi, "or_low": lo}
            self.assertEqual(I.grade_signal(s, D[x["date"]], I.DEFAULTS), {"res": x["res"], "r": x["r"]})

    def test_backtest_cannot_see_ahead(self):
        """Changing prices after the signal must not change which signals exist, or when."""
        D = I.sessions(I.chart("DEMO", "60d", type("A", (), {"offline": os.path.join(HERE, "charts")})),
                       I.parse_now("2027-01-01 18:00"))
        key = lambda B: [(x["date"], x["time"], x["risk_pct"]) for x in I.backtest({"X": B}, I.DEFAULTS, 4600)[0]]
        same, bent = {d: I.pack(x) for d, x in D.items()}, {}
        for d, x in D.items():
            t = I.orb_trigger(x)
            k = t[2] if t and t[2] is not None else 99
            bent[d] = I.pack({i: (b if i <= k else {y: z * 1.05 for y, z in b.items()}) for i, b in x.items()})
        self.assertEqual(key(same), key(bent))

    def test_backtest_command(self):
        self.real()
        rc, out = self.run_("backtest", "--symbols", "DEMO", now="2027-01-01 12:00")
        self.assertEqual(rc, 0, out)
        self.assertIn("to 2026-12-31", out)                    # today is unfinished, so it is left out
        self.assertIn("VERDICT", out)
        self.assertEqual(out, self.run_("backtest", "--symbols", "DEMO", now="2027-01-01 12:00")[1])
        self.assertFalse(os.path.exists(os.path.join(self.t.name, "signals.json")))
        self.assertIn("LOCKED", self.run_("gate")[1])

    # ---- the study

    def made_up(self, seed, edge_old=0.0, edge_new=0.0):
        """60 days x 120 trades losing 0.2R on average; heavy volume gets an edge."""
        rng, rows = random.Random(seed), []
        for d in range(60):
            for _ in range(120):
                f = {n: rng.random() for n in I.FEATURES}
                r = rng.gauss(-0.2, 1.2) + (f["volume"] > 2 / 3) * (edge_old if d < 40 else edge_new)
                rows.append({"date": "d%02d" % d, "r": r, "f": f})
        return rows

    def test_study_finds_a_real_edge(self):
        z = I.study(self.made_up(1, 0.8, 0.8))
        self.assertIn(("volume", 2), z["found"][0]["group"])
        self.assertTrue(z["passed"])
        self.assertIn("PROMISING", I.study_text(z))

    def test_study_rejects_an_edge_that_vanished(self):
        z = I.study(self.made_up(1, 0.8, 0.0))
        self.assertGreater(z["found"][0]["r"], 0)
        self.assertFalse(z["passed"])

    def test_study_rejects_luck(self):
        self.assertEqual(sum(I.study(self.made_up(s))["passed"] for s in range(2, 8)), 0)

    def test_study_search_never_sees_the_newest_days(self):
        pick = lambda z: (z["cuts"], z["found"])
        self.assertEqual(pick(I.study(self.made_up(3, 0.5, 0))), pick(I.study(self.made_up(3, 0.5, 9))))

    def test_features_cannot_see_ahead(self):
        D = I.sessions(I.chart("DEMO", "60d", type("A", (), {"offline": os.path.join(HERE, "charts")})),
                       I.parse_now("2027-01-01 18:00"))
        d, k = "2027-01-01", 7
        daily = [(e, x[max(x)]["c"]) for e, x in sorted(D.items())]
        row = lambda: [{"symbol": "S0", "date": d, "time": I.clock(I.bar_end(k)), "risk_pct": 1}]
        bars = {"S%d" % i: {e: I.pack(x) for e, x in D.items()} for i in range(50)}
        a = I.add_features(row(), bars, {"S0": daily})[0]["f"]
        self.assertEqual(set(a), set(I.FEATURES))
        D[d] = {i: (b if i <= k else {y: z * 2 for y, z in b.items()}) for i, b in D[d].items()}
        bars = {"S%d" % i: {e: I.pack(x) for e, x in D.items()} for i in range(50)}
        self.assertEqual(a, I.add_features(row(), bars, {"S0": daily[:-1] + [(d, 9e9)]})[0]["f"])
        self.assertAlmostEqual(a["gap"], 100 * (D[d][0]["o"] / daily[-2][1] - 1))

    def test_study_runs_once_per_fresh_days(self):
        self.put("study.json", {"last": "2026-12-20", "passed": False, "text": "SAVED", "detail": {}})
        rc, out = self.run_("study", "--symbols", "DEMO", now="2027-01-01 18:00")
        self.assertEqual(rc, 1)
        self.assertIn("SAVED", out)

    # ---- the daily setups over years

    def walk(self, seed, n=400, start="2020-01-01"):
        rng, c, out = random.Random(seed), 100.0, []
        d = I.dt.date.fromisoformat(start)
        while len(out) < n:
            if d.weekday() < 5:
                o = c * (1 + rng.gauss(0, 0.004))
                c = o * (1 + rng.gauss(0, 0.02))
                out.append((d.isoformat(), o, max(o, c) * 1.005, min(o, c) * 0.995, c, 10 ** 7))
            d += I.dt.timedelta(days=1)
        return out

    def test_delivery_charges_by_hand(self):
        # levies .634 x 1.18 = .74812, tax 20, stamp 1.5, selling fee 15.34
        self.assertAlmostEqual(I.delivery_charges(10000, 10000), 37.58812, places=5)

    def test_setups_by_day_matches_the_live_scan(self):
        seen = set()
        for seed in range(6):
            c = [x[4] for x in self.walk(seed)]
            got = I.setups_by_day(c)
            self.assertEqual(got[:29], [None] * 29)
            for i in range(29, len(c)):
                self.assertEqual(got[i], I.find_setups(c[:i + 1])[0], (seed, i))
                seen.update(got[i])
        self.assertEqual(seen, set(I.SETUPS))

    def test_swing_exits(self):
        flat = ("d", 100, 101, 99, 100, 1)
        ex = lambda *x: I.swing_exits(list(x) + [flat] * 20, 0, 95, 110)
        self.assertEqual(ex(flat), [("time", 100)] * 3)
        self.assertEqual(ex(flat, ("d", 90, 92, 89, 91, 1)), [("stop", 90)] * 3)       # overnight gap: worse than the stop
        self.assertEqual(ex(flat, ("d", 100, 112, 94, 105, 1)), [("stop", 95)] * 3)    # both touched: the stop
        self.assertEqual(ex(flat, ("d", 115, 116, 112, 113, 1)), [("target", 110)] * 3)
        locked = ("d", 90, 90, 90, 90, 1)
        self.assertEqual(ex(flat, locked, ("d", 85, 88, 84, 86, 1))[0], ("stop", 85))  # cannot sell while locked
        self.assertEqual(ex(*[flat] * 7, ("d", 100, 111, 99, 110, 1)), [("time", 100)] + [("target", 110)] * 2)

    def test_swing_buys_at_the_next_open(self):
        rows = self.walk(3)
        base, trades, _ = I.swing_stock((rows, I.DEFAULTS))
        tags, dates = I.setups_by_day([x[4] for x in rows]), [x[0] for x in rows]
        self.assertGreater(len(trades), 20)
        for d, got, _ in trades:
            self.assertEqual(got, tags[dates.index(d) - 1])
        self.assertLessEqual(max(base), dates[-20])
        # prices after the exit window cannot change a result
        bent = rows[:200] + [(x[0],) + tuple(y * 1.1 for y in x[1:5]) + (x[5],) for x in rows[200:]]
        early = lambda r: [x for x in I.swing_stock((r, I.DEFAULTS))[1] if x[0] < dates[180]]
        self.assertEqual(early(rows), early(bent))

    def test_swing_drops_demergers(self):
        rows = self.walk(4)
        cut = rows[:200] + [(x[0],) + tuple(y * 0.4 for y in x[1:5]) + (x[5] * 3,) for x in rows[200:]]
        base, _, dropped = I.swing_stock((cut, I.DEFAULTS))
        self.assertGreater(dropped, 20)
        self.assertNotIn(rows[200][0], base)
        self.assertNotIn(rows[185][0], base)

    def years(self, seed, drift=0.0, old=0.0, new=0.0):
        """Ten years: all stocks drift, and breakouts add an edge in the old and new years."""
        rng, base, trades, d = random.Random(seed), {}, [], I.dt.date(2017, 1, 2)
        while d < I.dt.date(2027, 1, 1):
            s = d.isoformat()
            base[s] = [500] + [drift] * 3
            for setup in I.SETUPS:
                e = drift + (old if s < "2024" else new) * (setup == "breakout_20d")
                trades.append((s, [setup], [(rng.gauss(e, 5), 0, "time")] * 3))
            d += I.dt.timedelta(days=2)
        return I.swing_judge(base, trades)

    def test_swing_verdicts(self):
        z = self.years(1, 0, 1.5, 1.5)
        self.assertEqual(z["found"][0]["setup"], "breakout_20d")
        self.assertTrue(z["passed"])
        self.assertFalse(self.years(1, 0, 1.5, 0)["passed"])             # the edge vanished
        z = self.years(1, 2.0)                                           # everything rose: not an edge
        self.assertGreater(z["final"]["net_range"][0], 0)
        self.assertFalse(z["passed"])
        self.assertEqual(sum(self.years(s)["passed"] for s in range(2, 12)), 0)
        self.assertIn("VERDICT", I.swing_text(z, I.DEFAULTS, 1, 0))

    def test_swing_runs_once(self):
        self.put("swing.json", {"passed": False, "text": "SAVED"})
        rc, out = self.run_("swing")
        self.assertEqual(rc, 1)
        self.assertIn("SAVED", out)

    # ---- the forward tracker

    def track_days(self, rows, cuts, start):
        """Run the tracker as if on each of several days, seeing only the prices up to then."""
        doc = {"start": start, "last": "", "signals": {}, "average": {}}
        for n in cuts:
            latest = rows[n - 1][0]
            I.track_merge(doc, [I.track_stock(("S", rows[:n], I.DEFAULTS, start, latest))], latest)
        return doc

    def falling(self):
        """Calm for 60 days, then ten straight falls: oversold, and then a flat spell."""
        rows = self.walk(5, 120)
        out, c = [], 100.0
        for i, x in enumerate(rows):
            o = c
            c = c * (0.97 if 60 <= i < 70 else 1.001 if i % 2 else 0.999)
            out.append((x[0], o, max(o, c) * 1.004, min(o, c) * 0.996, c, 10 ** 7))
        return out

    def test_track_daily_and_weekly_runs_agree(self):
        rows = self.falling()
        start = rows[61][0]
        daily, weekly = self.track_days(rows, range(63, 121), start), self.track_days(rows, [66, 90, 120], start)
        self.assertEqual(daily["signals"], weekly["signals"])
        self.assertEqual(daily["average"], weekly["average"])
        got = [s for s in daily["signals"].values() if s["state"] == "graded"]
        self.assertGreater(len(got), 5)
        self.assertTrue(all(s["entry"] > start for s in got))           # nothing from before it began
        want = {d: round(r[1][0], 3) for d, tags, r in I.swing_stock((rows, I.DEFAULTS))[1] if "oversold" in tags}
        both = [s for s in got if s["entry"] in want]                   # swing needs 20 later days, this needs 10
        self.assertGreater(len(both), 3)
        for s in both:
            self.assertEqual(s["net"], want[s["entry"]])                # the same rule swing tested

    def test_track_first_evening(self):
        rows = self.falling()[:68]
        doc = self.track_days(rows, [68], rows[-1][0])
        self.assertEqual([s["state"] for s in doc["signals"].values()], ["to buy"])

    def test_track_never_forgets(self):
        rows = self.falling()
        doc = self.track_days(rows, [68], rows[61][0])
        had = len(doc["signals"])
        graded = dict(next(iter(doc["signals"].values())), state="graded", net=1.0)
        doc["signals"]["S " + graded["signal"]] = graded
        I.track_merge(doc, [], rows[118][0])                            # the stock vanished
        self.assertEqual(len(doc["signals"]), had)
        self.assertEqual({s["state"] for s in doc["signals"].values()}, {"graded", "no data"})
        I.track_merge(doc, [({}, [dict(graded, net=9.0)])], rows[118][0])
        self.assertEqual(doc["signals"]["S " + graded["signal"]]["net"], 1.0)  # a grade is never rewritten

    def record(self, n, mean, avg=0.0, gone=0):
        rng, doc = random.Random(4), {"start": "2026-12-31", "signals": {}, "average": {}}
        for m in range(n):
            d = "%d-%02d-10" % (2027 + m // 12, m % 12 + 1)
            doc["average"][d] = avg
            for i in range(20):
                doc["signals"]["%s %d" % (d, i)] = {"symbol": "S", "signal": d, "entry": d, "state": "graded", "net": rng.gauss(mean, 3)}
        for i in range(gone):
            doc["signals"]["x%d" % i] = {"symbol": "X", "signal": d, "state": "no data"}
        doc["last"] = "%d-%02d-25" % (2027 + n // 12, n % 12 + 1)
        return doc

    def test_track_verdicts(self):
        st = lambda *x, **k: I.track_judge(self.record(*x, **k))["state"]
        self.assertEqual(st(11, 3), "TOO EARLY")
        self.assertEqual(st(12, 3), "PASSED")
        self.assertEqual(st(12, 0), "NOT PROVEN")
        self.assertEqual(st(12, -3), "FAILED")
        self.assertEqual(st(12, 3, avg=3.0), "NOT PROVEN")              # everything rose: not an edge
        self.assertEqual(st(12, 3, gone=10), "TOO MANY GAPS")
        late = self.record(23, 0)
        for k, s in late["signals"].items():
            if s["entry"] >= "2028":
                s["net"] += 50
        self.assertEqual(I.track_judge(late)["state"], "NOT PROVEN")    # no peeking between checks
        self.assertIn("VERDICT", I.track_text(late, I.track_judge(late)))

    def test_track_command(self):
        self.assertEqual(self.run_("track", "--status")[0], 2)
        self.assertIn("live prices only", self.run_("track")[1])
        self.put("track.json", self.record(3, 1))
        rc, out = self.run_("track", "--status")
        self.assertEqual(rc, 0, out)
        self.assertIn("TOO EARLY", out)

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
