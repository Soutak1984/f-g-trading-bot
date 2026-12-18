#!/usr/bin/env python3
"""
F&G Paper Trading Bot

Trading lifecycle:
- Uses completed UTC 6-hour F&G buckets (00:00, 06:00, 12:00, 18:00).
- At each new completed bucket, closes the previous position at market (TIME),
  then evaluates that bucket's F&G change and may open one new trade.
- SL/TP exits are monitored continuously by REST price polling.
- A bucket is processed only once, including after VPS restarts.
- Telegram /status includes live BTC price and unrealized P&L.
"""

import json
import os
import time
import requests
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# ==================== TIMEZONE ====================
IST = ZoneInfo("Asia/Kolkata")


def format_ist(value):
    """Format an ISO timestamp as Indian Standard Time for Telegram display."""
    if not value:
        return "N/A"
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST).strftime("%d-%m-%Y %I:%M:%S %p IST")
    except (TypeError, ValueError):
        return str(value)


# ==================== CONFIG ====================
BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "fng_bot_state.json"

# Configure these in the systemd service environment (recommended).
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

API_URL = "https://api.coinybubble.com/v1/history/5min?hours=48"
PRICE_API = "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd"

# REST polling interval. An SL/TP exit can be detected up to this many seconds
# after the market crosses the level. This is not tick-by-tick execution.
PRICE_CHECK_SECONDS = 60
MAIN_LOOP_SECONDS = 5
DEFAULT_SIGNAL_THRESHOLD = 0.05

DEFAULTS = {
    "capital": 100000.0,
    "signal_threshold": DEFAULT_SIGNAL_THRESHOLD,
    "trade_pct": 100.0,
    "leverage": 1.0,
    "sl_pct": 0.1,
    "tp_pct": 4.0,
    "enabled": True,
    "carry_forward_same_direction": False,
    "trailing_enabled": True,
    "trailing_distance_pct": 0.3,
    "brokerage_pct": 0.05,
    "last_fg_change": None,
    "last_check": None,
    "last_processed_cycle": None,
    "position": None,
    "equity_history": []
}

session = requests.Session()
session.headers.update({"User-Agent": "FNG-Paper-Trader/2.0"})
state_lock = threading.RLock()


# ==================== STATE ====================
def load_state():
    if STATE_FILE.exists():
        try:
            with STATE_FILE.open("r", encoding="utf-8") as f:
                loaded = json.load(f)
            merged = DEFAULTS.copy()
            merged.update(loaded if isinstance(loaded, dict) else {})
            if not isinstance(merged.get("equity_history"), list):
                merged["equity_history"] = []
            return merged
        except Exception as exc:
            print("State load error:", exc)
    return DEFAULTS.copy()


def save_state():
    with state_lock:
        tmp_file = STATE_FILE.with_suffix(".tmp")
        with tmp_file.open("w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, default=str)
        tmp_file.replace(STATE_FILE)


state = load_state()


# ==================== TELEGRAM ====================
def send_telegram(message):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("[TG]", message)
        return
    try:
        response = session.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"},
            timeout=10
        )
        if not response.ok:
            print("Telegram send error:", response.status_code, response.text[:300])
    except Exception as exc:
        print("Telegram error:", exc)



def register_telegram_commands():
    """Publish bot commands so Telegram shows them in the chat's command menu."""
    if not TELEGRAM_TOKEN:
        return
    commands = [
        {"command": "start", "description": "Enable trading and evaluate current F&G"},
        {"command": "stop", "description": "Disable new trades"},
        {"command": "status", "description": "Show bot, BTC, F&G and position status"},
        {"command": "exit", "description": "Close the open position at market"},
        {"command": "summary", "description": "Show complete trading summary"},
        {"command": "set_sl", "description": "Set stop loss percentage"},
        {"command": "set_threshold", "description": "Set minimum absolute F&G entry change"},
        {"command": "set_tp", "description": "Set take profit percentage"},
        {"command": "set_size", "description": "Set trade size percentage"},
        {"command": "set_leverage", "description": "Set leverage for new positions"},
        {"command": "set_trail_distance", "description": "Set trailing stop distance"},
        {"command": "trailing_on", "description": "Enable F&G-gated trailing stop"},
        {"command": "trailing_off", "description": "Disable trailing stop"},
        {"command": "set_brokerage", "description": "Set brokerage percentage per side"},
        {"command": "capital", "description": "Set trading capital"},
        {"command": "carry_on", "description": "Enable same-direction carry forward"},
        {"command": "carry_off", "description": "Disable carry forward"},
        {"command": "carry", "description": "Show or change carry-forward setting"},
        {"command": "reset", "description": "Reset capital and close any open position"},
        {"command": "help", "description": "Show all bot commands"},
    ]
    try:
        response = session.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/setMyCommands",
            json={"commands": commands},
            timeout=10
        )
        response.raise_for_status()
        result = response.json()
        if result.get("ok"):
            print("Telegram command menu registered.")
        else:
            print("Telegram command menu registration failed:", result)
    except Exception as exc:
        print("Telegram command menu registration error:", exc)

