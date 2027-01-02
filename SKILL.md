---
name: india-trader
description: >-
  Intraday trading helper for the INDIAN stock market (NSE, rupees, India time).
  Scans NSE stocks for breakouts, bull flags and oversold bounces, gets Indian
  news, times an opening-range entry, sets the stop and target, replays the trade
  10,000 times, sizes it to a rupee budget and max loss, checks limits and shows
  what to enter at the broker. Grades every signal, taken or skipped, and keeps
  real-money mode locked until paper results prove the method. Cannot place orders. Use whenever the user mentions
  the Indian market, NSE, Nifty, rupees, Zerodha, Groww, Upstox, MIS or an Indian
  stock such as Reliance, TCS, Infosys or Tata, e.g. "scan the Indian market",
  "Indian stocks under 500 rupees", "check Reliance for a breakout", "is NSE open", "grade today's trades", "am I ready for real money".
  For US stocks use the trader-* skills instead.
argument-hint: "[clock | daily | orb | news SYMBOL | entry SYMBOL | plan | replay | size | ticket | watch | log | grade | gate | backtest | study | swing | track]"
---

# india-trader

NSE cash-market stocks only: long only, whole shares, bought and sold the same day.
All prices are rupees and all times are India time (IST).

Run from the user's project folder. Files go in `trader-india/`.

```bash
python3 "${CLAUDE_SKILL_DIR}/india.py" clock                   # open or closed, next open
python3 "${CLAUDE_SKILL_DIR}/india.py" daily                   # after 15:45 or before the open
python3 "${CLAUDE_SKILL_DIR}/india.py" orb                     # from 09:35: breakouts today
python3 "${CLAUDE_SKILL_DIR}/india.py" orb --watchlist         # only the daily scan's hits
python3 "${CLAUDE_SKILL_DIR}/india.py" news RELIANCE TCS
python3 "${CLAUDE_SKILL_DIR}/india.py" entry RELIANCE          # waiting / triggered / expired
python3 "${CLAUDE_SKILL_DIR}/india.py" plan --stop or-mid --target 2R
python3 "${CLAUDE_SKILL_DIR}/india.py" replay                  # the odds
python3 "${CLAUDE_SKILL_DIR}/india.py" size
python3 "${CLAUDE_SKILL_DIR}/india.py" ticket                  # PASS or BLOCKED, then broker steps
python3 "${CLAUDE_SKILL_DIR}/india.py" log buy RELIANCE --qty 3 --price 1230.70
python3 "${CLAUDE_SKILL_DIR}/india.py" watch                   # one check of the open trade
python3 "${CLAUDE_SKILL_DIR}/india.py" grade                   # after 15:45: grade the day
python3 "${CLAUDE_SKILL_DIR}/india.py" gate                    # locked or unlocked, and why
python3 "${CLAUDE_SKILL_DIR}/india.py" backtest                # the rule on the last 60 days, 1-2 minutes
python3 "${CLAUDE_SKILL_DIR}/india.py" study                   # which breakouts did better, tested once
python3 "${CLAUDE_SKILL_DIR}/india.py" swing                   # daily setups over 10 years: run in background, 5-10 minutes, 300 MB
python3 "${CLAUDE_SKILL_DIR}/india.py" track                   # weekly: follow the oversold rule on paper, 5-10 minutes
python3 "${CLAUDE_SKILL_DIR}/india.py" track --status          # the record so far, no download
```

Scans cover the Nifty 500 (`--all` for every EQ stock) and skip any share that
costs more than the budget. `--now "2027-01-04 10:15"` pins the clock and
`--offline DIR` reads saved charts, for testing.

## Steps for a trade

1. `clock`, then `orb` from 09:35. The user picks the stock, never you.
2. `news SYMBOL`. Open the story before repeating a headline as fact. Say so if
   results are due today.
3. `entry SYMBOL`. Only a 5-minute bar that CLOSES above the range counts.
4. `plan`, `replay`, `size`, `ticket`, in that order. Report the replay's verdict
   plainly, including when it is break-even or leans toward the stop.
5. If `ticket` says BLOCKED, stop and give the reason. Never change a limit or the
   plan to make it pass.
6. The user places the order themselves. When they give the fill, `log` it: the
   daily limits only count what is logged.
   Log a paper buy straight away, at the live price. Late or impossible prices do not count.
7. While it is open, `watch` every few minutes (`/loop 5m`). At `flat_by` tell the
   user to cancel the stop order first and then sell.
8. After 15:45 run `grade`, then `gate`. On days without a trade too: skipped signals
   are evidence, but only if `orb` ran that day.

## Prove it first: the gate

With `"paper": false`, `ticket` blocks every trade until that method's results pass.

