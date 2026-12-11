#!/usr/bin/env python3
"""
F&G Paper Trading Bot
- Checks CoinyBubble every 6 hours
- Trades based on previous F&G change
- Fixed 100% capital (changeable)
- SL / TP as % of position
- Telegram notifications + control
"""

import json
import time
import requests
import schedule
from datetime import datetime, timezone
from pathlib import Path
import threading

# ==================== CONFIG ====================
STATE_FILE = Path("fng_bot_state.json")
TELEGRAM_TOKEN = "548515637:AAEzvsUOYMjO2-wMmOQUPgjDwqimtUeyCuI"   # <-- change
TELEGRAM_CHAT_ID = "406398717"            # <-- change
API_URL = "https://api.coinybubble.com/v1/history/5min?hours=24"
PRICE_API = "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd"

# Default parameters (changeable via Telegram)
DEFAULTS = {
    "capital": 100000.0,
    "trade_pct": 100.0,          # % of capital per trade
    "sl_pct": 0.1,               # stop loss % of position
    "tp_pct": 4.0,               # take profit % of position
    "enabled": True,
    "last_fg_change": None,
    "position": None,            # open position dict or None
    "last_check": None,
    "equity_history": []
}

# ==================== STATE ====================
def load_state():
    if STATE_FILE.exists():
        with open(STATE_FILE) as f:
            return {**DEFAULTS, **json.load(f)}
    return DEFAULTS.copy()

def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, default=str)

state = load_state()

# ==================== TELEGRAM ====================
def send_telegram(text):
    if not TELEGRAM_TOKEN or TELEGRAM_TOKEN.startswith("YOUR_"):
        print("[TG]", text)
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=10
        )
    except Exception as e:
        print("Telegram error:", e)

def handle_telegram_command(text):
    """Simple command parser. Commands: /status /set_sl 0.2 /set_tp 5 /set_size 50 /capital 200000 /start /stop /reset"""
    parts = text.strip().split()
    if not parts:
        return
    cmd = parts[0].lower()

    if cmd == "/status":
        pos = state.get("position")
        msg = (
            f"<b>Status</b>\n"
            f"Capital: {state['capital']:,.0f}\n"
            f"Trade size: {state['trade_pct']}%\n"
            f"SL: {state['sl_pct']}% | TP: {state['tp_pct']}%\n"
            f"Enabled: {'Yes' if state['enabled'] else 'No'}\n"
            f"Last F&G chg: {state.get('last_fg_change')}\n"
        )
        if pos:
            msg += (
                f"\n<b>Open Position</b>\n"
                f"Dir: {pos['direction']}\n"
                f"Entry: ${pos['entry_price']:,.0f}\n"
                f"Size: {pos['size_value']:,.0f}\n"
                f"SL price: ${pos['sl_price']:,.0f}\n"
                f"TP price: ${pos['tp_price']:,.0f}"
            )
        else:
            msg += "\nNo open position"
        send_telegram(msg)

    elif cmd == "/set_sl" and len(parts) > 1:
        state["sl_pct"] = float(parts[1])
        save_state(state)
        send_telegram(f"Stop Loss set to {state['sl_pct']}%")

    elif cmd == "/set_tp" and len(parts) > 1:
        state["tp_pct"] = float(parts[1])
        save_state(state)
        send_telegram(f"Take Profit set to {state['tp_pct']}%")

    elif cmd == "/set_size" and len(parts) > 1:
        state["trade_pct"] = float(parts[1])
        save_state(state)
        send_telegram(f"Trade size set to {state['trade_pct']}% of capital")

    elif cmd == "/capital" and len(parts) > 1:
        state["capital"] = float(parts[1])
        save_state(state)
        send_telegram(f"Capital set to {state['capital']:,.0f}")

    elif cmd == "/start":
        state["enabled"] = True
        save_state(state)
        send_telegram("Bot enabled")

    elif cmd == "/stop":
        state["enabled"] = False
        save_state(state)
        send_telegram("Bot disabled (no new trades)")

    elif cmd == "/reset":
        state["capital"] = 100000.0
        state["position"] = None
        state["equity_history"] = []
        save_state(state)
        send_telegram("Capital reset to 1 lakh, position closed")

    elif cmd == "/help":
        send_telegram(
            "<b>Commands</b>\n"
            "/status - show current state\n"
            "/set_sl 0.2 - set stop loss %\n"
            "/set_tp 5 - set take profit %\n"
            "/set_size 50 - set trade size %\n"
            "/capital 200000 - set capital\n"
            "/start - enable trading\n"
            "/stop - disable new trades\n"
            "/reset - reset capital & close position\n"
            "/help - this message"
        )

# Poll Telegram updates (simple long-poll)
def telegram_poller():
    offset = 0
    while True:
        try:
            if TELEGRAM_TOKEN.startswith("YOUR_"):
                time.sleep(30)
                continue
            r = requests.get(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates",
                params={"offset": offset, "timeout": 30},
                timeout=35
            )
            data = r.json()
            for upd in data.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message", {})
                if str(msg.get("chat", {}).get("id")) == str(TELEGRAM_CHAT_ID):
                    handle_telegram_command(msg.get("text", ""))
        except Exception as e:
            print("TG poll error:", e)
        time.sleep(2)