def get_unrealized_pnl(position, market_price):
    entry = float(position["entry_price"])
    size = float(position["size_value"])
    leverage = float(position.get("leverage", 1.0))
    if position["direction"] == "LONG":
        ret = (market_price - entry) / entry
    else:
        ret = (entry - market_price) / entry
    gross = size * leverage * ret
    fee_rate = float(position.get("brokerage_pct", state.get("brokerage_pct", 0.05))) / 100.0
    entry_fee = float(position.get("entry_fee", 0.0))
    estimated_exit_fee = float(position.get("notional_value", size * leverage)) * fee_rate
    return gross - entry_fee - estimated_exit_fee


def send_telegram_long_message(message, max_length=3500):
    """Send long reports in safe Telegram-sized chunks."""
    if len(message) <= max_length:
        send_telegram(message)
        return
    chunks = []
    current = ""
    for line in message.splitlines():
        candidate = (current + "\n" + line) if current else line
        if len(candidate) > max_length and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    total = len(chunks)
    for index, chunk in enumerate(chunks, 1):
        send_telegram(f"<b>Trade summary ({index}/{total})</b>\n{chunk}")


def send_trade_summary():
    """Report aggregate results and every closed trade recorded in equity_history."""
    with state_lock:
        history = list(state.get("equity_history", []))
        capital = float(state.get("capital", 0.0))
        initial_capital = float(DEFAULTS["capital"])

    total = len(history)
    wins = sum(1 for trade in history if float(trade.get("pnl", 0.0)) > 0)
    losses = sum(1 for trade in history if float(trade.get("pnl", 0.0)) < 0)
    breakeven = total - wins - losses
    total_pnl = sum(float(trade.get("pnl", 0.0)) for trade in history)
    win_rate = (wins / total * 100.0) if total else 0.0
    sl_count = sum(1 for trade in history if trade.get("reason") == "SL")
    tp_count = sum(1 for trade in history if trade.get("reason") == "TP")
    time_count = sum(1 for trade in history if trade.get("reason") == "TIME")
    manual_count = sum(1 for trade in history if trade.get("reason") == "MANUAL")
    reversal_count = sum(1 for trade in history if trade.get("reason") == "REVERSAL")
    trail_count = sum(1 for trade in history if trade.get("reason") == "TRAIL")
    total_fees = sum(float(trade.get("total_fees", 0.0)) for trade in history)

    lines = [
        "<b>F&amp;G Bot — Complete Trade Summary</b>",
        f"Closed trades: {total}",
        f"Wins: {wins} | Losses: {losses} | Breakeven: {breakeven}",
        f"Win rate: {win_rate:.2f}%",
        f"Total realized P&amp;L: {total_pnl:+,.2f}",
        f"Current capital: {capital:,.2f}",
        f"Change from default capital ({initial_capital:,.2f}): {capital - initial_capital:+,.2f}",
        f"Exit reasons — SL: {sl_count} | TRAIL: {trail_count} | TP: {tp_count} | REVERSAL: {reversal_count} | TIME: {time_count} | MANUAL: {manual_count}",
        f"Total brokerage charged: {total_fees:,.2f}",
    ]
    if not history:
        lines.append("\nNo closed trades recorded yet.")
    else:
        lines.append("\n<b>Trade history (oldest first)</b>")
        for index, trade in enumerate(history, 1):
            direction = trade.get("direction", "UNKNOWN")
            reason = trade.get("reason", "UNKNOWN")
            pnl = float(trade.get("pnl", 0.0))
            closed_at = format_ist(trade.get("time"))
            entry = float(trade.get("entry_price", 0.0))
            exit_price = float(trade.get("exit_price", 0.0))
            lines.append(
                f"{index}. {direction} | {reason} | P&amp;L: {pnl:+,.2f}\n"
                f"   Entry: ${entry:,.2f} → Exit: ${exit_price:,.2f}\n"
                f"   Closed: {closed_at}"
            )
    send_telegram_long_message("\n".join(lines))

