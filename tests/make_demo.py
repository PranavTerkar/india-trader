"""Writes tests/charts/DEMO.json.gz: made-up prices in Yahoo's chart format. No market data.
60 weekday sessions to 2027-01-01. Before 2026-12-07 the 15:15 to 15:30 bars are missing,
as they are for F&O stocks. The last day breaks out of its opening range at 09:55."""
import datetime as dt, gzip, json, os, random

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
rng = random.Random(7)
days, d = [], dt.date(2027, 1, 1)
while len(days) < 60:
    if d.weekday() < 5:
        days.append(d)
    d -= dt.timedelta(days=1)
# (open, high, low, close) for 09:15 to 09:50 on the last day
SCRIPT = [(1222, 1226, 1221, 1224), (1224, 1225, 1220.2, 1221), (1221, 1224, 1220.5, 1223), (1223, 1225.5, 1222, 1225),
          (1225, 1226.8, 1223.5, 1224), (1224, 1225.8, 1223.6, 1225.2), (1225.2, 1226.4, 1224, 1225.5), (1225.5, 1230, 1225, 1229.7)]
ts, cols, p = [], {k: [] for k in ("open", "high", "low", "close", "volume")}, 1200.0
for day in reversed(days):
    start = dt.datetime.combine(day, dt.time(9, 15), IST)
    for i in range(75):
        if day < dt.date(2026, 12, 7) and i >= 72:
            continue
        if day == days[0] and i < len(SCRIPT):
            o, h, l, c = SCRIPT[i]
        else:
            o = p
            c = o * (1 + rng.gauss((1215 - o) / 1215 * 0.01, 0.0015))
            h, l = max(o, c) * (1 + abs(rng.gauss(0, 0.0006))), min(o, c) * (1 - abs(rng.gauss(0, 0.0006)))
        p = c
        ts.append(int(start.timestamp()) + 300 * i)
        for k, v in zip(cols, (round(o, 2), round(h, 2), round(l, 2), round(c, 2), rng.randint(20000, 300000))):
            cols[k].append(v)
end = dt.datetime.combine(days[0], dt.time(15, 39, 30), IST)
doc = {"chart": {"result": [{"meta": {"currency": "INR", "symbol": "DEMO.NS", "regularMarketTime": int(end.timestamp()),
       "regularMarketPrice": cols["close"][-1]}, "timestamp": ts, "indicators": {"quote": [cols]}}], "error": None}}
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "charts", "DEMO.json.gz")
with open(out, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as fh:
    fh.write(json.dumps(doc).encode())
