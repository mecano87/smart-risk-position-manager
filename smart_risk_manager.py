"""
Smart Risk Position Manager for MT5
=====================================
Automatically manages open positions:
  - Moves SL to breakeven once trade is in profit by X pips
  - Applies ATR-based trailing stop
  - Closes partial volume at TP1, lets rest run to TP2
  - Enforces daily max loss limit (circuit breaker)
  - Sends Telegram alert on every action

IMPORTANT NOTE ON DEPLOYMENT:
This script manages positions via the Python MT5 API from an external process.
For maximum reliability, run it on a VPS with stable internet.
As an additional safety layer, keep native SL orders active on your EA —
this script optimizes exits but your hard SL remains the last line of defense.

Author: Mohammed Ryiadh
"""

import MetaTrader5 as mt5
import requests
import time
import numpy as np
from datetime import datetime, date
from dataclasses import dataclass, field
from typing import Optional


# ─── Configuration ────────────────────────────────────────────────────────────

MT5_LOGIN    = 0
MT5_PASSWORD = ""
MT5_SERVER   = ""

TELEGRAM_TOKEN   = "YOUR_BOT_TOKEN"
TELEGRAM_CHAT_ID = "YOUR_CHAT_ID"

# Breakeven settings
BE_TRIGGER_PIPS = 20    # move SL to BE after this many pips in profit
BE_OFFSET_PIPS  = 2     # SL placed this many pips beyond entry (not exactly entry)

# Trailing stop settings
TRAIL_ATR_MULT  = 1.5   # trail distance = ATR × this multiplier
ATR_PERIOD      = 14
TRAIL_TIMEFRAME = mt5.TIMEFRAME_H1

# Partial close (TP1) settings
TP1_RATIO       = 0.5   # fraction of position to close at TP1
TP1_RR          = 1.0   # TP1 at 1:1 risk-reward

# Circuit breaker
MAX_DAILY_LOSS_USD = 200.0    # pause management if daily loss exceeds this
CB_CLOSE_ALL       = False    # set True to close ALL positions when CB triggers

CHECK_INTERVAL_SEC = 10       # management loop interval

# ──────────────────────────────────────────────────────────────────────────────


def send_telegram(token: str, chat_id: str, msg: str) -> None:
    if not token or "YOUR_BOT" in token:
        print(f"[TG] {msg[:80]}")
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": msg, "parse_mode": "HTML"},
            timeout=8,
        )
    except Exception:
        pass


def get_filling_mode(symbol: str) -> int:
    """
    Detect the filling mode supported by the broker for this symbol.
    MT5 brokers vary: some support FOK, some IOC, some only RETURN.
    This prevents order rejection due to wrong filling type.
    """
    info = mt5.symbol_info(symbol)
    if info is None:
        return mt5.ORDER_FILLING_RETURN
    filling = info.filling_mode
    # filling_mode is a bitmask: bit0=FOK, bit1=IOC
    if filling & 1:    # SYMBOL_FILLING_FOK supported
        return mt5.ORDER_FILLING_FOK
    if filling & 2:    # SYMBOL_FILLING_IOC supported
        return mt5.ORDER_FILLING_IOC
    return mt5.ORDER_FILLING_RETURN


def get_atr(symbol: str, period: int, tf: int) -> Optional[float]:
    rates = mt5.copy_rates_from_pos(symbol, tf, 0, period + 5)
    if rates is None or len(rates) < period + 1:
        return None
    h  = np.array([r["high"]  for r in rates])
    lo = np.array([r["low"]   for r in rates])
    c  = np.array([r["close"] for r in rates])
    tr = np.maximum.reduce([
        h[1:] - lo[1:],
        np.abs(h[1:] - c[:-1]),
        np.abs(lo[1:] - c[:-1]),
    ])
    return float(tr[-period:].mean())


def pip_value(symbol: str) -> float:
    info = mt5.symbol_info(symbol)
    if info is None:
        return 0.0001
    # JPY pairs have point = 0.001; most others 0.00001
    # 1 pip = 10 points for most symbols
    return info.point * 10