def handle_telegram_command(text):
    parts = text.strip().split()
    if not parts:
        return
    cmd = parts[0].lower()

    if cmd == "/exit":
        with state_lock:
            has_position = state.get("position") is not None
        if not has_position:
            send_telegram("There is no open position to close.")
            return
        price = get_btc_price()
        if price is None:
            send_telegram("Cannot close the position: BTC market price is unavailable. Please try again.")
            return
        if close_trade("MANUAL", price):
            send_telegram("Manual exit completed successfully.")
        else:
            send_telegram("The position was already closed; no manual exit was performed.")

    elif cmd == "/summary":
        send_trade_summary()

    elif cmd == "/status":
        price = get_btc_price()
        current_fg = get_current_6h_fg_signal()
        with state_lock:
            pos = state.get("position")
            msg = (
                f"<b>F&amp;G Bot Status</b>\n"
                f"Capital: {state['capital']:,.2f}\n"
                f"Trade size: {state['trade_pct']}% of capital\n"
                f"Leverage: {state.get('leverage', 1.0):g}x (new positions)\n"
                f"SL: {state['sl_pct']}% | TP: {state['tp_pct']}%\n"
                f"Entry F&G threshold: ±{float(state.get('signal_threshold', DEFAULT_SIGNAL_THRESHOLD)):.2f}\n"
                f"Enabled: {'Yes' if state['enabled'] else 'No'}\n"
                f"Carry forward: {'ON' if state.get('carry_forward_same_direction', False) else 'OFF'}\n"
                f"Trailing: {'ON' if state.get('trailing_enabled', True) else 'OFF'} | F&G falling only | Distance: {state.get('trailing_distance_pct', 0.3)}% ROI\n"
                f"Brokerage: {state.get('brokerage_pct', 0.05)}% per side\n"
                f"Last F&amp;G change: {state.get('last_fg_change')}\n"
                f"Current F&amp;G change (forming 6h): {format_current_fg_status(current_fg)}\n"
                f"Last processed cycle: {format_ist(state.get('last_processed_cycle')) if state.get('last_processed_cycle') else 'Not yet'}\n"
                f"Current BTC price: {'$' + format(price, ',.2f') if price is not None else 'Unavailable'}\n"
            )
            if pos:
                if price is not None:
                    unrealized = get_unrealized_pnl(pos, price)
                    msg += (
                        f"\n<b>Open Position</b>\n"
                        f"Direction: {pos['direction']}\n"
                        f"Entry: ${float(pos['entry_price']):,.2f}\n"
                        f"Current price: ${price:,.2f}\n"
                        f"Unrealized P&amp;L: {unrealized:+,.2f}\n"
                    )
                else:
                    msg += (
                        f"\n<b>Open Position</b>\n"
                        f"Direction: {pos['direction']}\n"
                        f"Entry: ${float(pos['entry_price']):,.2f}\n"
                        f"Current price: Unavailable\n"
                        f"Unrealized P&amp;L: Unavailable\n"
                    )
                msg += (
                    f"Invested margin: {float(pos['size_value']):,.2f}\n"
                    f"Leverage: {float(pos.get('leverage', 1.0)):g}x | Notional: {float(pos['size_value']) * float(pos.get('leverage', 1.0)):,.2f}\n"
                    f"SL price: ${float(pos['sl_price']):,.2f}\n"
                    f"TP price: ${float(pos['tp_price']):,.2f}\n"
                    f"Opened: {format_ist(pos.get('opened_at'))}"
                )
            else:
                msg += "\nNo open position"
        send_telegram(msg)

    elif cmd in ("/set_sl", "/set_tp", "/set_size", "/set_leverage", "/capital",
                 "/set_trail_distance", "/set_brokerage", "/set_threshold") and len(parts) > 1:
        try:
            value = float(parts[1])
            if cmd == "/set_sl":
                if not 0 <= value <= 100:
                    raise ValueError("SL must be between 0 and 100")
                state["sl_pct"] = value
                label = f"Stop Loss set to {value}%"
            elif cmd == "/set_tp":
                if not 0 <= value <= 500:
                    raise ValueError("TP must be between 0 and 500")
                state["tp_pct"] = value
                label = f"Take Profit set to {value}%"
            elif cmd == "/set_size":
                if not 0 < value <= 100:
                    raise ValueError("Trade size must be greater than 0 and at most 100")
                state["trade_pct"] = value
                label = f"Trade size set to {value}% of capital"
            elif cmd == "/set_trail_distance":
                if not 0 < value <= 50:
                    raise ValueError("Trailing distance must be > 0 and <= 50")
                state["trailing_distance_pct"] = value
                label = f"Trailing distance set to {value}% ROI"
            elif cmd == "/set_brokerage":
                if not 0 <= value <= 5:
                    raise ValueError("Brokerage must be between 0 and 5% per side")
                state["brokerage_pct"] = value
                label = f"Brokerage set to {value}% per side (new trades)"
            elif cmd == "/set_leverage":
                if not 1 <= value <= 125:
                    raise ValueError("Leverage must be between 1x and 125x")
                state["leverage"] = value
                label = f"Leverage set to {value:g}x for new positions (existing position unchanged)"
            elif cmd == "/set_threshold":
                if not 0 < value <= 100:
                    raise ValueError("F&G threshold must be greater than 0 and at most 100")
                state["signal_threshold"] = value
                label = f"F&G entry threshold set to ±{value:.2f}. Applies to scheduled 6-hour and /start entries."
            else:
                if value <= 0:
                    raise ValueError("Capital must be greater than zero")
                state["capital"] = value
                label = f"Capital set to {value:,.2f}"
            save_state()
            send_telegram(label)
        except ValueError as exc:
            send_telegram(f"Invalid value: {exc}")

    elif cmd == "/set_threshold":
        send_telegram("Usage: /set_threshold 1.5 — set the minimum absolute F&G entry change (greater than 0 and at most 100).")

    elif cmd == "/start":
        with state_lock:
            state["enabled"] = True
            save_state()
        process_immediate_start_trade()

    elif cmd == "/stop":
        state["enabled"] = False
        save_state()
        send_telegram("New trades disabled. Existing positions will still be monitored and closed by SL/TP or at the next 6-hour boundary.")

    elif cmd in ("/trailing_on", "/trailing_off"):
        enabled = cmd == "/trailing_on"
        state["trailing_enabled"] = enabled
        save_state()
        send_telegram(f"Trailing stop is now {'ON' if enabled else 'OFF'}.")

    elif cmd in ("/carry_on", "/carry_off"):
        enabled = cmd == "/carry_on"
        with state_lock:
            state["carry_forward_same_direction"] = enabled
            save_state()
        send_telegram(
            "Carry-forward is now <b>ON</b>. Same-direction signals will keep the existing position open."
            if enabled else
            "Carry-forward is now <b>OFF</b>. The position will close at each 6-hour boundary and a fresh trade will be considered."
        )

    elif cmd == "/carry":
        if len(parts) < 2 or parts[1].lower() not in ("on", "off", "status"):
            send_telegram("Usage: /carry on, /carry off, or /carry status")
        elif parts[1].lower() == "status":
            enabled = bool(state.get("carry_forward_same_direction", False))
            send_telegram(f"Carry-forward is currently <b>{'ON' if enabled else 'OFF'}</b>.")
        else:
            enabled = parts[1].lower() == "on"
            with state_lock:
                state["carry_forward_same_direction"] = enabled
                save_state()
            send_telegram(
                "Carry-forward is now <b>ON</b>. Same-direction signals will keep the existing position open."
                if enabled else
                "Carry-forward is now <b>OFF</b>. The position will close at each 6-hour boundary and a fresh trade will be considered."
            )

    elif cmd == "/reset":
        price = get_btc_price()
        if state.get("position") and price is not None:
            close_trade("RESET", price)
        elif state.get("position"):
            send_telegram("Cannot reset while a position is open because BTC price is unavailable. Try again.")
            return
        state["capital"] = 100000.0
        state["position"] = None
        state["equity_history"] = []
        save_state()
        send_telegram("Capital reset to 100,000. Existing position closed if one was open.")

    elif cmd == "/help":
        send_telegram(
            "<b>Commands</b>\n"
            "/status - current BTC price, current F&G change, position and unrealized P&amp;L\n"            "/exit - manually close the current open position at market price\n"
            "/summary - complete closed-trade statistics and trade history\n"
            "/set_sl 0.2 - set stop loss % of position\n"
            "/set_threshold 1.5 - set minimum absolute F&G change for all entries\n"
            "/set_tp 5 - set take profit % of position\n"
            "/set_size 50 - set invested margin % of capital\n"
            "/set_leverage 10 - set leverage (1x to 125x) for new positions\n"


            "/set_trail_distance 0.3 - trailing stop distance (% ROI)\n"
            "/trailing_on or /trailing_off - enable/disable trailing stop\n"
            "/set_brokerage 0.05 - brokerage percentage per side\n"
            "/capital 200000 - set capital\n"
            "/start - enable trading and immediately evaluate the current 6-hour F&G bucket\n"
            "/stop - disable new trades (position monitoring continues)\n"
            "/carry on - carry a position forward when the next signal has the same direction\n"
            "/carry off - close at every 6-hour boundary (default)\n"
            "/carry status - show carry-forward setting\n"
            "/carry_on or /carry_off - quick toggle\n"
            "/reset - reset capital and close any open position\n"
            "/help - this message"
        )


