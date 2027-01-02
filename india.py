#!/usr/bin/env python3
"""india-trader: intraday planning for NSE cash-market stocks, in rupees.

Long only, whole shares, intraday only. It reads free public data (Yahoo charts,
NSE's stock lists, Google News) and does arithmetic. It has no broker connection
and cannot place an order. Setup rules and the replay method are adapted from
github.com/Jakeschincariol/day-trader-skill (MIT, see LICENSE). Standard library only.
"""
import argparse
import array
import csv
import datetime as dt
import email.utils
import gzip
import io
import json
import math
import os
import random
import re
import shutil
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP

IST = dt.timezone(dt.timedelta(hours=5, minutes=30), "IST")
OPEN, CLOSE, BARS = 9 * 60 + 15, 15 * 60 + 30, 75
OR_BARS = 3  # 15-minute opening range: the 9:15, 9:20 and 9:25 bars
UA = "india-trader-skill/1.0"
# NSE circular NSE/CMTR/78111, 22 December 2026. Weekday holidays only.
HOLIDAYS = {2027: {
    "2027-01-26": "Republic Day", "2027-03-10": "Id-Ul-Fitr", "2027-03-22": "Holi",
    "2027-03-26": "Good Friday", "2027-04-14": "Ambedkar Jayanti", "2027-04-15": "Ram Navami",
    "2027-04-19": "Mahavir Jayanti", "2027-05-17": "Bakri Id", "2027-06-16": "Muharram",
    "2027-10-29": "Diwali Laxmi Pujan (only a short Muhurat session)"}}
EQUITY_URL = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
N500_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv"
DEFAULTS = {
    "budget": 4600, "max_daily_spend": 4600, "max_loss_per_trade": 460, "max_daily_loss": 460,
    "max_trades_per_day": 1, "min_reward_risk": 1.0, "no_entries_before": "09:35",
    "no_entries_after": "14:30", "flat_by": "15:05", "min_turnover": 50000000,
    "slippage_pct": 0.05, "blocked": [], "paper": True}
NOTE = "Free Yahoo data, unofficial, can lag. Education and tooling, not financial advice."


class Err(Exception):
    pass


# ------------------------------------------------------------------ basics

def rs(x):
    return "₹{:,.2f}".format(x)


def hhmm(text, what="time"):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(text))
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise Err("%s must look like 10:15, got %r" % (what, text))
    return int(m[1]) * 60 + int(m[2])


def clock(mins):
    return "%02d:%02d" % divmod(mins, 60)


def mins_of(t):
    return t.hour * 60 + t.minute


def parse_now(text):
    if not text:
        return dt.datetime.now(IST)
    try:
        return dt.datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=IST)
    except ValueError:
        raise Err('--now must look like "2027-01-04 10:15" (India time)')


def closed_reason(d):
    """None on a trading day, else why it is closed. Unknown years are refused, not guessed."""
    if d.weekday() >= 5:
        return "weekend"
    if d.year not in HOLIDAYS:
        raise Err("no NSE holiday list for %d in this tool: add it from NSE's circular first" % d.year)
    return HOLIDAYS[d.year].get(d.isoformat())


def next_open(now):
    d = now.date()
    if closed_reason(d) is None and mins_of(now) < OPEN:
        return d
    while True:
        d += dt.timedelta(days=1)
        if closed_reason(d) is None:
            return d


def symbol(text):
    s = str(text).strip().upper()
    s = s[:-3] if s.endswith(".NS") else s
    if s.endswith(".BO"):
        raise Err("%s is a BSE ticker: this tool covers NSE only" % s)
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9&-]{0,19}", s):
        raise Err("%r is not an NSE symbol" % text)
    return s


def tick(price):
    """NSE cash tick size by price (circular NSE/FAOP/67134). NSE fixes each stock's tick
    periodically, so a stock near a boundary can differ: the broker's screen wins."""
    for top, t in ((250, "0.01"), (1000, "0.05"), (5000, "0.10"), (10000, "0.50"), (20000, "1.00")):
        if price < top or (price == top and top > 250):
            return Decimal(t)
    return Decimal("5.00")


def to_tick(price, mode="near"):
    t = tick(price)
    n = (Decimal(repr(round(price, 6))) / t).quantize(
        Decimal(1), rounding=ROUND_FLOOR if mode == "down" else ROUND_HALF_UP)
    return float(n * t)


def charges(buy, sell):
    """Estimated intraday charges in rupees on a buy value and a sell value, at Zerodha's
    published rates (zerodha.com/charges, read 2027-01-01). Excludes the Rs 50 + GST a broker
    may add when IT has to square you off."""
    brok = min(20.0, buy * 0.0003) + min(20.0, sell * 0.0003)
    txn = (buy + sell) * 0.0000307
    sebi = (buy + sell) * 0.000001
    return brok + txn + sebi + 0.18 * (brok + txn + sebi) + sell * 0.00025 + buy * 0.00003


def delivery_charges(buy, sell):
    """The same page's charges for shares held overnight: no brokerage, more tax, and a flat
    Rs 15.34 each time a stock is sold, which weighs on small positions."""
    levy = (buy + sell) * (0.0000307 + 0.000001)
    return 1.18 * levy + (buy + sell) * 0.001 + buy * 0.00015 + 15.34


# ------------------------------------------------------------------ files