# ==================== DATA ====================
def get_latest_fg_change():
    """Return the F&G change of the most recent completed 6h period."""
    try:
        r = requests.get(API_URL, timeout=15)
        data = r.json()
        if not data:
            return None

        buckets = {}
        for row in data:
            dt = datetime.fromisoformat(row["interval_end_time"].replace("Z", "+00:00"))
            hour_bucket = (dt.hour // 6) * 6
            key = dt.replace(hour=hour_bucket, minute=0, second=0, microsecond=0)
            buckets.setdefault(key, []).append(row)

        if not buckets:
            return None

        latest_key = max(buckets.keys())
        rows = sorted(buckets[latest_key], key=lambda x: x["interval_end_time"])
        fg_open = rows[0]["open_actual_value"]
        fg_close = rows[-1]["close_actual_value"]
        return fg_close - fg_open
    except Exception as e:
        print("FG fetch error:", e)
        return None

def get_btc_price():
    try:
        r = requests.get(PRICE_API, timeout=10)
        return r.json()["bitcoin"]["usd"]
    except Exception as e:
        print("Price error:", e)
        return None

# ==================== TRADING LOGIC ====================
def open_trade(direction, entry_price):
    size_value = state["capital"] * (state["trade_pct"] / 100)
    sl_pct = state["sl_pct"] / 100
    tp_pct = state["tp_pct"] / 100

    if direction == "LONG":
        sl_price = entry_price * (1 - sl_pct)
        tp_price = entry_price * (1 + tp_pct)
    else:  # SHORT
        sl_price = entry_price * (1 + sl_pct)
        tp_price = entry_price * (1 - tp_pct)

    state["position"] = {
        "direction": direction,
        "entry_price": entry_price,
        "size_value": size_value,
        "sl_price": sl_price,
        "tp_price": tp_price,
        "opened_at": datetime.now(timezone.utc).isoformat()
    }
    save_state(state)
    send_telegram(
        f"<b>Opened {direction}</b>\n"
        f"Entry: ${entry_price:,.0f}\n"
        f"Size: {size_value:,.0f}\n"
        f"SL: ${sl_price:,.0f} ({state['sl_pct']}%)\n"
        f"TP: ${tp_price:,.0f} ({state['tp_pct']}%)"
    )

def close_trade(reason, exit_price):
    pos = state["position"]
    if not pos:
        return

    entry = pos["entry_price"]
    direction = pos["direction"]
    size = pos["size_value"]

    if direction == "LONG":
        ret = (exit_price - entry) / entry
    else:
        ret = (entry - exit_price) / entry

    pnl = size * ret
    state["capital"] += pnl
    state["position"] = None
    state["equity_history"].append({
        "time": datetime.now(timezone.utc).isoformat(),
        "capital": state["capital"],
        "pnl": pnl,
        "reason": reason
    })
    save_state(state)

    send_telegram(
        f"<b>Closed {direction} ({reason})</b>\n"
        f"Entry: ${entry:,.0f} → Exit: ${exit_price:,.0f}\n"
        f"PnL: {pnl:+,.0f}\n"
        f"New capital: {state['capital']:,.0f}"
    )

def check_open_position():
    pos = state.get("position")
    if not pos:
        return

    price = get_btc_price()
    if price is None:
        return

    direction = pos["direction"]
    sl = pos["sl_price"]
    tp = pos["tp_price"]

    hit_sl = (direction == "LONG" and price <= sl) or (direction == "SHORT" and price >= sl)
    hit_tp = (direction == "LONG" and price >= tp) or (direction == "SHORT" and price <= tp)

    if hit_sl:
        close_trade("SL", price)
    elif hit_tp:
        close_trade("TP", price)

def trading_cycle():
    if not state["enabled"]:
        print("Bot disabled, skipping cycle")
        return

    print(f"[{datetime.now()}] Running trading cycle...")

    # First check if current position hit SL/TP
    check_open_position()

    # Get latest F&G change
    fg_chg = get_latest_fg_change()
    if fg_chg is None:
        send_telegram("Failed to fetch F&G data")
        return

    state["last_fg_change"] = fg_chg
    state["last_check"] = datetime.now(timezone.utc).isoformat()
    save_state(state)

    # If we already have a position, skip opening a new one
    if state.get("position"):
        send_telegram(f"Position still open. F&G chg: {fg_chg:+.2f}")
        return

    # Decide direction
    if abs(fg_chg) < 0.05:
        send_telegram(f"F&G change too small ({fg_chg:+.2f}), skipping")
        return

    direction = "SHORT" if fg_chg < 0 else "LONG"
    price = get_btc_price()
    if price is None:
        send_telegram("Could not get BTC price, skipping trade")
        return

    open_trade(direction, price)

# ==================== MAIN ====================
def main():
    print("F&G Paper Trading Bot started")
    send_telegram("F&G Paper Trading Bot started. Use /help for commands.")

    # Start Telegram poller in background
    threading.Thread(target=telegram_poller, daemon=True).start()

    # Run immediately once
    trading_cycle()

    # Schedule every 6 hours
    schedule.every(6).hours.do(trading_cycle)

    # Also check open position more frequently (every 15 min) for SL/TP
    schedule.every(15).minutes.do(check_open_position)

    while True:
        schedule.run_pending()
        time.sleep(30)

if __name__ == "__main__":
    main()