def telegram_poller():
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram is not configured; set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
        return

    offset = None
    while True:
        try:
            params = {"timeout": 30}
            if offset is not None:
                params["offset"] = offset
            response = session.get(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates",
                params=params,
                timeout=35
            )
            response.raise_for_status()
            data = response.json()
            for update in data.get("result", []):
                offset = update["update_id"] + 1
                message = update.get("message", {})
                if str(message.get("chat", {}).get("id")) == str(TELEGRAM_CHAT_ID):
                    handle_telegram_command(message.get("text", ""))
        except Exception as exc:
            print("Telegram poll error:", exc)
            time.sleep(5)


# ==================== DATA ====================
def current_utc_bucket_start(now=None):
    now = now or datetime.now(timezone.utc)
    hour_bucket = (now.hour // 6) * 6
    return now.replace(hour=hour_bucket, minute=0, second=0, microsecond=0)


def get_latest_completed_fg_bucket():
    """
    Return (bucket_key, F&G change) for the latest fully completed UTC 6h bucket.
    The currently forming bucket is never used as a signal.
    """
    try:
        response = session.get(API_URL, timeout=20)
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list) or not rows:
            return None

        buckets = {}
        for row in rows:
            timestamp = row.get("interval_end_time")
            if not timestamp:
                continue
            dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(timezone.utc)
            bucket_hour = (dt.hour // 6) * 6
            bucket_start = dt.replace(hour=bucket_hour, minute=0, second=0, microsecond=0)
            buckets.setdefault(bucket_start, []).append(row)

        # A bucket is complete only when its start is earlier than the current
        # UTC 6-hour bucket start.
        current_bucket = current_utc_bucket_start()
        completed = [key for key in buckets if key < current_bucket]
        if not completed:
            return None

        latest_key = max(completed)
        bucket_rows = sorted(
            buckets[latest_key],
            key=lambda row: row["interval_end_time"]
        )
        fg_open = float(bucket_rows[0]["open_actual_value"])
        fg_close = float(bucket_rows[-1]["close_actual_value"])
        return latest_key.isoformat(), fg_close - fg_open

    except Exception as exc:
        print("F&G fetch error:", exc)
        return None


def format_current_fg_status(signal):
    """Format the current forming 6-hour F&G delta for /status."""
    if signal is None:
        return "Unavailable"
    _, change = signal
    threshold = float(state.get("signal_threshold", DEFAULT_SIGNAL_THRESHOLD))
    if abs(change) < threshold:
        return f"{change:+.2f} (below ±{threshold:.2f} entry threshold)"
    direction = "LONG bias" if change > 0 else "SHORT bias"
    return f"{change:+.2f} ({direction})"


def get_current_6h_fg_signal():
    """
    Return the current forming UTC 6-hour bucket's open-to-latest-close F&G
    change. Used only for an explicit /start request; scheduled entries still
    use completed 6-hour buckets.
    """
    try:
        response = session.get(API_URL, timeout=20)
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list) or not rows:
            return None

        now_utc = datetime.now(timezone.utc)
        current_bucket = current_utc_bucket_start(now_utc)
        bucket_rows = []
        for row in rows:
            timestamp = row.get("interval_end_time")
            if not timestamp:
                continue
            dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(timezone.utc)
            row_bucket_hour = (dt.hour // 6) * 6
            row_bucket = dt.replace(hour=row_bucket_hour, minute=0, second=0, microsecond=0)
            if row_bucket == current_bucket and dt <= now_utc:
                bucket_rows.append(row)

        if not bucket_rows:
            return None

        bucket_rows.sort(key=lambda row: row["interval_end_time"])
        fg_open = float(bucket_rows[0]["open_actual_value"])
        fg_latest = float(bucket_rows[-1]["close_actual_value"])
        return current_bucket.isoformat(), fg_latest - fg_open

    except Exception as exc:
        print("Immediate F&G fetch error:", exc)
        return None


def process_immediate_start_trade():
    """Open immediately from the current forming 6-hour F&G bucket on /start."""
    with state_lock:
        if state.get("position") is not None:
            send_telegram("Bot enabled. An existing position is already open; no additional trade was opened.")
            return

    latest = get_current_6h_fg_signal()
    if latest is None:
        # Do not let the scheduler enter from an older completed signal when
        # /start could not obtain data for the current forming bucket.
        state["last_processed_cycle"] = current_utc_bucket_start().isoformat()
        save_state()
        send_telegram(
            "Bot enabled, but no current 6-hour F&G data is available yet. "
            "No immediate trade was opened; the bot will wait for fresh current-bucket data "
            "or the next completed 6-hour cycle."
        )
        return

    cycle_key, fg_change = latest
    state["last_fg_change"] = fg_change
    state["last_check"] = datetime.now(timezone.utc).isoformat()
    # Mark this in-progress bucket as evaluated so the scheduler does not
    # immediately act on a stale, older completed bucket after /start.
    state["last_processed_cycle"] = cycle_key
    save_state()

    threshold = float(state.get("signal_threshold", DEFAULT_SIGNAL_THRESHOLD))
    if abs(fg_change) < threshold:
        send_telegram(
            f"Bot enabled. Current 6-hour F&G change is {fg_change:+.2f}, "
            f"below the ±{threshold:.2f} threshold. No immediate trade opened; "
            "the bot will keep monitoring."
        )
        return

    price = get_btc_price()
    if price is None:
        send_telegram("Bot enabled, but BTC price is unavailable. Immediate entry was not placed; the bot will keep monitoring.")
        return

    direction = "SHORT" if fg_change < 0 else "LONG"
    open_trade(direction, price, cycle_key)
    send_telegram(
        f"Immediate /start entry used the current, still-forming 6-hour F&G bucket. "
        f"F&G change: {fg_change:+.2f}. This signal is provisional until the 6-hour bucket closes."
    )

def get_current_fg_momentum():
    """
    Compare the latest two F&G readings from the existing F&G API.
    Returns (trend, previous_value, current_value), where trend is
    FALLING, RISING, or FLAT. None means the API data is unavailable.
    """
    try:
        response = session.get(API_URL, timeout=20)
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list) or len(rows) < 2:
            return None

        valid_rows = [
            row for row in rows
            if row.get("interval_end_time") and row.get("close_actual_value") is not None
        ]
        valid_rows.sort(key=lambda row: row["interval_end_time"])
        if len(valid_rows) < 2:
            return None

        previous_value = float(valid_rows[-2]["close_actual_value"])
        current_value = float(valid_rows[-1]["close_actual_value"])
        if current_value < previous_value:
            trend = "FALLING"
        elif current_value > previous_value:
            trend = "RISING"
        else:
            trend = "FLAT"
        return trend, previous_value, current_value

    except Exception as exc:
        print("F&G momentum fetch error:", exc)
        return None