- **Signals.** Each live `orb` scan saves every breakout it finds. `grade` gives each one
  the standard plan (midpoint stop, 2R, out at `flat_by`), after charges and slippage.
- **Trades.** A buy counts only if it follows a plan, is logged live during the session, and
  its price really traded around then. `grade` works out the exit from market bars and
  ignores any sell price typed in.
- **The pass mark.** Checked at 30, 50, 75, 100, 150... trades, never in between. The
  average after charges must be above zero by more than luck would explain (one-sided t-test,
  2.5% at each check, split across the methods tried). In simulations up to 300 trades, a method
  averaging -0.1R passed 1% of the time, one with no edge 7%, and one averaging +0.3R 99% (23%
  by 30 trades), so a good method can take months to pass. The latest 30 must also average above
  zero, or it locks again. A method is its setup, stop rule and target rule.
- **`gate` also compares** every signal, the user's picks and random picks from the same days.

Report the gate's words as printed. Never soften "not proven", suggest switching methods to
pass, edit `log.json` or `signals.json`, or change the pass mark. If the user wants real money
while it is locked, say what the results show. The gate controls only this tool: it cannot stop
orders placed directly at the broker. Passing is evidence, not a promise.

## Test the past: `backtest`

Runs the standard plan on every breakout in the last 60 days of 5-minute bars, after charges,
and compares it with random stocks bought at the same minutes. Report the VERDICT line as
printed, including a loss. It never counts toward the gate. Do not try variations until one
looks good: any change must be chosen on older days and judged once on newer ones.

`study` searches the older 40 sessions for groups of breakouts that did better (volume, gap, time,
market, RSI, stop distance, trend, and pairs), then tests only the best one on the newest 20. The
result is saved, and it will not run again until 20 new sessions exist. Report its VERDICT as
printed. Never delete `study.json` or test other groups on the newest days to get a better answer.

`swing` tests the five `daily` setups as overnight trades: bought at the next open, stop 2 ATR,
target 4 ATR, out after 5, 10 or 20 sessions, with delivery charges and gaps through the stop. It
searches the older years, tests the best once on the newest three, and must beat both zero and the
average stock bought the same day. It runs once: never delete `swing.json` to retry. The rest of
this tool (`plan`, `ticket`, `grade`, `gate`) is intraday only and cannot track an overnight trade.

`track` follows one fixed rule forward: every oversold signal, bought at the next open, out within 10
sessions. Run it weekly in the background, after 15:45 or at a weekend; it catches up on missed days,
so an exact day does not matter, but do not leave gaps of months. It judges itself only at 12, 24,
36, 48 and 60 full months. Report the VERDICT as printed, and say a clear answer takes years. Its
signals are evidence, not stocks to buy, and it does not unlock `gate`. Never edit or delete
`track.json`, or change its rule, to get a better answer.

## Settings: `trader-india/config.json`

Start from `config.example.json`. Only the user changes a limit.

| setting | meaning |
| --- | --- |
| `budget`, `max_daily_spend` | most in one trade, and most bought in a day |
| `max_loss_per_trade`, `max_daily_loss` | loss at the stop, charges included |
| `max_trades_per_day` | new trades a day |
| `no_entries_before`, `no_entries_after`, `flat_by` | India time |
| `min_turnover` | skip stocks trading less than this many rupees a day |
| `slippage_pct` | assumed worse price on market exits, in percent |
| `paper` | false asks for real-money tickets, which stay blocked until the gate passes |

## Facts built in (checked 2027-01-01)

- Hours 09:15 to 15:30, with a closing auction 15:30 to 15:40 for F&O stocks (NSE
  CAS FAQ, 6 Nov 2026). Holidays: NSE circular CMTR/78111, 2027 only. In another year
  it refuses to run until `HOLIDAYS` is updated. Special weekend sessions and the
  Diwali Muhurat session are treated as closed.
- `flat_by` is 15:05 because brokers square off intraday positions from about 15:15
  to 15:25 and may charge for it (Zerodha: Rs 50 + GST an order).
- Tick sizes: NSE/FAOP/67134. Charges: Zerodha's published intraday rates. Other
  brokers differ.
- BE and BZ series are left out because they do not allow intraday trading. A broker can
  still refuse intraday on a stock under exchange surveillance.

## Limits of this tool

- Yahoo's NSE data is free, unofficial and can lag. The tool warns when it is more
  than 3 minutes old during the session. The broker's live price decides.
- Indian stocks have circuit limits. At a lower circuit there may be no buyers, so a
  stop may not fill at all.
- It does not read earnings filings or results dates: check NSE's company page.

## Never

- Never set `paper` to false for the user.
- Never place an order, or ask for a broker password, PIN, OTP or API key.
- Never tell the user what to buy, or promise a result. Most intraday traders lose money.
- Never suggest options, futures, margin or short selling as a way around the budget.
