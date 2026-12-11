# F&G Paper Trading Bot

## Setup

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

2. Edit `fng_paper_trader.py`:
   - Set `TELEGRAM_TOKEN` (from @BotFather)
   - Set `TELEGRAM_CHAT_ID` (your chat ID)

3. Run:
   ```bash
   python fng_paper_trader.py
   ```

## Default Settings
- Capital: 100,000 (1 lakh)
- Trade size: 100% of capital
- Stop Loss: 0.1% of position
- Take Profit: 4% of position

## Telegram Commands
- `/status` — current state and open position
- `/set_sl 0.2` — change stop loss %
- `/set_tp 5` — change take profit %
- `/set_size 50` — change trade size %
- `/capital 200000` — change capital
- `/start` — enable trading
- `/stop` — disable new trades
- `/reset` — reset capital to 1 lakh and close position
- `/help` — show commands

State is saved in `fng_bot_state.json` so it survives restarts.