def get_btc_price():
    """Fetch BTC/USD only from the configured CoinGecko source."""
    try:
        response = session.get(PRICE_API, timeout=10)
        response.raise_for_status()
        price = float(response.json()["bitcoin"]["usd"])
        if price <= 0:
            raise ValueError(f"invalid BTC price: {price}")
        return price
    except Exception as exc:
        print("CoinGecko price error:", exc)
        return None


# ==================== TRADING LOGIC ====================
def open_trade(direction, entry_price, cycle_key):
    with state_lock:
        size_value = state["capital"] * (state["trade_pct"] / 100.0)  # invested margin
        leverage = float(state.get("leverage", 1.0))
        notional_value = size_value * leverage
        # SL/TP percentages are measured against the full notional trade value.
        # Therefore the required market-price move is the configured percentage,
        # independent of leverage; leverage scales the resulting P&L in currency.
        sl_fraction = state["sl_pct"] / 100.0
        tp_fraction = state["tp_pct"] / 100.0

        if direction == "LONG":
            sl_price = entry_price * (1.0 - sl_fraction)
            tp_price = entry_price * (1.0 + tp_fraction)
        else:
            sl_price = entry_price * (1.0 + sl_fraction)
            tp_price = entry_price * (1.0 - tp_fraction)

        state["last_processed_cycle"] = cycle_key
        state["capital"] -= notional_value * (float(state.get("brokerage_pct", 0.05)) / 100.0)
        state["position"] = {
            "direction": direction,
            "entry_price": entry_price,
            "size_value": size_value,
            "leverage": leverage,
            "notional_value": notional_value,
            "sl_price": sl_price,
            "tp_price": tp_price,
            "peak_price": entry_price,
            "trough_price": entry_price,
            "trailing_active": False,
            "brokerage_pct": float(state.get("brokerage_pct", 0.05)),
            "entry_fee": notional_value * (float(state.get("brokerage_pct", 0.05)) / 100.0),
            "opened_at": datetime.now(timezone.utc).isoformat(),
            "cycle_key": cycle_key
        }
        save_state()

    send_telegram(
        f"<b>Opened {direction}</b>\n"
        f"Signal cycle: {format_ist(cycle_key)}\n"
        f"Entry: ${entry_price:,.2f}\n"
        f"Invested margin: {size_value:,.2f}\n"
        f"Leverage: {leverage:g}x | Notional: {notional_value:,.2f}\n"
        f"SL: ${sl_price:,.2f} ({state['sl_pct']}%)\n"
        f"TP: ${tp_price:,.2f} ({state['tp_pct']}%)"
    )


