F&G PAPER TRADING BOT - HYBRID F&G RISK MANAGEMENT

Files:
- fng_paper_trader.py
- requirements.txt

Signal behaviour:
- Scheduled entries continue to use the original completed UTC 6-hour Fear & Greed
  open-to-close change and the original SIGNAL_THRESHOLD.
- Telegram /start enables the bot and immediately evaluates the current, still-forming
  UTC 6-hour bucket using its first open_actual_value and latest close_actual_value.
  If the absolute change meets SIGNAL_THRESHOLD, it opens a trade immediately at
  the current BTC market price. This immediate signal is provisional and can differ
  from the final completed 6-hour signal.
- If the current bucket has no usable data or its change is below threshold, no
  immediate trade is opened; the bot remains enabled and continues monitoring.
- Repeated /start commands do not open an additional position when one is already open.
- The original completed 6-hour UTC signal remains the only source of trend
  direction changes. The added hourly reversal prediction has been removed to
  preserve the original strategy behaviour.
- No technical indicators are used for trend prediction.
- The currently forming 6-hour bucket is never used.

Trailing stop:
- Enabled by default.
- Activation and distance are configured as ROI percentages on invested margin.
- The stop only tightens; it never moves away from the market.
- Trailing exits are recorded as TRAIL.
- Price monitoring uses REST polling every 10 seconds by default. This is not
  tick-by-tick execution and actual fills may differ.

Brokerage:
- Default estimate: 0.05% of notional per side.
- Entry fee is deducted when a position opens; exit fee is deducted on close.
- Closed-trade P&L and Telegram reports show net P&L after both fees.
- Brokerage rate is stored with each position, so changing the setting affects
  new positions only.
- Set the brokerage percentage to the actual exchange fee tier before relying
  on paper results. Funding, spread, taxes and slippage are not included.

Telegram commands:
/status
/set_trail_activation 0.5
/set_trail_distance 0.3
/trailing_on
/trailing_off
/set_brokerage 0.05
/set_sl 0.2
/set_tp 5
/set_size 50
/set_leverage 10
/capital 200000
/start
/stop
/carry on
/carry off
/carry status
/exit
/summary
/reset
/help

Trailing defaults:
- Activation: 0.5% ROI.
- Distance: 0.3% ROI.
- Use /trailing_on and /trailing_off to enable or disable.

Brokerage default:
- 0.05% per side of notional value.
- Set /set_brokerage 0 to disable fee simulation.

Configuration:
Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in the systemd service environment.
Do not put the Telegram token in source code or share it publicly.

Install dependencies:
  pip install -r requirements.txt

Run:
  python fng_paper_trader.py

Important:
This is a paper-trading implementation. REST price polling, estimated fees,
spread, slippage and data-provider timing can make simulated results differ
from live exchange execution. Backtest and paper-trade before using real funds.