def load(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except ValueError as e:
        raise Err("%s is not valid JSON: %s" % (path, e))


def save(path, doc):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def config(a):
    raw = load(os.path.join(a.dir, "config.json"), {})
    unknown = set(raw) - set(DEFAULTS)
    if unknown:
        raise Err("config.json has settings this tool does not know: %s" % ", ".join(sorted(unknown)))
    c = dict(DEFAULTS, **raw)
    for k in ("budget", "max_daily_spend", "max_loss_per_trade", "max_daily_loss", "max_trades_per_day",
              "min_reward_risk", "min_turnover", "slippage_pct"):
        if isinstance(c[k], bool) or not isinstance(c[k], (int, float)) or not math.isfinite(c[k]) or c[k] < 0:
            raise Err("config.json: %s must be a number, zero or more" % k)
    for k in ("no_entries_before", "no_entries_after", "flat_by"):
        hhmm(c[k], k)
    if not OPEN < hhmm(c["flat_by"]) < CLOSE:
        raise Err("config.json: flat_by must be between 09:15 and 15:30")
    if not isinstance(c["paper"], bool):
        raise Err("config.json: paper must be true or false")
    if not isinstance(c["blocked"], list):
        raise Err("config.json: blocked must be a list")
    return c


# ------------------------------------------------------------------ data

def http(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        b = r.read()
    return gzip.decompress(b) if b[:2] == b"\x1f\x8b" else b


def yahoo(path):
    """query2 first, query1 on a 429 or 5xx, with a pause."""
    last = None
    for i, host in enumerate(("query2", "query1", "query2")):
        try:
            return json.loads(http("https://%s.finance.yahoo.com%s" % (host, path)))
        except urllib.error.HTTPError as e:
            last = "HTTP %d" % e.code
            if e.code != 429 and e.code < 500:
                break
        except (urllib.error.URLError, OSError, ValueError) as e:
            last = str(getattr(e, "reason", e))
        time.sleep(1 + 3 * i)
    raise Err("Yahoo did not answer (%s)" % last)


def chart(sym, rng, a):
    """One Yahoo chart result of 5-minute bars."""
    if a.offline:
        for ext, op in ((".json", open), (".json.gz", gzip.open)):
            p = os.path.join(a.offline, sym + ext)
            if os.path.exists(p):
                with op(p, "rt", encoding="utf-8") as fh:
                    doc = json.load(fh)
                break
        else:
            raise Err("no saved chart for %s in %s" % (sym, a.offline))
    else:
        doc = yahoo("/v8/finance/chart/%s.NS?range=%s&interval=5m" % (urllib.parse.quote(sym, safe=""), rng))
    res = (doc.get("chart") or {}).get("result")
    if not res:
        raise Err("Yahoo has no data for %s on NSE: check the symbol" % sym)
    meta = res[0].get("meta") or {}
    if meta.get("currency") not in (None, "INR"):
        raise Err("%s came back in %s, not rupees" % (sym, meta["currency"]))
    return res[0]


def sessions(res, now):
    """{date: {slot: bar}} of completed 5-minute bars, 9:15 to 15:30 India time."""
    meta, q = res.get("meta") or {}, res["indicators"]["quote"][0]
    as_of = now.timestamp()
    rmt = meta.get("regularMarketTime")
    # During the session Yahoo may trail the clock: a bar counts only once its data is in.
    if rmt and mins_of(now) < CLOSE:
        as_of = min(as_of, rmt)
    days = {}
    for i, ts in enumerate(res.get("timestamp") or []):
        o, h, l, c, v = ((q.get(k) or [])[i] if i < len(q.get(k) or []) else None
                         for k in ("open", "high", "low", "close", "volume"))
        if None in (o, h, l, c) or ts % 300 or ts + 300 > as_of:
            continue
        t = dt.datetime.fromtimestamp(ts, IST)
        slot = (mins_of(t) - OPEN) // 5
        if 0 <= slot < BARS and mins_of(t) >= OPEN:
            days.setdefault(t.date().isoformat(), {})[slot] = {"o": o, "h": h, "l": l, "c": c, "v": v or 0}
    return days


def lag_note(res, now):
    """A warning when Yahoo's last print is well behind the clock during trading hours."""
    rmt = (res.get("meta") or {}).get("regularMarketTime")
    if rmt and closed_reason(now.date()) is None and OPEN <= mins_of(now) < CLOSE:
        late = (now.timestamp() - rmt) / 60
        if late > 3:
            return "WARNING: Yahoo's last price is %.0f minutes old. Check your broker's live price first." % late
    return None


def spark(symbols, rng, interval):
    """{symbol: {t, c, meta}} for many symbols, 20 a request, 4 requests at a time."""
    def one(chunk):
        names = ",".join(urllib.parse.quote(s + ".NS", safe="") for s in chunk)
        try:
            d = yahoo("/v7/finance/spark?symbols=%s&range=%s&interval=%s" % (names, rng, interval))
        except Err:
            return {}
        out = {}
        for it in (d.get("spark") or {}).get("result") or []:
            r = (it.get("response") or [None])[0]
            if r and r.get("timestamp"):
                out[it["symbol"][:-3]] = {"t": r["timestamp"], "meta": r.get("meta") or {},
                                          "c": r["indicators"]["quote"][0].get("close") or []}
        return out
    got = {}
    with ThreadPoolExecutor(4) as ex:
        for part in ex.map(one, [symbols[i:i + 20] for i in range(0, len(symbols), 20)]):
            got.update(part)
    return got


def universe(a, refresh=False):
    """{"n500": [...], "names": {SYMBOL: company}}: EQ series only (BE and BZ are
    trade-to-trade, where intraday is not allowed)."""
    p = os.path.join(a.dir, "universe.json")
    u = None if refresh else load(p)
    if u:
        return u
    try:
        rows = list(csv.DictReader(io.StringIO(http(EQUITY_URL).decode("utf-8-sig")), skipinitialspace=True))
        n5 = list(csv.DictReader(io.StringIO(http(N500_URL).decode("utf-8-sig")), skipinitialspace=True))
    except (urllib.error.URLError, OSError) as e:
        raise Err("could not download NSE's stock list: %s" % e)
    names = {r["SYMBOL"].strip(): r["NAME OF COMPANY"].strip() for r in rows if r["SERIES"].strip() == "EQ"}
    n500 = [r["Symbol"].strip() for r in n5 if r["Symbol"].strip() in names]
    if len(names) < 1000 or len(n500) < 300:
        raise Err("NSE's stock list looks incomplete (%d stocks, %d in the Nifty 500)" % (len(names), len(n500)))
    u = {"as_of": dt.datetime.now(IST).date().isoformat(), "n500": n500, "names": names}
    save(p, u)
    return u


# ------------------------------------------------------------------ setups

def rsi(c, n=14):
    """Wilder's RSI."""
    if len(c) < n + 1:
        return None
    g = [max(0.0, c[i] - c[i - 1]) for i in range(1, len(c))]
    lo = [max(0.0, c[i - 1] - c[i]) for i in range(1, len(c))]
    ag, al = sum(g[:n]) / n, sum(lo[:n]) / n
    for i in range(n, len(g)):
        ag, al = (ag * (n - 1) + g[i]) / n, (al * (n - 1) + lo[i]) / n
    return 100 - 100 / (1 + ag / al) if al else 100.0


def find_setups(c):
    """Daily closes, oldest first, at least 30 of them."""
    last, tags = c[-1], []
    if last > max(c[-21:-1]):
        tags.append("breakout_20d")
    if c[-6] / c[-16] - 1 > 0.10 and (max(c[-5:]) - min(c[-5:])) / last < 0.05:
        tags.append("bull_flag")
    if c[-2] < sum(c[-21:-1]) / 20 and last > sum(c[-20:]) / 20:
        tags.append("reclaim_ma20")
    r, rp = rsi(c), rsi(c[:-1])
    if r is not None and r < 30:
        tags.append("oversold")
    if rp is not None and rp < 30 and last > c[-2]:
        tags.append("oversold_bounce")
    return tags, r


def daily_closes(s, now):
    """[(date, close)] of finished days. Today's close counts only after the 15:30-15:40 auction."""
    out = {}
    for ts, c in zip(s["t"], s["c"]):
        d = dt.datetime.fromtimestamp(ts, IST).date()
        if c is None or d > now.date() or (d == now.date() and mins_of(now) < 15 * 60 + 45):
            continue
        out[d.isoformat()] = float(c)
    return sorted(out.items())


def orb_trigger(D, level=None):
    """First completed bar after the opening range that CLOSES above the level.
    -> (range high, range low, slot or None), or None when range bars are missing."""
    if any(i not in D for i in range(OR_BARS)):
        return None
    hi, lo = max(D[i]["h"] for i in range(OR_BARS)), min(D[i]["l"] for i in range(OR_BARS))
    lv = hi if level is None else level
    return hi, lo, next((i for i in sorted(D) if i >= OR_BARS and D[i]["c"] > lv), None)


def bar_end(slot):
    return OPEN + 5 * (slot + 1)


# ------------------------------------------------------------------ commands: looking

def cmd_clock(a, now):
    why = closed_reason(now.date())
    m = mins_of(now)
    print("India time %s (%s)." % (now.strftime("%Y-%m-%d %H:%M"), now.strftime("%A")))
    if why is None and OPEN <= m < CLOSE:
        print("NSE OPEN until 15:30. Be flat by %s." % config(a)["flat_by"])
    else:
        print("NSE closed%s. Next open: %s 09:15." % (": " + why if why else "", next_open(now)))
    return 0


def cmd_universe(a, now):
    u = universe(a, refresh=True)
    print("%d NSE stocks that allow intraday (EQ series), %d of them in the Nifty 500." % (len(u["names"]), len(u["n500"])))
    return 0


def pick_symbols(a):
    if a.symbols:
        return [symbol(s) for s in re.split(r"[,\s]+", a.symbols) if s]
    if getattr(a, "watchlist", False):
        w = load(os.path.join(a.dir, "watchlist.json"))
        if not w:
            raise Err("no watchlist yet: run daily first")
        return [h["symbol"] for h in w["hits"]]
    u = universe(a)
    return sorted(u["names"]) if a.all else u["n500"]


def cmd_daily(a, now):
    c = config(a)
    syms = pick_symbols(a)
    cap = a.max_price or c["budget"]
    got = spark(syms, "3mo", "1d")
    hits, scanned, dear, thin, dates = [], 0, 0, 0, {}
    series = {s: daily_closes(x, now) for s, x in got.items()}
    for x in series.values():
        if x:
            dates[x[-1][0]] = dates.get(x[-1][0], 0) + 1
    if not dates:
        raise Err("no charts came back from Yahoo: try again in a few minutes")
    day = max(dates, key=dates.get)
    for s, cl in series.items():
        if len(cl) < 30 or cl[-1][0] != day:
            continue
        price, vol = cl[-1][1], got[s]["meta"].get("regularMarketVolume") or 0
        if price > cap:
            dear += 1
            continue
        if price * vol < c["min_turnover"]:
            thin += 1
            continue
        scanned += 1
        tags, r = find_setups([x[1] for x in cl])
        if tags:
            hits.append({"symbol": s, "price": round(price, 2), "setups": tags, "rsi": round(r, 1),
                         "turnover_cr": round(price * vol / 1e7, 1)})
    hits.sort(key=lambda h: -h["turnover_cr"])
    save(os.path.join(a.dir, "watchlist.json"), {"as_of": day, "hits": hits})
    print("Daily scan, closes through %s. Fetched %d of %d charts; %d scanned (%d cost over %s a share, %d too thinly traded)."
          % (day, len(got), len(syms), scanned, dear, rs(cap), thin))
    for tag in ("breakout_20d", "bull_flag", "reclaim_ma20", "oversold", "oversold_bounce"):
        g = [h for h in hits if tag in h["setups"]]
        print("\n%s: %d" % (tag, len(g)))
        for h in g[:a.show]:
            print("  %-12s %12s  RSI %5.1f  %8.1f cr traded" % (h["symbol"], rs(h["price"]), h["rsi"], h["turnover_cr"]))
    print("\nA scan lists charts that match a rule, not stocks to buy. " + NOTE)
    return 0 if hits else 1


def session_gate(now, c):
    why = closed_reason(now.date())
    if why:
        raise Err("NSE is closed on %s: %s" % (now.date(), why))
    if mins_of(now) < OPEN + 20:
        raise Err("too early: the first bar after the 09:15-09:30 opening range closes at 09:35")
    if mins_of(now) >= CLOSE:
        raise Err("today's session is over. Next open: %s 09:15" % next_open(now))


def cmd_orb(a, now):
    c = config(a)
    session_gate(now, c)
    cutoff = min(mins_of(now), hhmm(c["no_entries_after"]))
    syms, cap, today = pick_symbols(a), a.max_price or c["budget"], now.date().isoformat()
    if a.offline:
        cand, usable = syms, len(syms)
    else:
        cand, usable = [], 0
        for s, x in spark(syms, "1d", "5m").items():
            d = {}
            for ts, p in zip(x["t"], x["c"]):
                t = dt.datetime.fromtimestamp(ts, IST)
                k = (mins_of(t) - OPEN) // 5
                if p is not None and ts % 300 == 0 and t.date() == now.date() and ts + 300 <= now.timestamp():
                    d[k] = p
            if any(i not in d for i in range(OR_BARS)) or max(d[i] for i in range(OR_BARS)) > cap:
                continue
            usable += 1
            top = max(d[i] for i in range(OR_BARS))  # the range high is at least this, so no breakout is lost
            if any(i >= OR_BARS and p >= top for i, p in d.items()):
                cand.append((-(d[max(d)] * (x["meta"].get("regularMarketVolume") or 0)), s))
        cand = [s for _, s in sorted(cand)]
    skipped = max(0, len(cand) - a.max_confirm)
    cand = cand[:a.max_confirm]

    def one(s):
        try:
            D = sessions(chart(s, "1d" if not a.now else "60d", a), now).get(today, {})
        except Err:
            return None
        t = orb_trigger({k: b for k, b in D.items() if bar_end(k) <= cutoff})
        if not t or t[2] is None:
            return None
        hi, lo, k = t
        last = D[max(D)]["c"]
        turn = sum(b["c"] * b["v"] for b in D.values())
        return {"symbol": s, "price": round(D[k]["c"], 2), "last": round(last, 2), "time": clock(bar_end(k)),
                "or_high": round(hi, 2), "or_low": round(lo, 2), "turnover_cr": round(turn / 1e7, 1),
                "setups": ["orb"], "still_above": last > hi}
    with ThreadPoolExecutor(4) as ex:
        hits = [h for h in ex.map(one, cand) if h and h["price"] <= cap]
    if is_live(a):  # before the filter below, so what happened later cannot decide what is recorded
        record_signals(a, hits, now)
    hits = [h for h in hits if h["last"] <= cap]
    hits.sort(key=lambda h: (not h["still_above"], -h["turnover_cr"]))
    save(os.path.join(a.dir, "orb.json"), {"as_of": now.strftime("%Y-%m-%d %H:%M"), "hits": hits})
    print("Opening-range breakouts at %s India time: %d of %d usable charts under %s."
          % (now.strftime("%H:%M"), len(hits), usable, rs(cap)))
    if skipped:
        print("PARTIAL: %d less-traded candidates were not checked (--max-confirm)." % skipped)
    for h in hits[:a.show]:
        print("  %-12s broke %s at %s, now %s%s" % (h["symbol"], rs(h["or_high"]), h["time"], rs(h["last"]),
                                                   "" if h["still_above"] else "  (fell back below)"))
    print("A scan lists charts that match a rule, not stocks to buy. " + NOTE)
    return 0 if hits else 1


TAGS = (("earnings", r"\b(q[1-4]|results?|earnings|profit|revenue|pat|ebitda)\b"),
        ("analyst", r"\b(target|upgrade[sd]?|downgrade[sd]?|brokerages?|rating|overweight|buy call)\b"),
        ("legal", r"\b(sebi|court|probe|fraud|penalty|raid|lawsuit|nclt|tax notice|gst notice|cbi)\b"),
        ("deal", r"\b(acquir\w+|merger|stake|block deal|bulk deal|demerger|order win|wins? order|contract)\b"),
        ("capital", r"\b(qip|rights issue|dividend|bonus|split|buyback|fundrais\w+|pledge[sd]?|ofs)\b"),
        ("risk", r"\b(default|insolvency|resign\w*|ban|asm|gsm|circuit)\b"))


def cmd_news(a, now):
    names = universe(a)["names"]
    for s in map(symbol, a.tickers):
        name = re.sub(r"\s*\b(limited|ltd\.?)\s*$", "", names.get(s, s), flags=re.I).strip()
        keys = {s.lower(), " ".join(name.lower().split()[:2])}
        q = '"%s" %s when:%dd' % (name, "share" if s in names else "NSE", a.days)
        print("%s  %s" % (s, name))
        try:
            root = ET.fromstring(http("https://news.google.com/rss/search?" + urllib.parse.urlencode(
                {"q": q, "hl": "en-IN", "gl": "IN", "ceid": "IN:en"})))
        except (urllib.error.URLError, OSError, ET.ParseError) as e:
            print("  news feed failed: %s" % e)
            continue
        items = []
        for it in root.iter("item"):
            t, when = it.findtext("title") or "", it.findtext("pubDate")
            try:
                d = email.utils.parsedate_to_datetime(when).astimezone(IST)
            except (TypeError, ValueError):
                continue
            if not any(re.search(r"(?<!\w)%s(?!\w)" % re.escape(k), t.lower()) for k in keys):
                continue  # Google matches the whole article: keep headlines that name the company
            if d <= now and now - d <= dt.timedelta(days=a.days):
                items.append((d, t, it.findtext("link") or ""))
        items.sort(reverse=True)
        if not items:
            print("  no headlines in the last %d days" % a.days)
        for d, t, link in items[:a.show]:
            tags = [n for n, p in TAGS if re.search(p, t, re.I)]
            print("  %s  %s%s\n      %s" % (d.strftime("%d %b %H:%M"), t, "  [%s]" % ", ".join(tags) if tags else "", link))
        print("  Company filings: https://www.nseindia.com/get-quotes/equity?symbol=" + urllib.parse.quote(s, safe=""))
    print("Headlines are leads, not facts: open the story or the filing before relying on one.")
    return 0


# ------------------------------------------------------------------ commands: one trade

def cmd_entry(a, now):
    c, s = config(a), symbol(a.symbol)
    session_gate(now, c)
    today = now.date().isoformat()
    res = chart(s, "60d" if a.now else "1d", a)
    D = sessions(res, now).get(today, {})
    note = lag_note(res, now) if not a.now else None
    if note:
        print(note)
    t = orb_trigger(D, a.level)
    if t is None:
        raise Err("%s: the 09:15-09:30 bars are not all in the data yet" % s)
    hi, lo, k = t
    lv = a.level or hi
    first, last = hhmm(c["no_entries_before"]), hhmm(c["no_entries_after"])
    print("%s opening range 09:15-09:30: high %s, low %s. Level to beat: %s." % (s, rs(hi), rs(lo), rs(lv)))
    if k is None or bar_end(k) > last:
        if mins_of(now) >= last:
            print("EXPIRED: no 5-minute close above %s by %s." % (rs(lv), c["no_entries_after"]))
            return 1
        x = D[max(D)]["c"]
        print("WAITING: last 5-minute close %s at %s, %s under the level." % (rs(x), clock(bar_end(max(D))), rs(lv - x)))
        return 1
    if bar_end(k) < first:
        print("TOO EARLY: it broke at %s, before your %s start." % (clock(bar_end(k)), c["no_entries_before"]))
        return 1
    e = {"symbol": s, "date": today, "time": clock(bar_end(k)), "slot": k, "price": to_tick(D[k]["c"]),
         "or_high": round(hi, 2), "or_low": round(lo, 2), "setup": "level" if a.level else "orb"}
    save(os.path.join(a.dir, "entry.json"), e)
    late, x = mins_of(now) - bar_end(k), D[max(D)]["c"]
    print("TRIGGERED at %s: a 5-minute bar closed at %s, above %s." % (e["time"], rs(e["price"]), rs(lv)))
    if late > 5:
        print("That was %d minutes ago; the last close is %s. A late entry is a different trade." % (late, rs(x)))
    if mins_of(now) > last:
        print("It is past your last entry time, %s: no new trade today." % c["no_entries_after"])
        return 1
    print("Nothing was placed. Next: plan (stop and target before buying).")
    return 0


def make_plan(e, stop_rule, target_rule, c):
    entry, lo, hi = e["price"], e.get("or_low"), e.get("or_high")
    kind, _, val = stop_rule.partition(":")
    try:
        if kind in ("or-mid", "or-low"):
            if lo is None:
                raise Err("no opening range for this entry: use price:X or pct:X for the stop")
            raw = (hi + lo) / 2 if kind == "or-mid" else lo
        elif kind == "price":
            raw = float(val)
        elif kind == "pct":
            raw = entry * (1 - float(val) / 100)
        else:
            raise Err("stop must be or-mid, or-low, price:X or pct:X")
        stop = to_tick(raw, "down")
        if not 0 < stop < entry:
            raise Err("the stop %s must be below the entry %s" % (rs(stop), rs(entry)))
        risk = entry - stop
        if target_rule.startswith("price:"):
            target = to_tick(float(target_rule[6:]))
        else:
            target = to_tick(entry + float(target_rule.upper().rstrip("R")) * risk)
    except ValueError:
        raise Err("could not read the stop or target: try --stop or-mid --target 2R")
    if target <= entry:
        raise Err("the target %s must be above the entry %s" % (rs(target), rs(entry)))
    if risk < 0.002 * entry:
        raise Err("the stop is only %.2f%% away: spread and charges alone could use that up" % (100 * risk / entry))
    return dict(e, entry=entry, stop=stop, target=target, stop_rule=stop_rule, risk=round(risk, 2),
                target_rule=target_rule,
                target_r=round((target - entry) / risk, 2), flat_by=c["flat_by"])


def cmd_plan(a, now):
    c = config(a)
    if a.symbol:
        if not a.entry or a.entry <= 0:
            raise Err("--symbol also needs --entry PRICE")
        e = {"symbol": symbol(a.symbol), "date": now.date().isoformat(), "time": now.strftime("%H:%M"),
             "slot": None, "price": to_tick(a.entry), "or_high": None, "or_low": None, "setup": "manual"}
    else:
        e = load(os.path.join(a.dir, "entry.json"))
        if not e:
            raise Err("no triggered entry yet: run entry SYMBOL first")
        if e["date"] != now.date().isoformat():
            raise Err("the saved entry is from %s: run entry again" % e["date"])
    p = make_plan(e, a.stop, a.target, c)
    save(os.path.join(a.dir, "plan.json"), p)
    print("Plan: %s, buy, intraday only, %s" % (p["symbol"], p["date"]))
    print("  Entry   %s\n  Stop    %s  (%s)\n  Target  %s  (%.2f times the risk)" %
          (rs(p["entry"]), rs(p["stop"]), p["stop_rule"], rs(p["target"]), p["target_r"]))
    print("  Risk    %s a share (%.2f%%)\n  Out by  %s, win or lose" % (rs(p["risk"]), 100 * p["risk"] / p["entry"], p["flat_by"]))
    print("A stop is a plan, not a guarantee: a fast market or a circuit limit can stop you getting out at that price.")
    return 0


def today_plan(a, now):
    p = load(os.path.join(a.dir, "plan.json"))
    if not p:
        raise Err("no plan yet: run plan first")
    if p["date"] != now.date().isoformat():
        raise Err("the saved plan is from %s: make a new one" % p["date"])
    return p


def simulate(pool, entry, stop, target, k, last, n=10000, seed=19, window=2):
    """Replay bars k+1..last, each drawn from past bars near that time of day.
    A bar that touches both counts as the stop."""
    rng, risk = random.Random(seed), entry - stop
    cnt, Rs = {"target": 0, "stop": 0, "open": 0}, []
    for _ in range(n):
        p, out = entry, "open"
        for i in range(k + 1, last + 1):
            _, h, l, c = rng.choice(pool[min(last, max(1, i + rng.randint(-window, window)))])
            if p * l <= stop:
                out = "stop"
                break
            if p * h >= target:
                out = "target"
                break
            p *= c
        cnt[out] += 1
        Rs.append(-1.0 if out == "stop" else (target - entry) / risk if out == "target" else (p - entry) / risk)
    return {x: v / n for x, v in cnt.items()}, statistics.mean(Rs)


def history(full, p, last):
    """The same opening-range rule on each past session: what really happened."""
    out = []
    for d, D in full:
        hi, lo, k = orb_trigger(D)
        if k is None or k >= last:
            continue
        e = {"symbol": p["symbol"], "price": to_tick(D[k]["c"]), "or_high": hi, "or_low": lo}
        try:
            q = make_plan(e, p["stop_rule"], "%gR" % p["target_r"], DEFAULTS)
        except Err:
            continue
        res, R = "open", (D[last]["c"] - q["entry"]) / (q["entry"] - q["stop"])
        for i in range(k + 1, last + 1):
            if D[i]["l"] <= q["stop"]:
                res, R = "stop", -1.0
                break
            if D[i]["h"] >= q["target"]:
                res, R = "target", q["target_r"]
                break
        out.append((d, res, R))
    return out


def verdict(pt, ps, r):
    if pt + ps == 0:
        return "No replay reached the stop or the target in time."
    share, even = pt / (pt + ps), 1 / (1 + r)
    d = share - even
    head = ("Close to break-even" if abs(d) < 0.05 else
            ("Leans" if abs(d) < 0.15 else "Strongly") + " toward the " + ("target" if d > 0 else "stop"))
    return "%s: of replays that hit one side, %.0f%% hit the target first; %.0f%% is break-even before charges." % (
        head, 100 * share, 100 * even)


def cmd_replay(a, now):
    p = today_plan(a, now)
    days = sessions(chart(p["symbol"], "60d", a), now)
    k = p["slot"] if p["slot"] is not None else (hhmm(p["time"]) - OPEN) // 5 - 1
    last = (hhmm(p["flat_by"]) - OPEN) // 5 - 1
    if not 0 <= k < last:
        raise Err("the entry time %s leaves no session to replay" % p["time"])
    # Complete up to flat_by is enough: until 4 December 2026 F&O stocks stopped regular trading at 15:15.
    full = [(d, D) for d, D in sorted(days.items()) if d < p["date"] and all(i in D for i in range(last + 1))]
    if len(full) < 20:
        raise Err("only %d full past sessions: too few for a fair replay" % len(full))
    pool = [[] for _ in range(last + 1)]
    for _, D in full:
        for i in range(1, last + 1):
            b, pc = D[i], D[i - 1]["c"]
            pool[i].append((b["o"] / pc, b["h"] / pc, b["l"] / pc, b["c"] / pc))
    prob, avg = simulate(pool, p["entry"], p["stop"], p["target"], k, last, a.replays, a.seed)
    cost = charges(p["entry"], p["entry"]) / (p["entry"] - p["stop"])
    print("%s: %s replays from %s to %s, built from %d past sessions (seed %d)." %
          (p["symbol"], format(a.replays, ","), clock(bar_end(k)), p["flat_by"], len(full), a.seed))
    print("  target first %5.1f%%\n  stop first   %5.1f%%\n  neither      %5.1f%%  (closed at %s)" %
          (100 * prob["target"], 100 * prob["stop"], 100 * prob["open"], p["flat_by"]))
    print("  average result %+.3fR before charges, about %+.3fR after (1R = the amount at risk)" % (avg, avg - cost))
    if p["setup"] == "orb":
        h = history(full, p, last)
        if h:
            n = {x: sum(1 for y in h if y[1] == x) for x in ("target", "stop", "open")}
            print("What really happened on those days: fired %d times, %d target, %d stop, %d neither, average %+.3fR before charges." %
                  (len(h), n["target"], n["stop"], n["open"], statistics.mean(y[2] for y in h)))
    print(verdict(prob["target"], prob["stop"], p["target_r"]))
    print("A simulation from recent bars, not a prediction. News, results and circuit limits are not in it.")
    return 0


def today_log(a, now):
    log = load(os.path.join(a.dir, "log.json"), [])
    return log, [x for x in log if x["date"] == now.date().isoformat()]


def position(log, sym):
    return sum(x["qty"] * (1 if x["side"] == "buy" else -1) for x in log if x["symbol"] == sym)


def worst(p, qty):
    """Loss at the stop, charges included."""
    return qty * (p["entry"] - p["stop"]) + charges(qty * p["entry"], qty * p["stop"])


def check(p, qty, c, log, today, now):
    """Every reason this entry breaks the rules. Empty means PASS."""
    bad, m = [], mins_of(now)
    buys = [x for x in today if x["side"] == "buy"]
    spent, risked = sum(x["qty"] * x["price"] for x in buys), sum(x["max_loss"] for x in buys)
    cost, loss = qty * p["entry"], worst(p, qty)
    why = closed_reason(now.date())
    if why or not OPEN <= m < CLOSE:
        bad.append("NSE is closed%s" % (": " + why if why else ""))
    elif not hhmm(c["no_entries_before"]) <= m <= hhmm(c["no_entries_after"]):
        bad.append("outside your entry window %s to %s" % (c["no_entries_before"], c["no_entries_after"]))
    if p["date"] != now.date().isoformat():
        bad.append("the plan is from %s" % p["date"])
    if p["symbol"] in [str(x).upper() for x in c["blocked"]]:
        bad.append("%s is on your blocked list" % p["symbol"])
    if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
        bad.append("quantity must be one or more whole shares")
    if not 0 < p["stop"] < p["entry"] < p["target"]:
        bad.append("the stop must be below the entry and the target above it")
    elif (p["target"] - p["entry"]) / (p["entry"] - p["stop"]) < c["min_reward_risk"] - 0.005:
        bad.append("reward to risk is under your %g minimum" % c["min_reward_risk"])
    if cost > c["budget"]:
        bad.append("costs %s, over your %s budget" % (rs(cost), rs(c["budget"])))
    if spent + cost > c["max_daily_spend"]:
        bad.append("takes today's buying to %s, over your %s a day" % (rs(spent + cost), rs(c["max_daily_spend"])))
    if loss > c["max_loss_per_trade"]:
        bad.append("could lose %s at the stop, over your %s a trade" % (rs(loss), rs(c["max_loss_per_trade"])))
    if risked + loss > c["max_daily_loss"]:
        bad.append("takes today's possible loss to %s, over your %s a day" % (rs(risked + loss), rs(c["max_daily_loss"])))
    if len(buys) >= c["max_trades_per_day"]:
        bad.append("%d trade(s) already today, your limit is %g" % (len(buys), c["max_trades_per_day"]))
    if position(log, p["symbol"]) > 0:
        bad.append("you already hold %s" % p["symbol"])
    return bad


def cmd_size(a, now):
    c, p = config(a), today_plan(a, now)
    log, today = today_log(a, now)
    buys = [x for x in today if x["side"] == "buy"]
    cash = min(c["budget"], c["max_daily_spend"] - sum(x["qty"] * x["price"] for x in buys))
    room = min(c["max_loss_per_trade"], c["max_daily_loss"] - sum(x["max_loss"] for x in buys))
    by_cash = max(0, math.floor(cash / p["entry"] + 1e-9))
    qty = by_cash
    while qty and worst(p, qty) > room:
        qty -= 1
    if not qty:
        if not by_cash:
            raise Err("no order: one share costs %s and you have %s left to use" % (rs(p["entry"]), rs(max(0, cash))))
        raise Err("no order: one share could lose %s including charges, over the %s you have left to risk" % (rs(worst(p, 1)), rs(max(0, room))))
    save(os.path.join(a.dir, "order.json"), dict(p, qty=qty, max_loss=round(worst(p, qty), 2)))
    b, t = qty * p["entry"], qty * p["target"]
    print("%d share(s) of %s = %s (%s decides the size)" % (qty, p["symbol"], rs(b), "your budget" if qty == by_cash else "your max loss"))
    print("  If the stop fills:   about -%s including %s charges" % (rs(worst(p, qty)), rs(charges(b, qty * p["stop"]))))
    print("  If the target fills: about +%s after %s charges" % (rs(t - b - charges(b, t)), rs(charges(b, t))))
    print("Next: ticket (checks your limits and shows what to enter at your broker).")
    return 0


def cmd_ticket(a, now):
    c, o = config(a), load(os.path.join(a.dir, "order.json"))
    if not o:
        raise Err("no order yet: run size first")
    log, today = today_log(a, now)
    bad = check(o, o["qty"], c, log, today, now)
    if not c["paper"]:
        m = method_of(o["stop_rule"], o["target_rule"], o["setup"])
        g = gate_status(log, m)[m]
        if not g["ok"]:
            bad.append("real money is LOCKED for \"%s\": %s. Keep \"paper\": true until it passes (see gate)" % (m, g["why"]))
    if not bad and not a.now and not a.offline:
        res = chart(o["symbol"], "1d", a)
        note, x = lag_note(res, now), res["meta"].get("regularMarketPrice")
        if note:
            print(note)
        if x and x <= o["stop"]:
            bad.append("the price (%s) is already at or below the stop: the setup has failed" % rs(x))
        elif x and x >= o["target"]:
            bad.append("the price (%s) already reached the target: the move has happened" % rs(x))
        elif x and x > o["entry"]:
            print("The price is %s, above your limit: the order may not fill. Do not raise the limit without a new plan." % rs(x))
    if bad:
        print("BLOCKED: do not place this order.")
        for b in bad:
            print("  - " + b)
        return 1
    print("PASS: within your limits. %s" % ("PAPER TRADE, no real money: log the buy now, at the live price, or it will not count." if c["paper"]
                                             else "REAL MONEY: your results passed the gate. That is not a promise about this trade."))
    print("%s This tool cannot place it." % ("With real money you would enter:" if c["paper"] else "You enter this yourself in your broker's app."))
    print("  1. BUY %d %s, NSE, intraday (MIS), LIMIT %s" % (o["qty"], o["symbol"], rs(o["entry"])))
    print("  2. As soon as it fills: SELL %d, intraday (MIS), stop-loss (SL-M), trigger %s" % (o["qty"], rs(o["stop"])))
    print("  3. Target %s: when it gets there, cancel the stop order, then sell" % rs(o["target"]))
    print("  4. Still open at %s: cancel the stop order, then sell at market" % o["flat_by"])
    print("Only ever have one sell order live for these shares: if two fill, you end up short.")
    print("Most it should lose at the stop: about %s (it can fill worse)." % rs(o["max_loss"]))
    print("Then record it: log buy %s --qty %d --price YOUR_FILL" % (o["symbol"], o["qty"]))
    return 0


def cmd_log(a, now):
    path = os.path.join(a.dir, "log.json")
    log, today = today_log(a, now)
    if not a.side:
        for x in log:
            print("%s %s  %-4s %d %s at %s" % (x["date"], x["time"], x["side"], x["qty"], x["symbol"], rs(x["price"])))
        print("%d record(s)." % len(log))
        return 0
    if not a.symbol or not a.qty or not a.price or a.qty < 1 or a.price <= 0:
        raise Err("log needs a symbol, --qty and --price")
    s, c = symbol(a.symbol), config(a)
    x = {"date": now.date().isoformat(), "time": now.strftime("%H:%M"), "side": a.side, "symbol": s, "qty": a.qty, "price": a.price,
         "mode": "paper" if c["paper"] else "real"}
    if a.side == "buy":
        o = load(os.path.join(a.dir, "order.json"))
        if o and o["symbol"] == s and o["date"] == x["date"] and o["stop"] < a.price:
            x["max_loss"] = round(worst(dict(o, entry=a.price), a.qty), 2)
            x.update({k: o[k] for k in ("stop", "target", "flat_by")}, method=method_of(o["stop_rule"], o["target_rule"], o["setup"]))
            x["counts"] = True
            if not is_live(a):
                x.update(counts=False, why="it was logged with a pinned clock or saved data")
            elif closed_reason(now.date()) or not OPEN <= mins_of(now) < hhmm(o["flat_by"]):
                x.update(counts=False, why="it was not logged while the trade could be made")
            elif a.price >= o["target"]:
                x.update(counts=False, why="the price was already past the target")
        else:
            x.update(max_loss=c["max_daily_loss"], counts=False, why="it had no matching plan")
            print("No matching plan, so this uses up today's whole loss limit.")
        if not x["counts"]:
            print("This will not count toward the gate: %s." % x["why"])
    else:
        held = position(log, s)
        if a.qty > held:
            raise Err("the log shows %d %s held, so %d cannot be sold" % (held, s, a.qty))
        buys = [y for y in log if y["symbol"] == s and y["side"] == "buy"]
        cost = buys[-1]["price"] * a.qty
        got = a.price * a.qty
        print("Result: %+.2f rupees before charges, about %+.2f after." % (got - cost, got - cost - charges(cost, got)))
    log.append(x)
    save(path, log)
    print("Recorded: %s %d %s at %s." % (a.side, a.qty, s, rs(a.price)))
    return 0


def cmd_watch(a, now):
    """One check of the open trade. Exit 0 = something needs attention."""
    log, _ = today_log(a, now)
    o = load(os.path.join(a.dir, "order.json"))
    if not o or position(log, o["symbol"]) <= 0:
        print("No open trade in the log.")
        return 1
    if o["date"] != now.date().isoformat():
        print("ALERT: the log still shows %s from %s. Check your broker now." % (o["symbol"], o["date"]))
        return 0
    rang = False
    buy = [x for x in log if x["symbol"] == o["symbol"] and x["side"] == "buy"][-1]
    since = (hhmm(buy["time"]) - OPEN + 4) // 5  # only bars that started after the fill
    if mins_of(now) >= hhmm(o["flat_by"]):
        print("ALERT: it is %s. Close %s now: cancel the stop order, then sell." % (now.strftime("%H:%M"), o["symbol"]))
        rang = True
    res = chart(o["symbol"], "60d" if a.now else "1d", a)
    note = lag_note(res, now) if not a.now else None
    if note:
        print(note)
    D = sessions(res, now).get(o["date"], {})
    after = [D[k] for k in sorted(D) if k >= since]
    live = (res.get("meta") or {}).get("regularMarketPrice") if not a.now else None
    x = live or (after[-1]["c"] if after else buy["price"])
    low, high = min([b["l"] for b in after] + [x]), max([b["h"] for b in after] + [x])
    if low <= o["stop"]:
        print("ALERT: %s touched the stop %s. Check that your stop order filled." % (o["symbol"], rs(o["stop"])))
        rang = True
    if high >= o["target"]:
        print("ALERT: %s touched the target %s." % (o["symbol"], rs(o["target"])))
        rang = True
    print("%s %s. Stop %s, target %s, out by %s." % (o["symbol"], rs(x), rs(o["stop"]), rs(o["target"]), o["flat_by"]))
    return 0 if rang else 1


# ------------------------------------------------------------------ prove it first

# Fixed here on purpose, not in config.json: the pass mark is set before the results are in.
CHECKPOINTS = (30, 50, 75, 100, 150, 200, 300, 400, 500, 750, 1000)
ALPHA = 0.025    # one-sided, at each checkpoint, split across the methods tried
RECENT = 30      # the latest trades must still average above zero
ALLOW_PINNED = False  # tests only: lets --now and --offline runs count


def is_live(a):
    return ALLOW_PINNED or not (a.now or a.offline)


def method_of(stop_rule, target_rule, setup):
    kind = "price" if stop_rule.startswith("price:") else stop_rule
    target = "price" if target_rule.startswith("price:") else "%gR" % float(target_rule.upper().rstrip("R"))
    return "%s, stop %s, target %s" % (setup, kind, target)


def outcome(D, start, stop, target, last, first_partial=False):
    """Walk the bars from slot `start` to `last`. Stop before target inside one bar; a gap
    through the stop fills at the open. In a bar that was already under way at the fill,
    only the stop counts. -> (result, exit price) or None without bars."""
    ks = [k for k in sorted(D) if start <= k <= last]
    if not ks or ks[-1] < last - 2:
        return None
    for k in ks:
        b = D[k]
        if b["l"] <= stop:
            return "stop", stop if k == start and first_partial else min(stop, b["o"])
        if b["h"] >= target and not (k == start and first_partial):
            return "target", target
    return "open", D[ks[-1]]["c"]


def net_r(buy, stop, res, px, qty, slip):
    """Result in R after charges. Exits at market (stop, or out of time) also pay slippage."""
    sell = px if res == "target" else px * (1 - slip / 100)
    return (qty * (sell - buy) - charges(qty * buy, qty * sell)) / (qty * (buy - stop)), sell


def record_signals(a, hits, now):
    """Keep every breakout a live scan finds, taken or not. The first sighting stays."""
    path = os.path.join(a.dir, "signals.json")
    doc = load(path, {})
    day = doc.setdefault(now.date().isoformat(), {})
    for h in hits:
        day.setdefault(h["symbol"], {k: h[k] for k in ("price", "time", "or_high", "or_low")})
    save(path, doc)
    return len(day)


def play(D, start, entry, stop, target, c):
    """One buy at `entry`, walked from slot `start` to flat_by. r and rupees are after charges
    and slippage, gross is before. None without bars."""
    got = outcome(D, start, stop, target, (hhmm(c["flat_by"]) - OPEN) // 5 - 1)
    if got is None:
        return None
    buy = entry * (1 + c["slippage_pct"] / 100)
    qty = max(1, int(c["budget"] // buy))
    r, _ = net_r(buy, stop, got[0], got[1], qty, c["slippage_pct"])
    return {"res": got[0], "r": round(r, 3), "gross": (got[1] - entry) / (entry - stop), "rupees": r * qty * (buy - stop)}


def standard_plan(s, c):
    """Midpoint stop, 2R target: the plan every signal is graded on."""
    return make_plan({"price": to_tick(s["price"]), "or_high": s["or_high"], "or_low": s["or_low"]}, "or-mid", "2R", c)


def grade_signal(s, D, c):
    """One signal under the standard plan, out at flat_by."""
    try:
        p = standard_plan(s, c)
    except Err:
        return {"res": "no plan"}
    g = play(D, (hhmm(s["time"]) - OPEN) // 5, p["entry"], p["stop"], p["target"], c)
    return g and {"res": g["res"], "r": g["r"]}


def grade_trade(x, D, c):
    """One logged buy. The exit comes from the market's bars, never from what was typed in."""
    m = hhmm(x["time"])
    k, last = (m - OPEN) // 5, (hhmm(x["flat_by"]) - OPEN) // 5 - 1
    near = [D[i] for i in (k - 1, k, k + 1) if i in D]
    if not near or k > last:
        return {"res": "not counted", "why": "no market data at the time it was logged"}
    lo, hi = min(b["l"] for b in near), max(b["h"] for b in near)
    if not lo * 0.9995 <= x["price"] <= hi * 1.0005:
        return {"res": "not counted", "why": "it was not trading at %s around %s" % (rs(x["price"]), x["time"])}
    got = outcome(D, k, x["stop"], x["target"], last, first_partial=m % 5 != 0)
    if got is None:
        return {"res": "not counted", "why": "market data is missing for that day"}
    r, sell = net_r(x["price"], x["stop"], got[0], got[1], x["qty"], c["slippage_pct"])
    return {"res": got[0], "r": round(r, 3), "exit": round(sell, 2)}


def t_crit(alpha, df):
    """One-sided Student t cut-off (Cornish-Fisher, good to about 0.01 from df 20 up)."""
    z = statistics.NormalDist().inv_cdf(1 - alpha)
    return (z + (z ** 3 + z) / (4 * df) + (5 * z ** 5 + 16 * z ** 3 + 3 * z) / (96 * df ** 2)
            + (3 * z ** 7 + 19 * z ** 5 + 17 * z ** 3 - 15 * z) / (384 * df ** 3))


def proven_at(rs_, methods=1):
    """The first checkpoint where the average after charges is above zero by more than luck
    would explain, or None."""
    for n in CHECKPOINTS:
        if len(rs_) < n:
            return None
        part = rs_[:n]
        sd = statistics.stdev(part)
        if statistics.mean(part) > t_crit(ALPHA / methods, n - 1) * sd / math.sqrt(n) and sd > 0:
            return n
    return None


def gate_status(log, method=None):
    """{method: {n, mean, ok, why}} from graded buys, oldest first."""
    groups = {}
    for x in log:
        if x["side"] == "buy" and "r" in (x.get("graded") or {}):
            groups.setdefault(x["method"], []).append(x["graded"]["r"])
    if method:
        groups.setdefault(method, [])
    tried = max(1, sum(1 for v in groups.values() if v))
    waiting = sum(1 for x in log if x["side"] == "buy" and x.get("counts") and not x.get("graded"))
    out = {}
    for k, v in groups.items():
        at, n = proven_at(v, tried), len(v)
        nxt = next((c for c in CHECKPOINTS if c > n), None)
        if waiting:
            ok, why = False, "%d trade(s) still need grading: run grade after the close" % waiting
        elif n < CHECKPOINTS[0]:
            ok, why = False, "%d of %d trades needed before the first check" % (n, CHECKPOINTS[0])
        elif at is None:
            ok, why = False, "not proven: %d trades average %+.2fR after charges, which luck or a losing method could explain. %s" % (
                n, statistics.mean(v), "Next check at %d trades" % nxt if nxt else "No checks left")
        elif statistics.mean(v[-RECENT:]) <= 0:
            ok, why = False, "it passed at %d trades, but your latest %d average %+.2fR, so it is locked again" % (
                at, RECENT, statistics.mean(v[-RECENT:]))
        else:
            ok, why = True, "passed at %d trades; all %d average %+.2fR after charges" % (at, n, statistics.mean(v))
        out[k] = {"n": n, "ok": ok, "why": why}
    return out


def cmd_grade(a, now):
    c = config(a)
    sp, lp = os.path.join(a.dir, "signals.json"), os.path.join(a.dir, "log.json")
    sig, log = load(sp, {}), load(lp, [])
    today, done = now.date().isoformat(), mins_of(now) >= CLOSE + 15

    def over(d):
        return d < today or (d == today and done)
    want = {}
    for d, day in sig.items():
        for s, x in day.items():
            if over(d) and "graded" not in x:
                want.setdefault(s, set()).add(d)
    for x in log:
        if x["side"] == "buy" and x.get("counts") and not x.get("graded") and over(x["date"]):
            want.setdefault(x["symbol"], set()).add(x["date"])
    if not want:
        print("Nothing to grade yet.%s" % ("" if done else " Today's signals can be graded from 15:45."))
        return 1

    def fetch(s):
        try:
            return s, sessions(chart(s, "1d" if want[s] == {today} and not a.now else "60d", a), now)
        except Err:
            return s, None
    with ThreadPoolExecutor(4) as ex:
        bars = dict(ex.map(fetch, sorted(want)))
    failed = sorted(s for s, b in bars.items() if b is None)
    n_sig = n_tr = 0
    oldest = (now.date() - dt.timedelta(days=80)).isoformat()
    for d, day in sig.items():
        for s, x in day.items():
            if over(d) and "graded" not in x and bars.get(s) is not None:
                g = grade_signal(x, bars[s].get(d, {}), c)
                if g is None and d < oldest:
                    g = {"res": "no data"}
                if g:
                    x["graded"] = g
                    n_sig += 1
    for x in list(log):
        if x["side"] != "buy" or not x.get("counts") or x.get("graded") or not over(x["date"]) or bars.get(x["symbol"]) is None:
            continue
        D = bars[x["symbol"]].get(x["date"])
        if D is None and x["date"] >= oldest:
            continue  # Yahoo has the stock but not the day yet: try again later
        x["graded"] = g = grade_trade(x, D or {}, c)
        n_tr += 1
        print("%s %s: %s" % (x["date"], x["symbol"], "%s, %+.2fR after charges" % (
            {"stop": "stop hit", "target": "target hit", "open": "closed at " + x["flat_by"]}[g["res"]], g["r"])
            if "r" in g else "not counted: " + g["why"]))
        left = min(x["qty"], position([y for y in log if y["date"] <= x["date"]], x["symbol"]))
        if x["mode"] == "paper" and left > 0:
            log.append({"date": x["date"], "time": x["flat_by"], "side": "sell", "symbol": x["symbol"], "qty": left,
                        "price": g.get("exit", x["price"]), "mode": "paper", "auto": True})
    save(sp, sig)
    save(lp, log)
    print("Graded %d signal(s) and %d trade(s)." % (n_sig, n_tr))
    if failed:
        print("No data for %s: run grade again later." % ", ".join(failed))
    return 0


def evidence(sig, log, seed=19, draws=5000):
    """Every signal, your picks, and random picks from the same days."""
    days = {d: {s: x["graded"]["r"] for s, x in day.items() if "r" in (x.get("graded") or {})} for d, day in sig.items()}
    days = {d: v for d, v in sorted(days.items()) if v}
    means = [statistics.mean(v.values()) for v in days.values()]
    picks = [(x["date"], x["symbol"]) for x in log if x["side"] == "buy" and x.get("counts")
             and x["symbol"] in days.get(x["date"], {})]
    out = {"days": len(days), "signals": sum(map(len, days.values())), "picks": len(picks)}
    if means:
        out["all"] = statistics.mean(means)
        if len(means) >= 20:
            # Signals on one day move together, so the day is the unit, not the signal.
            half = t_crit(0.025, len(means) - 1) * statistics.stdev(means) / math.sqrt(len(means))
            out["range"] = (out["all"] - half, out["all"] + half)
    if picks:
        out["yours"] = statistics.mean(days[d][s] for d, s in picks)
        out["random"] = statistics.mean(statistics.mean(days[d].values()) for d, _ in picks)
        rng, pools = random.Random(seed), [list(days[d].values()) for d, _ in picks]
        beat = sum(statistics.fmean(rng.choice(p) for p in pools) < out["yours"] for _ in range(draws))
        out["beats"] = beat / draws
    return out


def cmd_gate(a, now):
    c, log = config(a), load(os.path.join(a.dir, "log.json"), [])
    st = gate_status(log)
    e = evidence(load(os.path.join(a.dir, "signals.json"), {}), log)
    print("PROVE IT FIRST. Results are in R after charges: 1R is the amount at risk on a trade.\n")
    if not st:
        print("Real money: LOCKED. No graded trades yet, %d needed before the first check." % CHECKPOINTS[0])
    for k, v in sorted(st.items(), key=lambda kv: -kv[1]["n"]):
        print("Real money: %s for \"%s\"\n  %s." % ("UNLOCKED" if v["ok"] else "LOCKED", k, v["why"]))
    if len(st) > 1:
        print("  You have tried %d methods, so each needs stronger results: one of several can look good by luck." % len(st))
    print()
    if e["days"]:
        print("Every signal:  %+.2fR on average (%d signals over %d days)" % (e["all"], e["signals"], e["days"]))
        print("               " + ("likely range %+.2fR to %+.2fR" % e["range"] if "range" in e else
                                  "too early to judge: 20 days needed, signals on one day move together"))
    if e["picks"]:
        print("Your picks:    %+.2fR on average (%d)\nRandom picks:  %+.2fR on average, same days" % (e["yours"], e["picks"], e["random"]))
        print("               " + ("your picks beat %.0f%% of random ones%s" % (100 * e["beats"],
              "" if e["beats"] >= 0.95 else ": not clearly better than chance") if e["picks"] >= 20 else
              "too early to compare: 20 picks needed"))
        print("These two lines use the standard plan (midpoint stop, 2R) for a fair comparison.")
    bad = [x for x in log if x["side"] == "buy" and (x.get("counts") is False or (x.get("graded") or {}).get("res") == "not counted")]
    if bad:
        print("\nNot counted: %d trade(s), e.g. %s %s: %s." % (len(bad), bad[-1]["date"], bad[-1]["symbol"],
              bad[-1].get("why") or bad[-1]["graded"]["why"]))
    print("\nPassing means luck is an unlikely explanation, not that the next trades will win.")
    return 0 if any(v["ok"] for v in st.values()) else 1


# ------------------------------------------------------------------ test the past

def pack(D):
    """A day's bars as one flat array: 500 stocks x 60 days of dicts would need about 1 GB."""
    x = array.array("d", [math.nan]) * (5 * BARS)
    for k, b in D.items():
        x[5 * k:5 * k + 5] = array.array("d", [b["o"], b["h"], b["l"], b["c"], b["v"]])
    return x


def unpack(x):
    return {k: dict(zip("ohlcv", x[5 * k:5 * k + 5])) for k in range(BARS) if x[5 * k] == x[5 * k]}


def past_bars(syms, a, now):
    """{symbol: {date: packed bars}} of finished sessions, and the symbols that failed.
    Downloads are kept for the day, so a second run is quick and a broken one resumes."""
    done, today = mins_of(now) >= CLOSE + 15, now.date()
    keep = os.path.join(a.dir, "bars", (today if done else today - dt.timedelta(days=1)).isoformat())
    saved = argparse.Namespace(offline=keep)

    def one(s):
        try:
            if a.offline:
                res = chart(s, "60d", a)
            else:
                try:
                    res = chart(s, "60d", saved)
                except (Err, OSError, ValueError):
                    res = chart(s, "60d", a)
                    p = os.path.join(keep, s + ".json.gz")
                    with gzip.open(p + ".tmp", "wt", encoding="utf-8") as fh:
                        json.dump({"chart": {"result": [res]}}, fh)
                    os.replace(p + ".tmp", p)
            return s, {d: pack(D) for d, D in sessions(res, now).items() if d < today.isoformat() or done}
        except Err:
            return s, None
    if not a.offline:
        os.makedirs(keep, exist_ok=True)
    with ThreadPoolExecutor(6) as ex:
        got = dict(ex.map(one, syms))
    return {s: v for s, v in got.items() if v}, sorted(s for s, v in got.items() if not v)


def backtest(bars, c, cap, seed=19):
    """Every breakout the live rule would have called, on the standard plan. Each is paired with a
    control: a random other stock that had NOT broken out, bought at the same minute with the
    same percentage stop and target. -> (rows, signals with no plan, signals missing bars)"""
    cutoff, rng = hhmm(c["no_entries_after"]), random.Random(seed)
    rows, no_plan, missing = [], 0, 0
    for d in sorted({d for v in bars.values() for d in v}):
        day, trig = {s: unpack(v[d]) for s, v in sorted(bars.items()) if d in v}, {}
        for s, D in day.items():
            t = orb_trigger(D)
            if t:
                trig[s] = t
        names = list(trig)
        for s, (hi, lo, k) in trig.items():
            D = day[s]
            if k is None or bar_end(k) > cutoff or D[k]["c"] > cap:
                continue
            sig = {"price": D[k]["c"], "or_high": hi, "or_low": lo}
            try:
                p = standard_plan(sig, c)
            except Err:
                no_plan += 1
                continue
            g = play(D, k + 1, p["entry"], p["stop"], p["target"], c)
            if g is None:
                missing += 1
                continue
            row = dict(g, date=d, symbol=s, time=clock(bar_end(k)), risk_pct=100 * p["risk"] / p["entry"])
            b = D.get(k + 1)  # five minutes late, same stop and target; no trade if it is already over
            if b and b["l"] > p["stop"] and b["h"] < p["target"]:
                late = play(D, k + 2, b["c"], p["stop"], p["target"], c)
                if late:
                    row["late"] = late["rupees"]
            for o in rng.sample(names, min(len(names), 40)):
                x, ok = day[o], trig[o][2]
                if o == s or k not in x or x[k]["c"] > cap or (ok is not None and ok <= k):
                    continue
                e = x[k]["c"]
                h = play(x, k + 1, e, e * p["stop"] / p["entry"], e * p["target"] / p["entry"], c)
                if h:
                    row["control"] = h["r"]
                    break
            rows.append(row)
    return rows, no_plan, missing


def by_day(rows, key):
    """Each day's average, so a busy day counts once: its signals move together."""
    out = {}
    for x in rows:
        v = key(x)
        if v is not None:
            out.setdefault(x["date"], []).append(v)
    return [statistics.fmean(v) for _, v in sorted(out.items())]


def mean_range(v):
    """Average and its 95% range, or None for the range under 20 days."""
    m = statistics.fmean(v)
    if len(v) < 20:
        return m, None
    half = t_crit(0.025, len(v) - 1) * statistics.stdev(v) / math.sqrt(len(v))
    return m, (m - half, m + half)


def cmd_backtest(a, now):
    c = config(a)
    cap, syms = a.max_price or c["budget"], pick_symbols(a)
    bars, failed = past_bars(syms, a, now)
    if not bars:
        raise Err("no past prices came back from Yahoo: try again in a few minutes")
    rows, no_plan, missing = backtest(bars, c, cap, a.seed)
    if not rows:
        raise Err("no breakouts to test in this data")
    save(os.path.join(a.dir, "backtest.json"), {"made": now.strftime("%Y-%m-%d %H:%M"), "rows": rows})
    days = sorted({x["date"] for x in rows})
    n = {k: 100 * sum(x["res"] == k for x in rows) / len(rows) for k in ("target", "stop", "open")}
    net, span = mean_range(by_day(rows, lambda x: x["r"]))
    gross = statistics.fmean(by_day(rows, lambda x: x["gross"]))
    money = by_day(rows, lambda x: x["rupees"])
    R = lambda s: "likely range %+.2fR to %+.2fR" % s if s else "too few days for a range: 20 needed"

    print("TEST OF THE PAST: opening-range breakout, midpoint stop, 2R target, out by %s." % c["flat_by"])
    print("%d breakouts in %d of %d stocks over %d sessions, %s to %s." % (
        len(rows), len({x["symbol"] for x in rows}), len(syms), len(days), days[0], days[-1]))
    if failed:
        print("%sNo data for %d stock(s): %s%s" % ("PARTIAL. " if len(failed) > len(syms) / 20 else "", len(failed),
              ", ".join(failed[:8]), "..." if len(failed) > 8 else ""))
    print("Left out: %d with a stop too close to plan, %d with missing prices.\n" % (no_plan, missing))
    print("  target hit %.0f%%, stop hit %.0f%%, neither by %s %.0f%%" % (n["target"], n["stop"], c["flat_by"], n["open"]))
    print("  before charges  %+.2fR a trade" % gross)
    print("  after charges   %+.2fR a trade, %s" % (net, R(span)))
    print("  in rupees       %+.0f a trade with a %s budget, %.0f%% of days positive" % (
        statistics.fmean(money), rs(c["budget"]), 100 * sum(x > 0 for x in money) / len(money)))
    half = len(days) // 2
    if half:
        older, newer = ([x for x in rows if (x["date"] < days[half]) == w] for w in (True, False))
        print("  older half %+.2fR, newer half %+.2fR" % tuple(statistics.fmean(by_day(h, lambda x: x["r"])) for h in (older, newer)))
    late = [x for x in rows if "late" in x]
    if late:
        print("  bought 5 minutes late: %+.0f rupees a trade" % statistics.fmean(by_day(late, lambda x: x["late"])))
    pair = [x for x in rows if "control" in x]
    if pair:
        ctl = statistics.fmean(by_day(pair, lambda x: x["control"]))
        gap, gs = mean_range(by_day(pair, lambda x: x["r"] - x["control"]))
        print("\nDoes the breakout itself help? Random stocks with no breakout, bought at the same minutes: %+.2fR." % ctl)
        print("  breakout minus random: %+.2fR, %s" % (gap, R(gs)))
    print()
    if not span:
        print("VERDICT: too little data to judge.")
    elif span[0] > 0:
        print("VERDICT: it made money after charges by more than luck would usually explain, in this one period.")
    elif span[1] < 0:
        print("VERDICT: it lost money after charges, by more than bad luck would usually explain.")
    else:
        print("VERDICT: not proven. The result is small enough to be luck, either way.")
    print("This is %d sessions of one market. The stock list is today's, so it leans toward past winners." % len(days))
    print("It does not count toward the gate: only live, logged trades do. " + NOTE)
    return 0


# ------------------------------------------------------------------ what separates winners

HOLDOUT = 20     # newest sessions, kept out of the search and used once
MIN_DAYS, MIN_TRADES = 25, 300  # a group smaller than this in the search days is ignored
FEATURES = {     # what each number is, and names for its low, middle and high third
    "volume": ("volume so far against the stock's usual by that time", ("light", "normal", "heavy")),
    "gap": ("open against the previous close", ("low", "middle", "high")),
    "time": ("time of the breakout", ("early", "middle", "late")),
    "market": ("average stock since the open, at that minute", ("weak", "middle", "strong")),
    "rsi": ("daily RSI at the previous close", ("low", "middle", "high")),
    "stop": ("distance to the stop", ("tight", "middle", "wide")),
    "trend": ("previous close against its 20-day average", ("low", "middle", "high"))}


def add_features(rows, bars, daily):
    """Adds x["f"] to each row, using only what was known when the breakout bar closed."""
    vol, move = {}, {}
    for s, v in bars.items():
        for d, x in v.items():
            tot, cum = 0.0, []
            for k in range(BARS):
                b = x[5 * k + 4]
                tot += b if k and b == b else 0.0  # Yahoo leaves the 9:15 bar's volume at zero on most days
                cum.append(tot)
                c0, ck = x[0], x[5 * k + 3]
                if c0 == c0 and ck == ck:
                    m = move.setdefault((d, k), [0.0, 0])
                    m[0] += ck / c0 - 1
                    m[1] += 1
            vol.setdefault(s, {})[d] = cum
    for x in rows:
        s, d, k = x["symbol"], x["date"], (hhmm(x["time"]) - OPEN) // 5 - 1
        past = [vol[s][e][k] for e in sorted(vol[s]) if e < d][-20:]
        usual = statistics.fmean(past) if len(past) >= 10 else 0
        cl = [c for e, c in daily.get(s, []) if e < d]
        m, f = move[d, k], {"time": k, "stop": x["risk_pct"]}
        if usual > 0:
            f["volume"] = vol[s][d][k] / usual
        if m[1] >= 50:
            f["market"] = 100 * m[0] / m[1]
        if cl and bars[s][d][0] == bars[s][d][0]:
            f["gap"] = 100 * (bars[s][d][0] / cl[-1] - 1)
        if len(cl) >= 30:
            f["rsi"] = rsi(cl)
            f["trend"] = 100 * (cl[-1] / statistics.fmean(cl[-20:]) - 1)
        x["f"] = f
    return rows


def group_days(rows, cuts):
    """{group: {date: [sum of R, trades]}} for every third of every number, and every pair of them."""
    out = {}
    for x in rows:
        tags = [(n, (v > cuts[n][0]) + (v > cuts[n][1])) for n, v in sorted(x["f"].items()) if n in cuts]
        for i, g in enumerate(tags):
            for key in [(g,)] + [(g, h) for h in tags[i + 1:]]:
                y = out.setdefault(key, {}).setdefault(x["date"], [0.0, 0])
                y[0] += x["r"]
                y[1] += 1
    return out


def study(rows):
    """Search the older sessions only, pick the steadiest group, then look at it once in the newest."""
    days = sorted({x["date"] for x in rows})
    if len(days) < HOLDOUT + MIN_DAYS:
        raise Err("only %d sessions: %d needed" % (len(days), HOLDOUT + MIN_DAYS))
    first = days[-HOLDOUT]
    old, new = [x for x in rows if x["date"] < first], [x for x in rows if x["date"] >= first]
    cuts = {}
    for n in FEATURES:
        v = sorted(x["f"][n] for x in old if n in x["f"])
        if len(v) >= 3 * MIN_TRADES:
            cuts[n] = (v[len(v) // 3], v[2 * len(v) // 3])
    found = []
    for g, by in group_days(old, cuts).items():
        v, n = [a / b for a, b in by.values()], sum(b for _, b in by.values())
        if len(v) < MIN_DAYS or n < MIN_TRADES:
            continue
        m, sd = statistics.fmean(v), statistics.stdev(v)
        found.append({"group": g, "r": m, "score": m / (sd / math.sqrt(len(v))) if sd else 0.0, "n": n, "days": len(v)})
    if not found:
        raise Err("no group is big enough to judge")
    found.sort(key=lambda x: -x["score"])
    best = found[0]
    by = group_days(new, cuts).get(best["group"], {})
    v = [a / b for a, b in by.values()]
    final = {"days": len(v), "n": sum(b for _, b in by.values())}
    if v:
        final["r"] = statistics.fmean(v)
        if len(v) >= 12:
            half = t_crit(0.025, len(v) - 1) * statistics.stdev(v) / math.sqrt(len(v))
            final["range"] = (final["r"] - half, final["r"] + half)
    final["all"] = statistics.fmean(by_day(new, lambda x: x["r"]))
    return {"old": (days[0], days[-HOLDOUT - 1]), "new": (first, days[-1]), "cuts": cuts, "found": found, "final": final,
            "all": statistics.fmean(by_day(old, lambda x: x["r"])), "passed": final.get("range", (-1,))[0] > 0}


def group_name(g):
    return " + ".join("%s %s" % (n, FEATURES[n][1][i]) for n, i in g)


def study_text(z):
    f, out = z["final"], []
    single = {x["group"][0]: x for x in z["found"] if len(x["group"]) == 1}
    out.append("WHAT SEPARATES WINNERS? Average R after charges. All figures are per trade, each day counted once.")
    out.append("\n1. Search, older days only (%s to %s). Every breakout: %+.2fR" % (z["old"] + (z["all"],)))
    for n, (what, names) in FEATURES.items():
        if n in z["cuts"]:
            out.append("   %-7s %s   (%s)" % (n, "  ".join("%s %s" % (names[i], "%+.2f" % single[n, i]["r"] if (n, i) in single
                       else "n/a") for i in range(3)), what))
    up = sum(x["r"] > 0 for x in z["found"])
    out.append("   %d groups and pairs tried, %d made money on these days. Steadiest:" % (len(z["found"]), up))
    for x in z["found"][:5]:
        out.append("   %+.2fR  %s  (%d trades, %d days)" % (x["r"], group_name(x["group"]), x["n"], x["days"]))
    best = z["found"][0]["group"]
    out.append("\n2. One final test of the steadiest, newest days (%s to %s): %s" % (z["new"] + (group_name(best),)))
    for n, i in best:
        lo, hi = z["cuts"][n]
        g = lambda v: clock(bar_end(int(v))) if n == "time" else "%.2f" % v
        out.append("   %s %s means %s" % (n, FEATURES[n][1][i], ("up to " + g(lo), "%s to %s" % (g(lo), g(hi)), "above " + g(hi))[i]))
    if "r" in f:
        out.append("   %+.2fR a trade over %d trades on %d days, %s. Every breakout: %+.2fR" % (f["r"], f["n"], f["days"],
                   "likely range %+.2fR to %+.2fR" % tuple(f["range"]) if "range" in f else "too few days for a range", f["all"]))
    if z["passed"]:
        out.append("\nVERDICT: PROMISING. It also made money on days it had not seen. Try it on paper: this is %d days, not proof." % f["days"])
    elif f.get("r", -1) > 0:
        out.append("\nVERDICT: NOT PROVEN. It was above zero on the new days, but luck could explain that.")
    else:
        out.append("\nVERDICT: NO EDGE FOUND. The best idea from the older days did not make money on the new ones.")
    out.append("The newest days are now used up: testing other groups on them would be picking by luck. " + NOTE)
    return "\n".join(out)


def cmd_study(a, now):
    c, path = config(a), os.path.join(a.dir, "study.json")
    cap, syms, saved = a.max_price or c["budget"], pick_symbols(a), load(path)
    bars, failed = past_bars(syms, a, now)
    if not bars or len(failed) > len(syms) / 20:
        raise Err("prices are missing for %d of %d stocks: run it again in a few minutes" % (len(failed), len(syms)))
    if saved:
        fresh = len({d for v in bars.values() for d in v if d > saved["last"]})
        if fresh < HOLDOUT:
            print(saved["text"])
            print("\nThis is the saved result. A new study needs %d sessions nobody has looked at; there are %d." % (HOLDOUT, fresh))
            return 0 if saved["passed"] else 1
    if a.offline:
        daily = {s: [(d, unpack(x)[max(unpack(x))]["c"]) for d, x in sorted(v.items())] for s, v in bars.items()}
    else:
        daily = {s: daily_closes(x, now) for s, x in spark(list(bars), "1y", "1d").items()}
        if len(daily) < 0.95 * len(bars):
            raise Err("daily prices came back for only %d of %d stocks: run it again in a few minutes" % (len(daily), len(bars)))
    z = study(add_features(backtest(bars, c, cap)[0], bars, daily))
    text = study_text(z)
    save(path, {"made": now.strftime("%Y-%m-%d %H:%M"), "last": z["new"][1], "passed": z["passed"], "text": text, "detail": z})
    print(text)
    return 0 if z["passed"] else 1


# ------------------------------------------------------------------ the daily setups over years

SETUPS = ("breakout_20d", "bull_flag", "reclaim_ma20", "oversold", "oversold_bounce")
HOLDS = (5, 10, 20)   # sessions, counting the day of purchase
FINAL_YEARS = 3       # newest years, kept out of the search and used once
JUMP = 0.30           # an overnight move this big is nearly always a demerger or a data error


def setups_by_day(c):
    """find_setups for every day at once: [tags] per close, None before there are 30."""
    out, ag, al, r = [], 0.0, 0.0, None
    for i, last in enumerate(c):
        rp = r
        if i:
            g, lo = max(0.0, last - c[i - 1]), max(0.0, c[i - 1] - last)
            if i <= 14:
                ag, al = ag + g / 14, al + lo / 14
            else:
                ag, al = (ag * 13 + g) / 14, (al * 13 + lo) / 14
            if i >= 14:
                r = 100 - 100 / (1 + ag / al) if al else 100.0
        if i < 29:
            out.append(None)
            continue
        before, tags = c[i - 20:i], []
        if last > max(before):
            tags.append("breakout_20d")
        if c[i - 5] / c[i - 15] - 1 > 0.10:
            w = c[i - 4:i + 1]
            if (max(w) - min(w)) / last < 0.05:
                tags.append("bull_flag")
        s = sum(before)
        if c[i - 1] < s / 20 and last > (s - before[0] + last) / 20:
            tags.append("reclaim_ma20")
        if r < 30:
            tags.append("oversold")
        if rp is not None and rp < 30 and last > c[i - 1]:
            tags.append("oversold_bounce")
        out.append(tags)
    return out


def swing_exits(rows, j, stop, target, holds=HOLDS):
    """Buy at the open of day j. For each holding limit: (result, exit price). The stop comes before
    the target inside a day, a gap through the stop fills at the open, and nothing fills on a day
    locked at one price."""
    done, out = None, []
    for n in range(1, holds[-1] + 1):
        _, o, h, l, c, _ = rows[j + n - 1]
        if done is None and h > l:
            if l <= stop:
                done = ("stop", min(stop, o))
            elif h >= target:
                done = ("target", target)
        if n in holds:
            out.append(done or ("time", c))
    return out


def swing_stock(job):
    """One stock: what every tradable day returned, and the days a setup fired. Signals use the
    close; the buy is at the next open, with a stop 2 ATR below and a target 4 ATR above."""
    rows, c, holds = (tuple(job) + (HOLDS,))[:3]
    closes, last = [x[4] for x in rows], holds[-1]
    tags, tr, bad = setups_by_day(closes), [0.0], [0]
    for p, x in zip(rows, rows[1:]):
        tr.append(max(x[2], p[4]) - min(x[3], p[4]))
        far = (dt.date.fromisoformat(x[0]) - dt.date.fromisoformat(p[0])).days > 10
        bad.append(bad[-1] + (far or abs(x[1] / p[4] - 1) > JUMP))
    base, trades, dropped, slip = {}, [], 0, c["slippage_pct"] / 100
    for i in range(29, len(rows) - last):
        j = i + 1
        o = rows[j][1]
        if closes[i] * rows[i][5] < c["min_turnover"] or o * (1 + slip) > c["budget"] or rows[j][2] == rows[j][3]:
            continue
        if bad[j + last - 1] > bad[i - 20]:
            dropped += 1
            continue
        atr = sum(tr[i - 13:i + 1]) / 14
        stop, target = o - 2 * atr, o + 4 * atr
        if not 0 < stop < o:
            continue
        buy, res = o * (1 + slip), []
        qty = int(c["budget"] // buy)
        for how, px in swing_exits(rows, j, stop, target, holds):
            sell = px if how == "target" else px * (1 - slip)
            net = (qty * (sell - buy) - delivery_charges(qty * buy, qty * sell)) / (qty * buy)
            res.append((100 * net, 100 * (px / o - 1), how))
        d = rows[j][0]
        b = base.setdefault(d, [0] + [0.0] * len(holds))
        b[0] += 1
        for n, x in enumerate(res):
            b[n + 1] += x[0]
        if tags[i]:
            trades.append((d, tags[i], res))
    return base, trades, dropped


def swing_run(jobs):
    """Every stock, several at a time. -> ({date: average of every tradable stock}, trades, dropped)"""
    base, trades, dropped = {}, [], 0
    if len(jobs) < 20:
        parts = map(swing_stock, jobs)
    else:
        ex = ProcessPoolExecutor(min(6, os.cpu_count() or 1))
        parts = ex.map(swing_stock, jobs, chunksize=10)
    for b, tr, n in parts:
        for d, v in b.items():
            w = base.setdefault(d, [0.0] * len(v))
            for i, x in enumerate(v):
                w[i] += x
        trades += tr
        dropped += n
    return {d: [v[0]] + [x / v[0] for x in v[1:]] for d, v in base.items()}, trades, dropped


def months(rows):
    """[(date, value)] -> each month's average: trades in one month move together."""
    out = {}
    for d, v in rows:
        out.setdefault(d[:7], []).append(v)
    return [statistics.fmean(v) for _, v in sorted(out.items())]


def t_score(v):
    sd = statistics.stdev(v) if len(v) > 1 else 0
    return statistics.fmean(v) / (sd / math.sqrt(len(v))) if sd else 0.0


def swing_judge(base, trades):
    """Choose setup and holding limit on the older years, then look once at the newest."""
    end = dt.date.fromisoformat(max(base))
    first = (end - dt.timedelta(days=round(365.25 * FINAL_YEARS))).isoformat()
    # a trade bought just before the line would still be open after it, so those are left out
    stop = (dt.date.fromisoformat(first) - dt.timedelta(days=45)).isoformat()
    era = {"old": lambda d: d < stop, "new": lambda d: d >= first}

    def measure(setup, n, when):
        pick = [(d, r[n]) for d, tags, r in trades if setup in tags and era[when](d)]
        if not pick:
            return None
        net, gap = months([(d, r[0]) for d, r in pick]), months([(d, r[0] - base[d][n + 1]) for d, r in pick])
        return {"setup": setup, "hold": HOLDS[n], "n": len(pick), "months": len(net), "net": statistics.fmean(net),
                "gap": statistics.fmean(gap), "gross": statistics.fmean(months([(d, r[1]) for d, r in pick])),
                "score": min(t_score(net), t_score(gap)), "net_range": mean_range(net)[1], "gap_range": mean_range(gap)[1],
                "won": 100 * sum(r[0] > 0 for _, r in pick) / len(pick)}
    found = [m for s in SETUPS for n in range(len(HOLDS)) for m in [measure(s, n, "old")]
             if m and m["months"] >= 40 and m["n"] >= MIN_TRADES]
    if not found:
        raise Err("not enough history to judge any setup")
    found.sort(key=lambda m: -m["score"])
    best = found[0]
    final = measure(best["setup"], HOLDS.index(best["hold"]), "new")
    avg = {w: [statistics.fmean(months([(d, v[n + 1]) for d, v in base.items() if era[w](d)])) for n in range(len(HOLDS))]
           for w in era}
    passed = bool(final and final["net_range"] and final["net_range"][0] > 0 and final["gap_range"][0] > 0)
    return {"old": (min(base), max(d for d in base if d < stop)), "new": (first, max(base)), "found": found, "final": final,
            "avg": avg, "passed": passed}


def swing_text(z, c, stocks, dropped):
    f, by, out = z["final"], {(m["setup"], m["hold"]): m for m in z["found"]}, []
    out.append("THE DAILY SETUPS OVER YEARS: buy at the next open, stop 2 ATR below, target 4 ATR above, out after 5, 10 or 20 sessions.")
    out.append("%d stocks. Results are %% of the money in the trade, after delivery charges on %s. Each month counts once." % (stocks, rs(c["budget"])))
    out.append("\n1. Search, older years only (%s to %s), by longest hold. In brackets: against the average stock bought the same day." % z["old"])
    out.append("   %-16s %s" % ("", "".join("%22s" % ("%d sessions" % h) for h in HOLDS)))
    for s in SETUPS:
        out.append("   %-16s %s" % (s, "".join("%22s" % ("%+.2f%% (%+.2f%%)" % (by[s, h]["net"], by[s, h]["gap"]) if (s, h) in by
                                                        else "too few") for h in HOLDS)))
    out.append("   %-16s %s" % ("average stock", "".join("%22s" % ("%+.2f%%          " % v) for v in z["avg"]["old"])))
    b = z["found"][0]
    out.append("\n2. One final test of the steadiest, newest %d years (%s to %s): %s, up to %d sessions" % (
        (FINAL_YEARS,) + z["new"] + (b["setup"], b["hold"])))
    if f:
        r = lambda x: "likely range %+.2f%% to %+.2f%%" % tuple(x) if x else "too few months for a range"
        out.append("   %+.2f%% a trade after charges, %s (%d trades, %d months, %.0f%% made money)" % (
            f["net"], r(f["net_range"]), f["n"], f["months"], f["won"]))
        out.append("   %+.2f%% before charges. Against the average stock bought the same day: %+.2f%%, %s" % (f["gross"], f["gap"], r(f["gap_range"])))
    if z["passed"]:
        out.append("\nVERDICT: PROMISING. It made money after charges and beat the average stock in years it had not seen. Try it on paper.")
    elif f and f["net"] > 0 and f["gap"] > 0:
        out.append("\nVERDICT: NOT PROVEN. Ahead on both counts in the new years, but luck could explain it.")
    elif f and f["net"] > 0:
        out.append("\nVERDICT: NO EDGE FOUND. It made money only because stocks rose: the average stock did as well or better.")
    else:
        out.append("\nVERDICT: NO EDGE FOUND. The best setup from the older years did not make money in the new ones.")
    out.append("Companies that were delisted or moved out of the EQ series are missing, which flatters every number here.")
    out.append("%d stock-days were left out around demergers, long halts and data errors. The newest years are now used up. %s" % (dropped, NOTE))
    return "\n".join(out)


def past_days(syms, a, now, span="10y"):
    """{symbol: [(date, open, high, low, close, volume)]}, and the symbols that failed.
    Kept for the day, so a broken download resumes."""
    done = mins_of(now) >= CLOSE + 15
    upto = (now.date() if done else now.date() - dt.timedelta(days=1)).isoformat()
    ten = os.path.join(a.dir, "years", upto)
    keep = ten if span == "10y" else os.path.join(a.dir, "recent", upto)
    os.makedirs(keep, exist_ok=True)

    def one(s):
        p = os.path.join(keep, s + ".json")
        try:
            rows = load(p) or load(os.path.join(ten, s + ".json"))
        except Err:
            rows = None
        if rows is None:
            try:
                res = (yahoo("/v8/finance/chart/%s.NS?range=%s&interval=1d" % (urllib.parse.quote(s, safe=""), span))["chart"]["result"] or [None])[0]
                q = res["indicators"]["quote"][0]
                rows = {}
                for x in zip(res.get("timestamp") or [], q["open"], q["high"], q["low"], q["close"], q["volume"]):
                    d = dt.datetime.fromtimestamp(x[0], IST).date().isoformat()
                    if None not in x[1:5] and min(x[1:5]) > 0 and d <= upto:
                        rows[d] = [round(y, 4) for y in x[1:5]] + [x[5] or 0]
                rows = [[d] + v for d, v in sorted(rows.items())]
                save(p, rows)
            except (Err, KeyError, TypeError):
                return s, None
        return s, rows
    with ThreadPoolExecutor(8) as ex:
        got = dict(ex.map(one, syms))
    return {s: v for s, v in got.items() if v}, sorted(s for s, v in got.items() if v is None)


def cmd_swing(a, now):
    c, path = config(a), os.path.join(a.dir, "swing.json")
    z = load(path)
    if z:
        print(z["text"] + "\n\nThis is the saved result. The newest years have been used, so it does not run again.")
        return 0 if z["passed"] else 1
    if a.offline:
        raise Err("swing needs live downloads")
    syms = [symbol(s) for s in re.split(r"[,\s]+", a.symbols) if s] if a.symbols else sorted(universe(a)["names"])
    data, failed = past_days(syms, a, now)
    if len(failed) > len(syms) / 20:
        raise Err("prices are missing for %d of %d stocks: run it again to fetch the rest" % (len(failed), len(syms)))
    print("Prices for %d of %d stocks%s." % (len(data), len(syms), "; none for " + ", ".join(failed[:8]) if failed else ""))
    if a.fetch_only:
        return 0
    base, trades, dropped = swing_run([(v, c) for _, v in sorted(data.items())])
    if not base:
        raise Err("no tradable days in this data")
    z = swing_judge(base, trades)
    text = swing_text(z, c, len(data), dropped)
    save(path, {"made": now.strftime("%Y-%m-%d %H:%M"), "passed": z["passed"], "text": text, "detail": z})
    print(text)
    return 0 if z["passed"] else 1


# ------------------------------------------------------------------ one fixed rule, followed forward

TRACK = {"setup": "oversold", "hold": 10}   # the one rule swing chose; changing it starts a new record
TRACK_CHECKS = (12, 24, 36, 48, 60)         # full months, judged at these points and never in between


def track_stock(job):
    """One stock from the day tracking began. -> (daily averages to add up, [signal])"""
    sym, rows, c, start, latest = job
    hold = TRACK["hold"]
    base, trades, _ = swing_stock((rows, c, (hold,)))
    done = {d: res[0] for d, tags, res in trades if TRACK["setup"] in tags}
    tags, out = setups_by_day([x[4] for x in rows]), []
    for i in range(29, len(rows)):
        j, x = i + 1, rows[i]
        if TRACK["setup"] not in tags[i] or x[4] * x[5] < c["min_turnover"]:
            continue
        s = {"symbol": sym, "signal": x[0]}
        if j == len(rows):
            if x[0] != latest:
                continue   # halted: it has no next open yet
            s["state"] = "to buy"
        else:
            e = rows[j]
            if e[0] <= start:
                continue
            s["entry"] = e[0]
            if e[0] in done:
                s.update(state="graded", net=round(done[e[0]][0], 3), how=done[e[0]][2])
            elif e[1] * (1 + c["slippage_pct"] / 100) > c["budget"] or e[2] == e[3]:
                s["state"] = "no buy"
            elif j + hold > len(rows):
                s["state"] = "open"
            else:
                s["state"] = "left out"   # a demerger, a long halt or a data error: see swing_stock
        out.append(s)
    return {d: v for d, v in base.items() if d > start}, out


def track_merge(doc, parts, latest):
    """Add a run to the record. What was graded stays as it was, and every signal stays listed."""
    sig, base = doc["signals"], {}
    for b, found in parts:
        for d, v in b.items():
            w = base.setdefault(d, [0, 0.0])
            w[0] += v[0]
            w[1] += v[1]
        for s in found:
            old = sig.get("%s %s" % (s["symbol"], s["signal"]))
            if not old or old["state"] in ("to buy", "open", "no data"):
                sig["%s %s" % (s["symbol"], s["signal"])] = s
    for d, (n, total) in base.items():
        doc["average"].setdefault(d, round(total / n, 4))
    limit = (dt.date.fromisoformat(latest) - dt.timedelta(days=45)).isoformat()
    for s in sig.values():
        if s["state"] in ("to buy", "open") and s["signal"] < limit:
            s["state"] = "no data"   # it stopped trading or Yahoo dropped it: never quietly forgotten
    doc["last"] = latest
    return doc


def track_judge(doc):
    """Full months only, and a verdict only at the fixed checkpoints."""
    sig, last = list(doc["signals"].values()), doc["last"]
    count = {k: sum(s["state"] == k for s in sig) for k in ("graded", "open", "to buy", "no buy", "left out", "no data")}
    graded = [s for s in sig if s["state"] == "graded" and s["entry"] in doc["average"]]
    # a month is full once its last possible trade has been graded
    full = (dt.date.fromisoformat(last) - dt.timedelta(days=20)).isoformat()[:7]
    use = sorted((s["entry"], s["net"], s["net"] - doc["average"][s["entry"]]) for s in graded if s["entry"][:7] < full)
    net, gap = months([(d, x) for d, x, _ in use]), months([(d, y) for d, _, y in use])
    z = {"count": count, "months": len(net), "state": "TOO EARLY"}
    if graded:
        z.update(net=statistics.fmean(s["net"] for s in graded), won=100 * sum(s["net"] > 0 for s in graded) / len(graded),
                 gap=statistics.fmean(s["net"] - doc["average"][s["entry"]] for s in graded))
    at = max([n for n in TRACK_CHECKS if n <= len(net)], default=None)
    if at:
        def rng(v):
            half = t_crit(0.025, len(v) - 1) * statistics.stdev(v) / math.sqrt(len(v))
            return statistics.fmean(v) - half, statistics.fmean(v) + half
        a, b = rng(net[:at]), rng(gap[:at])
        lost = count["left out"] + count["no data"]
        z.update(at=at, net_range=a, gap_range=b)
        if a[1] < 0 or b[1] < 0:
            z["state"] = "FAILED"
        elif a[0] > 0 and b[0] > 0:
            z["state"] = "PASSED" if lost <= 0.02 * len(sig) else "TOO MANY GAPS"
        else:
            z["state"] = "NOT PROVEN"
    return z


def track_text(doc, z):
    n, out = z["count"], []
    out.append("PAPER TRACKER: \"oversold\" stocks, bought at the next open, stop 2 ATR, target 4 ATR, out after %d sessions." % TRACK["hold"])
    out.append("Every signal on every tradable stock since %s, prices through %s. Nothing is bought." % (doc["start"], doc["last"]))
    out.append("\n  waiting for the next open %d, open %d, graded %d" % (n["to buy"], n["open"], n["graded"]))
    out.append("  could not be bought %d, left out (demerger, halt, bad data) %d, prices gone %d" % (n["no buy"], n["left out"], n["no data"]))
    if "net" in z:
        out.append("  so far: %+.2f%% a trade after charges, %.0f%% made money, %+.2f%% against the average stock bought the same day" % (
            z["net"], z["won"], z["gap"]))
    nxt = next((c for c in TRACK_CHECKS if c > z["months"]), None)
    more = " Next check at %d full months; there are %d." % (nxt, z["months"]) if nxt else ""
    if "at" in z:
        out.append("  at %d months: likely range %+.2f%% to %+.2f%%, and %+.2f%% to %+.2f%% against the average stock" % (
            (z["at"],) + z["net_range"] + z["gap_range"]))
    out.append("\nVERDICT: " + {
        "TOO EARLY": "TOO EARLY to judge.", "NOT PROVEN": "NOT PROVEN. Luck could still explain it.",
        "FAILED": "FAILED. It did worse than zero or the average stock by more than bad luck explains.",
        "PASSED": "PASSED on prices nobody had seen. That is evidence, not a promise, and single trades still vary widely.",
        "TOO MANY GAPS": "NOT PROVEN. It looks good, but too many signals have no result: look those up first."}[z["state"]] + more)
    out.append("If it is as good as in the last three years, it has about a 5% chance of passing at 12 months, 34% at 36 and 61% by 60.")
    return "\n".join(out)


def cmd_track(a, now):
    path = os.path.join(a.dir, "track.json")
    c, doc = config(a), load(path)
    if a.status:
        if not doc:
            raise Err("tracking has not started: run track first")
        print(track_text(doc, track_judge(doc)))
        return 0
    if not is_live(a):
        raise Err("track records live prices only")
    keys = ("budget", "min_turnover", "slippage_pct")
    if not doc:
        doc = {"start": now.date().isoformat(), "last": "", "rule": dict(TRACK, **{k: c[k] for k in keys}),
               "symbols": [], "signals": {}, "average": {}}
    c = dict(c, **{k: doc["rule"][k] for k in keys})   # fixed on day one, whatever config.json says later
    if {k: doc["rule"][k] for k in TRACK} != TRACK:
        raise Err("track.json follows a different rule")
    # a stock that leaves NSE's list stays on ours: dropping it would hide the failures
    syms = sorted(set(doc["symbols"]) | set(universe(a, refresh=True)["names"]))
    data, failed = past_days(syms, a, now, "1y")
    if len(failed) > len(syms) / 20:
        raise Err("prices are missing for %d of %d stocks: run it again to fetch the rest" % (len(failed), len(syms)))
    ends = {}
    for v in data.values():
        ends[v[-1][0]] = ends.get(v[-1][0], 0) + 1
    latest = max(ends, key=ends.get)
    if latest < doc["last"]:
        raise Err("Yahoo's prices are older than the last run: try again later")
    jobs = [(s, v, c, doc["start"], latest) for s, v in sorted(data.items())]
    if len(jobs) < 20:
        parts = list(map(track_stock, jobs))
    else:
        with ProcessPoolExecutor(min(6, os.cpu_count() or 1)) as ex:
            parts = list(ex.map(track_stock, jobs, chunksize=20))
    before = len(doc["signals"])
    doc["symbols"] = syms
    track_merge(doc, parts, latest)
    save(path, doc)
    root = os.path.join(a.dir, "recent")   # this command's own downloads: keep only the newest
    for old in sorted(x for x in os.listdir(root) if re.fullmatch(r"\d{4}-\d\d-\d\d", x))[:-1]:
        shutil.rmtree(os.path.join(root, old))
    print("%d new signal(s)." % (len(doc["signals"]) - before))
    print(track_text(doc, track_judge(doc)))
    print(NOTE)
    return 0


def parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dir", default="trader-india", help="folder for its files")
    common.add_argument("--now", help='pin the clock, India time: "2027-01-04 10:15"')
    common.add_argument("--offline", help="folder of saved Yahoo charts, SYMBOL.json or .json.gz")
    ap = argparse.ArgumentParser(description="Intraday planning for NSE stocks. Cannot place orders.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, text):
        q = sub.add_parser(name, parents=[common], help=text)
        q.set_defaults(fn=fn)
        return q
    add("clock", cmd_clock, "is NSE open")
    add("universe", cmd_universe, "refresh NSE's stock list")
    for name, fn, text in (("daily", cmd_daily, "scan daily charts"), ("orb", cmd_orb, "opening-range breakouts today")):
        q = add(name, fn, text)
        q.add_argument("--symbols")
        q.add_argument("--all", action="store_true", help="every EQ stock, not only the Nifty 500")
        q.add_argument("--max-price", type=float, help="default: your budget")
        q.add_argument("--show", type=int, default=8)
        if name == "orb":
            q.add_argument("--watchlist", action="store_true")
            q.add_argument("--max-confirm", type=int, default=200)
    q = add("news", cmd_news, "headlines")
    q.add_argument("tickers", nargs="+")
    q.add_argument("--days", type=int, default=7)
    q.add_argument("--show", type=int, default=8)
    q = add("entry", cmd_entry, "has it broken out")
    q.add_argument("symbol")
    q.add_argument("--level", type=float)
    q = add("plan", cmd_plan, "stop and target")
    q.add_argument("--stop", default="or-mid")
    q.add_argument("--target", default="2R")
    q.add_argument("--symbol")
    q.add_argument("--entry", type=float)
    q = add("replay", cmd_replay, "simulate the plan")
    q.add_argument("--replays", type=int, default=10000)
    q.add_argument("--seed", type=int, default=19)
    add("size", cmd_size, "how many shares")
    add("ticket", cmd_ticket, "limit check and broker instructions")
    add("watch", cmd_watch, "check the open trade once")
    add("grade", cmd_grade, "after the close: grade every signal and trade")
    q = add("backtest", cmd_backtest, "test the breakout rule on the last 60 days")
    q.add_argument("--symbols")
    q.add_argument("--all", action="store_true", help="every EQ stock, not only the Nifty 500")
    q.add_argument("--max-price", type=float, help="default: your budget")
    q.add_argument("--seed", type=int, default=19, help="picks the random comparison stocks")
    q = add("study", cmd_study, "which breakouts did better, checked once on unseen days")
    q.add_argument("--symbols")
    q.add_argument("--all", action="store_true", help="every EQ stock, not only the Nifty 500")
    q.add_argument("--max-price", type=float, help="default: your budget")
    q = add("swing", cmd_swing, "the daily setups over 10 years, checked once on unseen years")
    q.add_argument("--symbols", help="default: every EQ stock")
    q.add_argument("--fetch-only", action="store_true", help="download the prices and stop")
    q = add("track", cmd_track, "follow every oversold signal forward on paper: run weekly")
    q.add_argument("--status", action="store_true", help="show the record without downloading")
    add("gate", cmd_gate, "has the method earned real money yet")
    q = add("log", cmd_log, "record a fill, or list them")
    q.add_argument("side", nargs="?", choices=("buy", "sell"))
    q.add_argument("symbol", nargs="?")
    q.add_argument("--qty", type=int)
    q.add_argument("--price", type=float)
    return ap


def main(argv=None):
    a = parser().parse_args(argv)
    try:
        return a.fn(a, parse_now(a.now))
    except Err as e:
        print("india.py: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