def close_trade(reason, exit_price):
    with state_lock:
        pos = state.get("position")
        if not pos:
            return False

        entry = float(pos["entry_price"])
        direction = pos["direction"]
        size = float(pos["size_value"])
        leverage = float(pos.get("leverage", 1.0))

        if direction == "LONG":
            trade_return = (exit_price - entry) / entry
        else:
            trade_return = (entry - exit_price) / entry

        gross_pnl = size * leverage * trade_return
        notional = float(pos.get("notional_value", size * leverage))
        exit_fee = notional * (float(pos.get("brokerage_pct", state.get("brokerage_pct", 0.05))) / 100.0)
        entry_fee = float(pos.get("entry_fee", 0.0))
        pnl = gross_pnl - entry_fee - exit_fee
        # Entry fee was deducted at entry; deduct the exit fee now.
        state["capital"] += gross_pnl - exit_fee
        state["position"] = None
        state["equity_history"].append({
            "time": datetime.now(timezone.utc).isoformat(),
            "capital": state["capital"],
            "pnl": pnl,
            "gross_pnl": gross_pnl,
            "entry_fee": entry_fee,
            "exit_fee": exit_fee,
            "total_fees": entry_fee + exit_fee,
            "reason": reason,
            "direction": direction,
            "entry_price": entry,
            "exit_price": exit_price,
            "cycle_key": pos.get("cycle_key")
        })
        save_state()
        new_capital = state["capital"]

    send_telegram(
        f"<b>Closed {direction} ({reason})</b>\n"
        f"Entry: ${entry:,.2f} → Exit: ${exit_price:,.2f}\n"
        f"Gross PnL: {gross_pnl:+,.2f}\n"
        f"Brokerage: {entry_fee + exit_fee:,.2f}\n"
        f"Net PnL: {pnl:+,.2f}\n"
        f"New capital: {new_capital:,.2f}\n"
        f"Closed: {datetime.now(IST).strftime('%d-%m-%Y %I:%M:%S %p IST')}"
    )
    return True


