F&G PAPER TRADING BOT - UPDATED

Files:
- fng_paper_trader.py
- requirements.txt

Telegram carry-forward controls:
- /carry on       Enable same-direction carry-forward.
- /carry off      Disable carry-forward (default).
- /carry status   Show current setting.
- /carry_on       Quick enable alias.
- /carry_off      Quick disable alias.

Behaviour:
- Uses completed UTC 6-hour F&G buckets.
- When carry-forward is ON, an open LONG is retained only if the next valid
  signal is LONG; an open SHORT is retained only if the next valid signal is
  SHORT. Original entry price, position size, SL and TP are unchanged.
- Opposite or neutral signal closes the existing position with TIME. An
  opposite valid signal then opens a new position in the new direction.
- When carry-forward is OFF, an existing position closes with TIME at each
  new 6-hour boundary before the new signal is evaluated.
- SL/TP exits always close the position, regardless of carry-forward setting.
- If SL/TP closes a position between boundaries, the bot waits for the next
  completed 6-hour signal before considering another entry.
- Carry-forward setting is persisted in fng_bot_state.json and is shown by
  Telegram /status.

Telegram commands:
/status
/set_sl 0.2
/set_tp 5
/set_size 50
/capital 200000
/start
/stop
/carry on
/carry off
/carry status
/carry_on
/carry_off
/reset
/help

Configuration:
Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in the systemd service environment.
Do not put the Telegram token in source code or share it publicly.

Install dependencies:
  pip install -r requirements.txt

Run:
  python fng_paper_trader.py

Note: SL/TP checks use REST price polling (default 60 seconds), not tick-by-tick
execution. Detection can be delayed by the polling interval and API/network delay.
