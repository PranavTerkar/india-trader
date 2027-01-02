# india-trader

A Claude skill for planning intraday trades on India's NSE, in rupees. It scans, plans,
sizes and checks a trade, then **keeps real-money mode locked until your own paper results
show the method works after charges.**

It has no broker connection and cannot place an order.

## Prove it first

Most trading tools help you take the next trade. This one also asks whether you should be
trading at all.

- **Every signal is recorded**, including the ones you skip, each time you run a live scan.
- **Exits are graded from market prices**, after charges and slippage. Typed-in sell prices are
  ignored. Trades logged late, or at prices that were not trading, do not count.
- **Your picks are compared** with every signal and with random picks from the same days.
- **Real-money tickets stay blocked** until the method passes at a fixed checkpoint (30, 50, 75,
  100, 150... trades). They lock again if the latest 30 trades stop averaging above zero. Trying
  more methods raises the bar for each.

How often simulated methods pass within 300 trades (1,500 runs each, R = amount at risk):

| true average per trade, after charges | pass |
| --- | --- |
| -0.1R | 1% |
| 0 | 7% |
| +0.1R | 39% |
| +0.2R | 87% |
| +0.3R | 99% (about 1 in 5 pass at 30 trades) |

Passing means luck is an unlikely explanation. It does not mean the next trades will win. The
gate controls only this tool: it cannot see trades you do not log, or stop you at your broker.

## What the past shows

On 2 January 2027, `backtest` ran the standard plan on all 14,223 Nifty 500 breakouts priced up
to Rs 4,600 in the 60 sessions to 1 January 2027. **It lost money:**

| | average per trade |
| --- | --- |
| before charges | -0.07R |
| after charges and slippage | -0.32R (likely range -0.38R to -0.25R) |
| random stocks without a breakout, same minutes | -0.35R |

`study` then tried 172 groups and pairs (volume, gap, time, market direction, RSI, stop distance,
trend) on the older 40 sessions. None made money. The best, low RSI with heavy volume, averaged
-0.06R there and -0.33R on the newest 20 sessions.

`swing` tested the five daily setups as overnight trades on 2,473 stocks over 10 years. In the
older years, 20-day breakouts did worst: -1.3% to -1.5% a trade after charges. The steadiest was
"oversold", held up to 10 sessions. On the newest three years, used once, it averaged **+0.99%
after charges (likely range -0.21% to +2.19%)**, and +0.45% against the average stock bought the
same day (+0.07% to +0.83%). That is **not proven**. Stocks that were delisted or moved out of
normal trading are missing, which probably flatters it most, since those often looked oversold first.

So `track` follows that one rule forward, on prices nobody has seen, and keeps stocks that later
fail. It takes patience: in simulations, a rule as good as the last three years passes 5% of the
time at 12 months, 34% by 36 and 61% by 60. One with no edge passes about 1% by 60.

The intraday test covers one short period, but it is a reason to stay on paper. Run `backtest` for current numbers.

## Install

Written for Python 3.8 or newer, and tested on macOS with Python 3.14. Nothing to pip install,
no API keys.

```bash
git clone https://github.com/PranavTerkar/india-trader.git ~/.claude/skills/india-trader
```

Then ask Claude things like "is NSE open", "scan the Indian market", "check Reliance for a
breakout", "grade today's trades" or "am I ready for real money". Or run it directly:

```bash
python3 ~/.claude/skills/india-trader/india.py daily
```

## What it does

| command | job |
| --- | --- |
| `clock` | NSE hours and 2027 holidays |
| `daily`, `orb` | scan the Nifty 500 for daily setups, or today's opening-range breakouts |
| `news` | recent headlines that name the company |
| `entry`, `plan` | wait for a 5-minute close above the range, then set the stop and target |
| `replay` | 10,000 simulated sessions, plus what the rule did on the last 60 days |
| `size`, `ticket` | whole shares inside your limits, charges included, then PASS or BLOCKED |
| `log`, `watch` | record fills, check the open trade |
| `backtest` | test the breakout rule on the last 60 days, after charges, against random stocks |
| `study` | find which breakouts did better on older days, then test the best once on unseen days |
| `swing` | test the daily setups as 5 to 20 day trades over 10 years, then the best once on unseen years |
| `track` | follow every "oversold" signal forward on paper, with the rule fixed in advance |
| `grade`, `gate` | grade the day, and see whether real money is unlocked |

Your settings and records stay on your computer in `trader-india/`. Start from
`config.example.json`. Its limits are small on purpose: Rs 4,600 a day, Rs 460 at risk.

## Limits

- Prices come from Yahoo Finance's unofficial endpoint. They can lag, be wrong or stop working.
  Your broker's live price decides. Headlines come from Google News' feed, for personal use.
- A stop may not fill at its price, or at all if the stock is locked at its lower circuit.
- Holidays cover 2027 only (NSE circular CMTR/78111). It refuses to run in other years until
  the list is updated.
- Charges use Zerodha's published rates, read on 1 January 2027. Other brokers differ.
- New: it has been tested on saved and recent data, not yet through live sessions.

## Tests

```bash
python3 -m unittest discover -s tests
```

They run offline on made-up prices (`tests/make_demo.py`).

## Credit and licence

The setup rules and replay method are adapted from
[day-trader-skill](https://github.com/Jakeschincariol/day-trader-skill) by Jake Schincariol.
MIT licence, see [LICENSE](LICENSE). Built with Claude Code. Not affiliated with NSE, Zerodha,
Yahoo, Google or Anthropic.

**Not financial advice.** This is software that reads public data and does arithmetic. Most
people who trade intraday lose money.