def check_open_position(price=None):
    pos = state.get("position")
    if not pos:
        return
    if price is None:
        price = get_btc_price()
    if price is None:
        return

    direction = pos["direction"]
    leverage = float(pos.get("leverage", 1.0))
    entry = float(pos["entry_price"])

    if state.get("trailing_enabled", True):
        # Trailing activation and stop updates are permitted only while the
        # latest F&G reading is lower than the immediately preceding reading.
        # Rising/flat/unavailable F&G pauses trailing; it never loosens an
        # already-established stop. The original SL and TP remain active.
        momentum = get_current_fg_momentum()
        if momentum is not None:
            fg_trend, previous_fg, current_fg = momentum
            pos["trailing_fg_trend"] = fg_trend
            pos["trailing_fg_previous"] = previous_fg
            pos["trailing_fg_current"] = current_fg
        else:
            fg_trend = "UNAVAILABLE"
            pos["trailing_fg_trend"] = fg_trend

        if fg_trend == "FALLING":
            # Falling F&G is the sole trailing activation condition; no ROI threshold.
            pos["trailing_active"] = True
            distance = float(state.get("trailing_distance_pct", 0.3)) / 100.0

            if direction == "LONG":
                pos["peak_price"] = max(float(pos.get("peak_price", entry)), price)
                pos["sl_price"] = max(
                    float(pos["sl_price"]),
                    float(pos["peak_price"]) * (1 - distance / leverage)
                )
            else:
                pos["trough_price"] = min(float(pos.get("trough_price", entry)), price)
                pos["sl_price"] = min(
                    float(pos["sl_price"]),
                    float(pos["trough_price"]) * (1 + distance / leverage)
                )
        save_state()

    # Fixed SL/TP and any already-established trailing SL remain active
    # regardless of the current F&G trend.
    sl = float(pos["sl_price"])
    tp = float(pos["tp_price"])
    hit_sl = (direction == "LONG" and price <= sl) or (direction == "SHORT" and price >= sl)
    hit_tp = (direction == "LONG" and price >= tp) or (direction == "SHORT" and price <= tp)
    if hit_sl:
        close_trade("TRAIL" if pos.get("trailing_active") else "SL", price)
    elif hit_tp:
        close_trade("TP", price)