@dataclass
class ManagedPosition:
    ticket:         int
    symbol:         str
    direction:      int     # mt5.ORDER_TYPE_BUY or ORDER_TYPE_SELL
    entry_price:    float
    initial_sl:     float
    initial_volume: float
    be_done:        bool = False
    tp1_closed:     bool = False


class SmartRiskManager:
    def __init__(self):
        self.managed:  dict[int, ManagedPosition] = {}
        self.cb_active = False
        self.session_start_balance: Optional[float] = None

    # ── MT5 order operations ──────────────────────────────────────────────────

    def _modify_sl(self, ticket: int, new_sl: float) -> bool:
        pos = mt5.positions_get(ticket=ticket)
        if not pos:
            return False
        p = pos[0]
        req = {
            "action":   mt5.TRADE_ACTION_SLTP,
            "position": ticket,
            "symbol":   p.symbol,
            "sl":       new_sl,
            "tp":       p.tp,
        }
        result = mt5.order_send(req)
        if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
            code = result.retcode if result else "None"
            print(f"[ModifySL] Failed for #{ticket}: retcode={code}")
            return False
        return True

    def _partial_close(self, ticket: int, volume: float) -> bool:
        pos = mt5.positions_get(ticket=ticket)
        if not pos:
            return False
        p    = pos[0]
        tick = mt5.symbol_info_tick(p.symbol)
        if tick is None:
            return False

        order_type = (mt5.ORDER_TYPE_SELL if p.type == mt5.ORDER_TYPE_BUY
                      else mt5.ORDER_TYPE_BUY)
        price      = tick.bid if order_type == mt5.ORDER_TYPE_SELL else tick.ask
        filling    = get_filling_mode(p.symbol)

        req = {
            "action":       mt5.TRADE_ACTION_DEAL,
            "symbol":       p.symbol,
            "volume":       round(volume, 2),
            "type":         order_type,
            "position":     ticket,
            "price":        price,
            "deviation":    20,
            "type_filling": filling,
        }
        result = mt5.order_send(req)
        if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
            code = result.retcode if result else "None"
            print(f"[PartialClose] Failed for #{ticket}: retcode={code}")
            return False
        return True

    def _close_all_positions(self) -> None:
        positions = mt5.positions_get()
        if not positions:
            return
        for p in positions:
            self._partial_close(p.ticket, p.volume)

    # ── Position management logic ─────────────────────────────────────────────

    def _register_new_positions(self) -> None:
        positions = mt5.positions_get()
        if not positions:
            return
        for p in positions:
            if p.ticket not in self.managed:
                self.managed[p.ticket] = ManagedPosition(
                    ticket         = p.ticket,
                    symbol         = p.symbol,
                    direction      = p.type,
                    entry_price    = p.price_open,
                    initial_sl     = p.sl,
                    initial_volume = p.volume,
                )
                print(f"[Manager] Registered #{p.ticket} {p.symbol}")

    def _manage(self, p, mp: ManagedPosition) -> None:
        pv     = pip_value(p.symbol)
        is_buy = (mp.direction == mt5.ORDER_TYPE_BUY)
        tick   = mt5.symbol_info_tick(p.symbol)
        if tick is None:
            return
        current = tick.bid if is_buy else tick.ask

        profit_pips  = ((current - mp.entry_price) / pv if is_buy
                        else (mp.entry_price - current) / pv)
        sl_dist_pips = abs(mp.entry_price - mp.initial_sl) / pv if mp.initial_sl else 0

        # ── 1. Breakeven ──────────────────────────────────────────
        if not mp.be_done and profit_pips >= BE_TRIGGER_PIPS and sl_dist_pips > 0:
            offset = BE_OFFSET_PIPS * pv
            new_sl = mp.entry_price + offset if is_buy else mp.entry_price - offset
            if self._modify_sl(p.ticket, new_sl):
                mp.be_done = True
                print(f"[Manager] BE set #{p.ticket} → {new_sl:.5f}")
                send_telegram(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID,
                    f"🔒 <b>Breakeven set</b>\n"
                    f"#{p.ticket} {p.symbol} — SL → {new_sl:.5f}")

        # ── 2. TP1 partial close ──────────────────────────────────
        if not mp.tp1_closed and sl_dist_pips > 0:
            if profit_pips >= sl_dist_pips * TP1_RR:
                close_vol = round(p.volume * TP1_RATIO, 2)
                if close_vol >= 0.01 and self._partial_close(p.ticket, close_vol):
                    mp.tp1_closed = True
                    print(f"[Manager] TP1 partial close #{p.ticket} {close_vol} lot(s)")
                    send_telegram(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID,
                        f"💰 <b>TP1 partial close</b>\n"
                        f"#{p.ticket} {p.symbol} — closed {close_vol} lot(s) @ {current:.5f}")

        # ── 3. ATR trailing stop ──────────────────────────────────
        atr = get_atr(p.symbol, ATR_PERIOD, TRAIL_TIMEFRAME)
        if atr and atr > 0:
            trail = atr * TRAIL_ATR_MULT
            new_sl = current - trail if is_buy else current + trail

            # Only tighten SL, never widen it, and only after breakeven
            if mp.be_done:
                current_sl = p.sl or (0 if is_buy else 1e9)
                should_update = (is_buy  and new_sl > current_sl) or \
                                (not is_buy and new_sl < current_sl)
                if should_update:
                    if self._modify_sl(p.ticket, new_sl):
                        print(f"[Manager] Trail #{p.ticket} → {new_sl:.5f}")

    # ── Circuit breaker ───────────────────────────────────────────────────────

    def _check_circuit_breaker(self) -> bool:
        if self.cb_active:
            return True
        account = mt5.account_info()
        if not account or not self.session_start_balance:
            return False
        daily_loss = self.session_start_balance - account.equity
        if daily_loss >= MAX_DAILY_LOSS_USD:
            self.cb_active = True
            msg = (f"🚨 <b>CIRCUIT BREAKER TRIGGERED</b>\n"
                   f"Daily loss: <b>${daily_loss:.2f}</b> ≥ limit ${MAX_DAILY_LOSS_USD}\n"
                   f"Trade management PAUSED.")
            print(f"[CB] TRIGGERED — daily loss ${daily_loss:.2f}")
            send_telegram(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, msg)
            if CB_CLOSE_ALL:
                self._close_all_positions()
                send_telegram(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID,
                              "🚨 All positions CLOSED by circuit breaker.")
            return True
        return False

    # ── Main loop ─────────────────────────────────────────────────────────────

    def run(self) -> None:
        account = mt5.account_info()
        if account:
            self.session_start_balance = account.balance
        print(f"[Manager] Started. Balance: ${account.balance:,.2f}")
        send_telegram(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID,
                      f"✅ <b>Risk Manager started</b>\nBalance: ${account.balance:,.2f}")

        while True:
            try:
                if not self._check_circuit_breaker():
                    self._register_new_positions()
                    positions = mt5.positions_get() or []

                    for p in positions:
                        if p.ticket in self.managed:
                            self._manage(p, self.managed[p.ticket])

                    # Remove closed positions from tracking
                    open_tickets = {p.ticket for p in positions}
                    for t in list(self.managed):
                        if t not in open_tickets:
                            del self.managed[t]

            except Exception as e:
                print(f"[Manager] Loop error: {e}")

            time.sleep(CHECK_INTERVAL_SEC)


def main():
    if not mt5.initialize():
        print(f"[Error] MT5 init failed: {mt5.last_error()}")
        return
    if MT5_LOGIN:
        mt5.login(MT5_LOGIN, MT5_PASSWORD, MT5_SERVER)

    manager = SmartRiskManager()
    try:
        manager.run()
    except KeyboardInterrupt:
        print("\n[Manager] Stopped.")
        send_telegram(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID,
                      "🔴 <b>Risk Manager stopped.</b>")
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    main()