def process_new_completed_cycle():
    """Process a completed UTC 6-hour bucket exactly once.

    With carry-forward enabled, retain an open position only when the new
    completed F&G signal is valid and has the same direction. The original
    entry, size and SL/TP levels are deliberately left unchanged.
    """
    latest = get_latest_completed_fg_bucket()
    if latest is None:
        return

    cycle_key, fg_change = latest
    last_processed = state.get("last_processed_cycle")
    if last_processed and cycle_key <= last_processed:
        return

    market_price = get_btc_price()
    if market_price is None:
        print("Cannot process cycle: BTC price unavailable; will retry.")
        return

    state["last_fg_change"] = fg_change
    state["last_check"] = datetime.now(timezone.utc).isoformat()

    threshold = float(state.get("signal_threshold", DEFAULT_SIGNAL_THRESHOLD))
    valid_signal = abs(fg_change) >= threshold
    new_direction = ("SHORT" if fg_change < 0 else "LONG") if valid_signal else None
    existing = state.get("position")
    carry_enabled = bool(state.get("carry_forward_same_direction", False))

    # Carry only while the bot is enabled and the new signal agrees with the
    # existing position. SL/TP monitoring continues independently between cycles.
    if (existing and state.get("enabled") and carry_enabled
            and new_direction is not None
            and new_direction == existing.get("direction")):
        with state_lock:
            existing["cycle_key"] = cycle_key
            existing["last_carried_at"] = datetime.now(timezone.utc).isoformat()
            existing["carried_cycles"] = int(existing.get("carried_cycles", 0)) + 1
            state["last_processed_cycle"] = cycle_key
            save_state()
        send_telegram(
            f"<b>Position carried forward</b>\n"
            f"Direction: {new_direction}\n"
            f"New signal cycle: {format_ist(cycle_key)}\n"
            f"F&amp;G change: {fg_change:+.2f}\n"
            f"Original entry: ${float(existing['entry_price']):,.2f}\n"
            f"Original SL/TP remain unchanged."
        )
        return

    # No carry, opposite signal, neutral signal, or bot disabled: close any
    # existing position at this boundary before considering a new entry.
    if state.get("position"):
        close_trade("TIME", market_price)

    if not state.get("enabled"):
        with state_lock:
            state["last_processed_cycle"] = cycle_key
            save_state()
        send_telegram(
            f"Completed cycle {format_ist(cycle_key)}. Existing position closed at TIME. "
            f"New trade skipped because bot is disabled. F&amp;G change: {fg_change:+.2f}"
        )
        return

    if not valid_signal:
        with state_lock:
            state["last_processed_cycle"] = cycle_key
            save_state()
        send_telegram(
            f"Completed cycle {format_ist(cycle_key)}: F&amp;G change {fg_change:+.2f} "
            f"is below threshold ±{threshold:.2f}; no trade opened."
        )
        return

    open_trade(new_direction, market_price, cycle_key)


def migrate_legacy_state():
    """
    The previous bot did not persist a UTC cycle key. If an old state file has
    last_check, treat the latest completed bucket as already handled on upgrade
    so a restart does not duplicate a signal. Keep any existing position open.
    """
    if state.get("last_processed_cycle") or not state.get("last_check"):
        return

    latest = get_latest_completed_fg_bucket()
    if latest is None:
        return

    cycle_key, _ = latest
    state["last_processed_cycle"] = cycle_key
    if state.get("position"):
        state["position"].setdefault("cycle_key", cycle_key)
    save_state()
    print(f"Migrated legacy state; cycle {cycle_key} marked as already handled.")


def main():
    register_telegram_commands()
    migrate_legacy_state()
    print("F&G Paper Trading Bot started")
    send_telegram(
        "F&amp;G Paper Trading Bot started. "
        "Entries and direction changes use the original completed UTC 6-hour F&G calculation. Carry-forward is "
        f"{'ON' if state.get('carry_forward_same_direction', False) else 'OFF'}. "
        "Use /help for commands."
    )

    if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
        threading.Thread(target=telegram_poller, daemon=True).start()

    last_price_check = 0.0
    last_cycle_check = 0.0

    while True:
        try:
            now_mono = time.monotonic()

            # Check the F&G API once per minute, not on every short main-loop pass.
            # A cycle is only processed if its completed UTC bucket is new.
            if now_mono - last_cycle_check >= 60:
                process_new_completed_cycle()
                last_cycle_check = now_mono

            # Monitor SL/TP/trailing independently of new-entry enablement.
            if state.get("position") and now_mono - last_price_check >= PRICE_CHECK_SECONDS:
                check_open_position()
                last_price_check = now_mono

        except Exception as exc:
            print("Main loop error:", exc)

        time.sleep(MAIN_LOOP_SECONDS)


if __name__ == "__main__":
    main()
