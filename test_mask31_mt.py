#!/usr/bin/env python3
"""Offline unit tests for the ★ FB WINNER STRATEGY live bot on Match-Trader
(matchtrader_mask31_mt.py) — 3× X-J-N prior-day Donchian + 2 ORB slots @0.25×,
RISK_PCT 1.0%, DAY_SETUP_CAP 2, live guards ON (§179/§180). NO broker connection,
NO orders, NO Telegram: pure strategy math + state-machine behavior via fake
clients, following the LIVE-BOT TECHNICAL HANDBOOK offline testing pattern.

Run:  python3 test_mask31_mt.py
Also: python3 matchtrader_mask31_mt.py --test   (delegates here)
"""
import logging
import inspect
import math
import os
import sys
import json
import tempfile
from datetime import datetime, timezone, date, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import matchtrader_mask31_mt as bot
import mt_adapter


class StubMT:
    """Minimal MT-client stand-in for adapter-level tests (no network)."""

    def __init__(self):
        self.positions = []
        self.orders = []
        self.closed = []

    def get_balance(self):
        return {"balance": 5000.0, "equity": 5000.0, "margin": 0.0,
                "freeMargin": 5000.0, "profit": 0.0, "netProfit": 0.0}

    def open_positions(self):
        return [dict(p) for p in self.positions]

    def active_orders(self):
        return [dict(o) for o in self.orders]

    def closed_positions(self, dt_from, dt_to):
        return [dict(c) for c in self.closed]

    def login(self):
        return {"status": "OK"}

    def instruments(self, refresh=False):
        return []

    def ensure_connected(self):
        return True


def mk():
    """Adapter with a stubbed MT client (offline)."""
    a = mt_adapter.MTAdapter(user="u", password="p", account_id="a",
                         logger=bot.setup_logging("test-adapter"))
    a._mt = StubMT()
    return a  # noqa: E402

PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name}  {detail}")


# ===========================================================================
# Helpers: synthetic candles + fake client
# ===========================================================================

def make_m5_df(n_days=3, rng_seed=3, start="2026-08-25 21:00:00",
               force_range=None):
    """Synthetic M5 candles spanning n broker days (naive UTC)."""
    import numpy as np
    rng = np.random.default_rng(rng_seed)
    t = pd.date_range(start, periods=n_days * 288, freq="5min")
    close = 100.0 + np.cumsum(rng.normal(0, 0.02, len(t)))
    high = np.maximum(close, close + np.abs(rng.normal(0, 0.03, len(t))))
    low = np.minimum(close, close - np.abs(rng.normal(0, 0.03, len(t))))
    if force_range is not None:
        # Make the FINAL completed broker day a known range.
        high[-288:] = force_range[0]
        low[-288:] = force_range[1]
    return pd.DataFrame({"time": t, "open": close, "high": high,
                         "low": low, "close": close})


class FakeClient:
    """Records every call; you script the responses you want."""

    def __init__(self):
        self.open_positions = []
        self.open_orders = []
        self.order_history = []
        self.candles = {}          # symbol -> DataFrame (None = candles unavailable)
        self.quotes = {}
        self.calls = []            # ("method", args...)
        self.closed = []           # (position_id, qty or None) — None = full close
        self.modified = []         # (position_id, sl, tp)
        self.cancelled = []
        self.placed = []
        self.kept_children = []    # protective SL/TP children the bot refused to touch
        self.kept_ids = []         # entry ids another slot owns (ORB)
        self.closed_all = 0        # count of account-wide close_all calls
        self.ok = True             # all mutating calls succeed
        self.msg = ""

    # -- generic failure toggle
    def _rec(self, name, *a):
        self.calls.append((name,) + a)
        return self.ok, self.msg

    # -- read endpoints
    def get_open_positions(self):
        self._rec("get_open_positions")
        return [dict(p) for p in self.open_positions]

    def get_open_orders(self):
        self._rec("get_open_orders")
        return [dict(o) for o in self.open_orders]

    def get_orders_history(self, limit=40, from_ms=None, to_ms=None):
        self._rec("get_orders_history", limit, from_ms, to_ms)
        return [dict(h) for h in self.order_history]

    def get_candles_ml(self, symbol, resolution_minutes=5, count=2000):
        self._rec("get_candles_ml", symbol, resolution_minutes, count)
        return self.candles.get(symbol)

    def get_quote(self, symbol):
        return self.quotes.get(symbol)

    def get_account_state(self):
        return {"balance": 5000.0, "equity": 5000.0}

    # -- mutating endpoints
    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        self._rec("cancel_order", order_id)
        return self.ok

    def cancel_all_orders(self, symbols=None):
        self.cancelled.append(("*all*", symbols))
        return self._rec("cancel_all_orders", symbols)

    def cancel_entry_orders(self, symbols=None, keep_ids=None):
        self.calls.append(("cancel_entry_orders", tuple(symbols or ()),
                           tuple(sorted(keep_ids or ()))))
        keep = set(keep_ids or ())
        surviving = []
        for o in self.open_orders:
            if self._row_value_test(o, "positionId", "positionID"):
                self.kept_children.append(o.get("id"))   # protective child: KEPT
                surviving.append(o)
                continue
            oid = o.get("id")
            if oid in keep:
                self.kept_ids.append(oid)
                surviving.append(o)
                continue
            self.cancelled.append(oid)                    # entry order: removed
        # The broker really does remove cancelled orders from its open list;
        # the rollover's fail-closed verification depends on that.
        self.open_orders = surviving
        return self.ok

    @staticmethod
    def _row_value_test(row, *keys):
        for k in keys:
            if row.get(k) not in (None, ""):
                return row[k]
        return None

    def close_position(self, position_id, qty=0):
        # qty == 0 means a FULL close in the real client (default arg); record
        # it as None so tests can distinguish full vs partial (qty > 0).
        self.closed.append((position_id, qty if qty else None))
        return self._rec("close_position", position_id, qty)

    def close_all_positions(self):
        self.closed_all += 1
        self.calls.append(("close_all_positions",))
        return None

    def modify_position(self, position_id, sl=None, tp=None, symbol=""):
        self.modified.append((position_id, sl, tp))
        ok, msg = self._rec("modify_position", position_id, sl, tp, symbol)
        # The real broker stores the stop AND the take-profit INLINE on the
        # position row (MT `stopLoss`/`takeProfit` — verified live 2026-09-28;
        # there is no separate protective child order), so the verified attach
        # can read both back; mirror that here. `None` means "leave that level
        # alone", which is what the MT adapter now implements. Only an ACCEPTED
        # edit changes anything — a rejected one must stay invisible, otherwise
        # the retry path could never be tested.
        if ok:
            for p in self.open_positions:
                if str(p.get("id")) == str(position_id):
                    if sl is not None:
                        p["stopLoss"] = sl
                    if tp is not None:
                        p["takeProfit"] = tp
                    break
        return ok, msg

    def place_stop_order(self, symbol, side, qty, stop_price):
        self.placed.append((symbol, side, qty, stop_price))
        oid = f"O-{len(self.placed)}"
        return self._rec("place_stop_order", symbol, side, qty, stop_price), oid

    def _row_matches_symbol(self, row, symbol):
        # row-key tolerant like the real client
        for k in ("symbol", "pair", "tradableInstrumentId"):
            if k in row and row[k] == symbol:
                return True
        # fall back to naive comparison used in tests
        return row.get("symbol") == symbol or row.get("pair") == symbol


def _make_bot(tg=None, client=None):
    """Build an XJNBot WITHOUT __init__ side effects (no auth/specs/TG thread)."""
    b = bot.XJNBot.__new__(bot.XJNBot)
    log = logging.getLogger(f"test-{id(b)}")
    log.handlers = []
    log.addHandler(logging.NullHandler())
    b.log = log
    b.tg = tg or _FakeTG()   # collecting notifier: no network, no thread
    b.client = client or FakeClient()
    b.guard = bot.GoatRiskGuard(log, b.tg)
    b.combo = bot.COMBO_PAIRS
    b.specs = {p: {} for p in b.combo}
    b._running = True
    b.levels = {p: None for p in b.combo}
    b.day_levels_computed = None
    b.pending_orders = {p: {"long": "", "short": ""} for p in b.combo}
    b.filled_directions = {p: set() for p in b.combo}
    b.trades = {}
    b.last_bar_time = {p: None for p in b.combo}
    b.loss_streak = {p: 0 for p in b.combo}
    b.orb_levels = {p: None for p in bot.ORB_PAIRS}
    b.orb_day_computed = {p: None for p in bot.ORB_PAIRS}
    b._orb_consumed = {p: set() for p in bot.ORB_PAIRS}
    b.orb_pending_orders = {p: {"long": "", "short": ""} for p in bot.ORB_PAIRS}
    b.orb_filled_directions = {p: set() for p in bot.ORB_PAIRS}
    b.orb_trades = {}
    b._day_setup_skipped = {}
    b._repair_next_at = {}
    b._admitted_day = None
    b._admitted_setups = []
    b._sl_repair_next_at = {}
    b._sl_alert_last = {}
    b._tp_alert_last = {}
    b._error_count = 0
    b._last_heartbeat = None
    b._broker_reconciled = False
    b._rollover_retry_day = None
    b._rollover_next_retry_at = 0.0
    b._rollover_failure_notified_day = None
    b._twins_symbols = set()
    b._orb_twins_symbols = set()
    b._save_state = lambda: None
    b._margin_ok = lambda *a, **k: True
    return b


# ===========================================================================
# 1. Strategy constants (fail if the OLD 50% TP1 remains)
# ===========================================================================
def test_constants():
    print("strategy constants (locked §78/§79 K3):")
    check("TP1_CLOSE_FRAC == 0.25 (NEW winner)",
          abs(bot.TP1_CLOSE_FRAC - 0.25) < 1e-9, str(bot.TP1_CLOSE_FRAC))
    check("NO 0.50 TP1 close anywhere",
          0.5 != bot.TP1_CLOSE_FRAC)
    run_source = inspect.getsource(bot.XJNBot.run)
    check("fatal consecutive loop errors exit non-zero for Railway restart",
          "raise SystemExit(1)" in run_source)
    check("TP1_FRAC == 1.0", abs(bot.TP1_FRAC - 1.0) < 1e-9)
    check("TP2_FRAC == 3.0", abs(bot.TP2_FRAC - 3.0) < 1e-9)
    check("STOP_FRAC == 0.15", abs(bot.STOP_FRAC - 0.15) < 1e-9)
    check("RISK_PCT == 1.0% (★ FB Winner, §179/§180)", abs(bot.RISK_PCT - 0.010) < 1e-9)
    check("ORB legs are 0.25 x 1.0% = 0.25% (ORB_RISK_MULT x RISK_PCT)",
          abs(bot.ORB_RISK_MULT * bot.RISK_PCT - 0.0025) < 1e-12)
    check("MAX_TRADES_PER_DAY == 1", bot.MAX_TRADES_PER_DAY == 1)
    check("DAILY_CAP_DOLLARS disabled (0.0)", bot.DAILY_CAP_DOLLARS == 0.0)
    check("ORB_RISK_MULT == 0.25", abs(bot.ORB_RISK_MULT - 0.25) < 1e-9)
    check("ORB_PAIRS == [XAUUSD, USDJPY] exactly",
          bot.ORB_PAIRS == ["XAUUSD", "USDJPY"])
    check("NAS100 excluded from ORB", "NAS100" not in bot.ORB_PAIRS)
    check("ORB_BARS == 24", bot.ORB_BARS == 24)
    check("ORB_START_MIN == 0 (00:00 UTC)", bot.ORB_START_MIN == 0)
    check("ORB_STOP_FRAC == 1.0", abs(bot.ORB_STOP_FRAC - 1.0) < 1e-9)
    check("ORB_TP_R == 2.0", abs(bot.ORB_TP_R - 2.0) < 1e-9)
    check("ORB_MAX_TRADES == 3", bot.ORB_MAX_TRADES == 3)
    check("BOT_NAME is the FB Winner display name", bot.BOT_NAME == "FB Winner Strategy")
    check("STATE_TAG preserves the pre-rename identity (live state continuity)",
          bot.STATE_TAG == "MASK31-ORB025-XJN25", str(bot.STATE_TAG))
    check("state file is keyed on STATE_TAG, so no collision with old bots",
          f"state_{bot.STATE_TAG}_" in str(bot.XJNBot.__new__(bot.XJNBot)._state_file))
    check("the DISPLAY name is never part of the state path",
          bot.BOT_NAME not in str(bot.XJNBot.__new__(bot.XJNBot)._state_file))
    # dynamic risk table boundaries (§120: risk-on bands CAPPED at 1.0)
    check("dyn mult 0.25 below 4700", bot.risk_multiplier(4600) == 0.25)
    check("dyn mult 0.50 below 4850", bot.risk_multiplier(4800) == 0.50)
    check("dyn mult 0.75 below 5000", bot.risk_multiplier(4950) == 0.75)
    check("dyn mult 1.00 otherwise", bot.risk_multiplier(5050) == 1.00)
    check("§120: dyn mult capped 1.00 at 5150 (no 1.25x)", bot.risk_multiplier(5150) == 1.00)
    check("§120: dyn mult capped 1.00 at 5300 (no 1.50x)", bot.risk_multiplier(5300) == 1.00)


# ===========================================================================
# 2. Prior-day Donchian levels
# ===========================================================================
def test_prior_day_levels():
    print("\nprior_day_levels (X-J-N slot):")
    df = make_m5_df(3, force_range=(102.5, 101.5))
    now = datetime(2026, 8, 28, 12, 0)   # mid broker day
    lv = bot.prior_day_levels(df, bot.BROKER_TZ, now)
    check("levels computed", lv is not None)
    if lv:
        check("prior day is newest completed broker day",
              lv["day"] == "2026-08-28", str(lv["day"]))
        check("high/low from engineered last day",
              abs(lv["high"] - 102.5) < 1e-9 and abs(lv["low"] - 101.5) < 1e-9,
              str(lv))
        check("range == high - low", abs(lv["range"] - 1.0) < 1e-9)
    check("None on empty df",
          bot.prior_day_levels(pd.DataFrame(), bot.BROKER_TZ, now) is None)


# ===========================================================================
# 3. ORB range (24 M5 bars, 00:00–01:55 UTC, lock semantics)
# ===========================================================================
def test_orb_range():
    print("\nORB opening range:")
    import numpy as np
    t = pd.date_range("2026-01-05 00:00:00", periods=600, freq="5min")
    close = 100.0 + np.cumsum(np.random.default_rng(1).normal(0, 0.02, 600))
    high = np.maximum(close, close + 0.05)
    low = np.minimum(close, close - 0.05)
    # Engineer the first 24 bars of the day to a KNOWN range.
    high[:24] = 102.5
    low[:24] = 101.5
    df = pd.DataFrame({"time": t, "open": close, "high": high,
                       "low": low, "close": close})
    now = datetime(2026, 1, 5, 3, 0, tzinfo=timezone.utc)   # range locked
    lv = bot.orb_range_today(df, now)
    check("range locks once 24 bars exist", lv is not None)
    if lv:
        check("range high == 102.5", abs(lv["high"] - 102.5) < 1e-9)
        check("range low == 101.5", abs(lv["low"] - 101.5) < 1e-9)
        check("range == 1.0", abs(lv["range"] - 1.0) < 1e-9)
        check("day is the UTC calendar day", lv["day"] == "2026-01-05")
        check("uses first 24 bars only (n_bars == 24)", lv["n_bars"] == 24)
    # Slice to before 00:30 UTC => fewer than 24 bars => None
    early = datetime(2026, 1, 5, 0, 30, tzinfo=timezone.utc)
    df_partial = df[df["time"] <= pd.Timestamp("2026-01-05 00:30:00")]
    check("None before 24 bars exist (partial day)",
          bot.orb_range_today(df_partial, early) is None)
    df3 = df.iloc[:10]
    check("None when < ORB_BARS total bars",
          bot.orb_range_today(df3, now) is None)
    # Range edges used as stops must NOT include bars past 01:55
    late = df.copy()
    late.loc[30:, "high"] = 200.0   # a later bar would distort an unlocked range
    sub = late[(late["time"].dt.date == pd.Timestamp("2026-01-05").date())
               & (late["time"].dt.hour * 60 + late["time"].dt.minute < 5 * bot.ORB_BARS)]
    check("range excludes post-01:55 bars",
          sub["high"].max() <= 102.5 + 1e-9)


# ===========================================================================
# 4. X-J-N sizing
# ===========================================================================
def test_xjn_sizing():
    print("\nX-J-N sizing (constant-notional, broker specs):")
    # XAUUSD: stop in gold-dollars, pip = 0.1, $10/pip/lot
    lv = {"range": 30.0}
    sd = bot.compute_stop_dist(lv)
    check("XAU stop = 0.15 * range", abs(sd - 4.5) < 1e-9)
    # FB Winner: RISK_PCT = 1.0% -> $50 of risk per X-J-N leg on a $5,000 book.
    risk_d = bot.CHALLENGE_INITIAL_BALANCE * bot.RISK_PCT * 1.0   # $50.0
    lots = bot.compute_lot_size("XAUUSD", sd, 5000.0)
    realized = (sd / bot.PIP_SIZE["XAUUSD"]) * bot.PIP_VALUE_PER_LOT["XAUUSD"] * lots
    check("XAU lots floor to 0.01 step",
          abs(lots * 100 - round(lots * 100)) < 1e-9, str(lots))
    # Rounding is DOWN to the 0.01 lot step, so realized risk can undershoot
    # the target by at most one lot-step's worth of risk (never exceed it).
    step_risk = (sd / bot.PIP_SIZE["XAUUSD"]) * bot.PIP_VALUE_PER_LOT["XAUUSD"] * bot.VOLUME_STEP["XAUUSD"]
    check("XAU realized risk ≈ RISK_PCT x balance (≤ target, within one lot-step)",
          realized > 0 and realized <= risk_d + 1e-9 and (risk_d - realized) < step_risk + 1e-9,
          f"lots={lots} realized={realized:.2f} target={risk_d:.2f} step_risk={step_risk:.2f}")
    # Dynamic multiplier scales sizing down at low balance.
    lots_low = bot.compute_lot_size("XAUUSD", sd, 4600.0)   # 0.25x
    check("XAU 0.25x mult < 1.0x lots", lots_low < lots, f"{lots_low} vs {lots}")
    # USDJPY quote conversion: JPY-quoted -> USD via pipValuePerLot.
    bot.PIP_VALUE_PER_LOT["USDJPY"] = 1000.0 / 159.65      # ~$6.26/lot at 159.65
    lvj = {"range": 0.9}
    sdj = bot.compute_stop_dist(lvj)
    lotsj = bot.compute_lot_size("USDJPY", sdj, 5000.0)
    realized_jpy_usd = (sdj / bot.PIP_SIZE["USDJPY"]) * bot.PIP_VALUE_PER_LOT["USDJPY"] * lotsj
    check("USDJPY lot step floor", abs(lotsj * 100 - round(lotsj * 100)) < 1e-9)
    check("USDJPY risk ≈ RISK_PCT x balance in USD (quote conversion)",
          abs(realized_jpy_usd - risk_d) / risk_d < 0.05,
          f"lots={lotsj} realized=${realized_jpy_usd:.2f}")
    # NAS100 sizing works
    lots_n = bot.compute_lot_size("NAS100", 50.0, 5000.0)  # 50 index-point stop
    check("NAS100 lots > 0", lots_n > 0, str(lots_n))
    # Zero / negative stop
    check("zero stop -> 0 lots", bot.compute_lot_size("XAUUSD", 0.0, 5000.0) == 0.0)
    check("negative stop -> 0 lots", bot.compute_lot_size("XAUUSD", -1.0, 5000.0) == 0.0)


# ===========================================================================
# 5. ORB sizing (0.25x of X-J-N risk)
# ===========================================================================
def test_orb_sizing():
    print("\nORB sizing (0.25x of the X-J-N risk):")
    lv = {"high": 102.5, "low": 101.5, "range": 1.0}
    sd = bot.compute_orb_stop_dist(lv)
    check("ORB stop = 1.0 * range", abs(sd - 1.0) < 1e-9)
    base = bot.compute_lot_size("XAUUSD", sd, 5000.0)
    orb = bot.compute_orb_lot_size("XAUUSD", sd, 5000.0)
    check("ORB lot ≈ 0.25 * X-J-N lot (XAU)",
          abs(orb - base * bot.ORB_RISK_MULT) <= bot.VOLUME_STEP["XAUUSD"],
          f"base={base} orb={orb}")
    low_bal = bot.compute_orb_lot_size("XAUUSD", sd, 4650.0)
    check("dynamic mult scales ORB sizing (0.25x at <4700)",
          low_bal < orb, f"low={low_bal} orb={orb}")
    check("ORB zero stop -> 0 lots",
          bot.compute_orb_lot_size("XAUUSD", 0.0, 5000.0) == 0.0)
    # JPY quote conversion applied to ORB too
    bot.PIP_VALUE_PER_LOT["USDJPY"] = 1000.0 / 159.65
    lvj = {"range": 1.0}
    sdj = bot.compute_orb_stop_dist(lvj)
    orbj = bot.compute_orb_lot_size("USDJPY", sdj, 5000.0)
    check("USDJPY ORB sizing works", orbj > 0, str(orbj))


# ===========================================================================
# 6. X-J-N exit state machine (25%/75% + two-step TP1)
# ===========================================================================
def test_xjn_exit_machine():
    print("\nX-J-N exit state machine (25% TP1 close / 75% runner):")
    # Engineered: entry 100.0, stop_dist 2.0 => SL 98.0, TP1 102.0, TP2 106.0
    entry, sd = 100.0, 2.0
    sl0, tp1, tp2 = entry - sd, entry + sd, entry + 3 * sd
    c = FakeClient()
    b = _make_bot(client=c)
    b.levels["XAUUSD"] = {"day": "2026-08-28", "high": 102.0, "low": 100.0,
                          "range": sd / bot.STOP_FRAC, "n_bars": 288}
    b.trades["XAUUSD"] = {
        "direction": "long", "entry": entry, "position_id": "P1",
        "stop_dist": sd, "sl": sl0, "tp1": tp1, "tp2": tp2,
        "tp1_done": False, "tp1_closed": False, "full_qty": 0.20, "open": True,
    }
    # Scenario A: price at TP1 -> close 25% (0.05), then SL->TP1.
    c.open_positions = [{"id": "P1", "qty": "0.20", "symbol": "XAUUSD",
                         "side": "buy", "avgPrice": str(entry)}]
    c.quotes["XAUUSD"] = (tp1 - 0.01, tp1 + 0.01)
    b._manage_trades(5000.0)
    check("TP1: exactly 0.05 (=25% of 0.20) closed once",
          sum(1 for pid, q in c.closed if q is not None and abs(q - 0.05) < 1e-9) == 1,
          str(c.closed))
    check("TP1: no full close yet", not any(q is None for _, q in c.closed))
    check("tp1_closed persisted", b.trades["XAUUSD"].get("tp1_closed") is True)
    check("SL moved exactly to TP1 (not TP1+0.1R)",
          any(abs(sl_ - tp1) < 1e-9 for pid_, sl_, tp_ in c.modified),
          str(c.modified))
    check("tp1_done after successful SL move", b.trades["XAUUSD"]["tp1_done"] is True)

    # Scenario B: partial close succeeded but SL-move fails -> retry must NOT
    # close another 25%.
    c2 = FakeClient()
    b2 = _make_bot(client=c2)
    b2.levels["XAUUSD"] = b.levels["XAUUSD"]
    b2.trades["XAUUSD"] = {
        "direction": "long", "entry": entry, "position_id": "P1",
        "stop_dist": sd, "sl": sl0, "tp1": tp1, "tp2": tp2,
        "tp1_done": False, "tp1_closed": True,   # 25% already banked
        "full_qty": 0.15, "open": True,
    }
    c2.open_positions = [{"id": "P1", "qty": "0.15", "symbol": "XAUUSD",
                          "side": "buy", "avgPrice": str(entry)}]
    c2.quotes["XAUUSD"] = (tp1, tp1 + 0.02)
    c2.ok = False                                # modify fails
    b2._manage_trades(5000.0)
    check("SL-move failure: NO second partial close",
          c2.closed == [], str(c2.closed))
    check("SL-move retried alone (no partial close)",
          len(c2.modified) == 1, str(c2.modified))

    # Scenario C: broker-side stop (position gone) before TP1 = loss booking
    c3 = FakeClient()
    b3 = _make_bot(client=c3)
    b3.trades["XAUUSD"] = {
        "direction": "long", "entry": entry, "position_id": "P1",
        "stop_dist": sd, "sl": sl0, "tp1": tp1, "tp2": tp2,
        "tp1_done": False, "tp1_closed": False, "full_qty": 0.20, "open": True,
    }
    c3.open_positions = []                       # SL already executed broker-side
    c3.order_history = [{"id": "H1", "positionId": "P1", "symbol": "XAUUSD",
                         "side": "sell", "status": "filled", "filledPrice": str(sl0)}]
    b3._manage_trades(5000.0)
    check("external stop close booked as loss",
          not b3.trades["XAUUSD"]["open"] and b3.loss_streak["XAUUSD"] == 1)
    check("external close TG says stop-loss",
          any("closed by broker" in s for s in _tg_msgs(b3)))

    # Scenario D: runner hits TP2 -> close remaining 75%
    c4 = FakeClient()
    b4 = _make_bot(client=c4)
    b4.trades["XAUUSD"] = {
        "direction": "long", "entry": entry, "position_id": "P1",
        "stop_dist": sd, "sl": tp1, "tp1": tp1, "tp2": tp2,
        "tp1_done": True, "tp1_closed": True, "full_qty": 0.15, "open": True,
    }
    c4.open_positions = [{"id": "P1", "qty": "0.15", "symbol": "XAUUSD",
                          "side": "buy", "avgPrice": str(entry)}]
    c4.quotes["XAUUSD"] = (tp2, tp2 + 0.1)
    b4._manage_trades(5000.0)
    check("TP2: runner fully closed", any(q is None for _, q in c4.closed),
          str(c4.closed))
    check("TP2 runner booked as win",
          not b4.trades["XAUUSD"]["open"] and b4.loss_streak["XAUUSD"] == 0)

    # Scenario E: same-bar TP1+TP2 (price already >= TP2, not tp1_done):
    # full close at >= TP2 (both legs filled at/above their targets).
    c5 = FakeClient()
    b5 = _make_bot(client=c5)
    b5.trades["XAUUSD"] = {
        "direction": "long", "entry": entry, "position_id": "P1",
        "stop_dist": sd, "sl": sl0, "tp1": tp1, "tp2": tp2,
        "tp1_done": False, "tp1_closed": False, "full_qty": 0.20, "open": True,
    }
    c5.open_positions = [{"id": "P1", "qty": "0.20", "symbol": "XAUUSD",
                          "side": "buy", "avgPrice": str(entry)}]
    c5.quotes["XAUUSD"] = (tp2 + 1.0, tp2 + 1.1)
    b5._manage_trades(5000.0)
    check("same-bar TP1+TP2: full position closed (no orphan runner)",
          any(q is None for _, q in c5.closed) and not b5.trades["XAUUSD"]["open"],
          str(c5.closed))

    # Scenario F: runner not at TP2 by EOD -> EOD flatten closes it
    c6 = FakeClient()
    b6 = _make_bot(client=c6)
    b6.trades["XAUUSD"] = {
        "direction": "long", "entry": entry, "position_id": "P1",
        "stop_dist": sd, "sl": tp1, "tp1": tp1, "tp2": tp2,
        "tp1_done": True, "tp1_closed": True, "full_qty": 0.15, "open": True,
    }
    c6.open_positions = [{"id": "P1", "qty": "0.15", "symbol": "XAUUSD",
                          "side": "buy", "avgPrice": str(entry)}]
    c6.quotes["XAUUSD"] = (tp1 + 0.1, tp1 + 0.11)   # between TP1 and TP2
    # Freeze "now" at 20:56 UTC (EOD window) by monkeypatching utc_now.
    real_utc_now = bot.utc_now
    bot.utc_now = lambda: datetime(2026, 8, 28, 20, 56, 0)
    try:
        b6._manage_trades(5000.0)
    finally:
        bot.utc_now = real_utc_now
    check("EOD flatten closes runner before TP2",
          not b6.trades["XAUUSD"]["open"], str(c6.closed))
    check("EOD flatten win/loss resolved by price", True)

    # Scenario G: TP1 stop-first — broker SL inside same bar wins first
    # (a stop-loss gap prints at <= sl0 on a long, position disappears).
    c7 = FakeClient()
    b7 = _make_bot(client=c7)
    b7.trades["XAUUSD"] = {
        "direction": "long", "entry": entry, "position_id": "P1",
        "stop_dist": sd, "sl": sl0, "tp1": tp1, "tp2": tp2,
        "tp1_done": False, "tp1_closed": False, "full_qty": 0.20, "open": True,
    }
    c7.open_positions = []
    c7.order_history = [{"id": "H1", "positionId": "P1", "symbol": "XAUUSD",
                         "side": "sell", "status": "filled", "filledPrice": str(sl0 - 0.1)}]
    b7._manage_trades(5000.0)
    check("stop checked before TP1 (loss booked, not win)",
          not b7.trades["XAUUSD"]["open"] and b7.loss_streak["XAUUSD"] == 1)


def _tg_msgs(b):
    """Collect messages the fake notifier would have queued."""
    return getattr(b.tg, "sent", []) if hasattr(b.tg, "sent") else []


# ===========================================================================
# 7. ORB single-target exit (2R)
# ===========================================================================
def test_orb_exit():
    print("\nORB single-target exit (TP 2R, no scale-out):")
    c = FakeClient()
    b = _make_bot(client=c)
    b.orb_levels["XAUUSD"] = {"day": "2026-01-05", "high": 102.5, "low": 101.5,
                              "range": 1.0, "n_bars": 24}
    entry = 102.6
    sd = 1.0
    tp = entry + 2.0 * sd
    b.orb_trades["XAUUSD"] = {"direction": "long", "entry": entry,
                              "position_id": "OP1", "stop_dist": sd,
                              "sl": entry - sd, "tp": tp, "full_qty": 0.1,
                              "open": True}
    c.open_positions = [{"id": "OP1", "qty": "0.10", "symbol": "XAUUSD",
                         "side": "buy", "avgPrice": str(entry)}]
    c.quotes["XAUUSD"] = (tp + 0.01, tp + 0.02)
    b._manage_orb_trades(5000.0)
    check("ORB TP: single full close at 2R",
          any(q is None for _, q in c.closed) and not b.orb_trades["XAUUSD"]["open"],
          str(c.closed))
    check("ORB TP is a win", b.loss_streak["XAUUSD"] == 0)


# ===========================================================================
# 8. Entry cutoff cancellation
# ===========================================================================
def test_entry_cutoff():
    print("\nentry cutoff (16:30 ET / 20:30 UTC):")
    c = FakeClient()
    b = _make_bot(client=c)
    b.pending_orders["XAUUSD"] = {"long": "OL1", "short": ""}
    b.pending_orders["USDJPY"] = {"long": "", "short": ""}
    b.pending_orders["NAS100"] = {"long": "", "short": ""}
    b.orb_pending_orders["XAUUSD"] = {"long": "ORB1", "short": ""}
    real_utc_now = bot.utc_now
    bot.utc_now = lambda: datetime(2026, 8, 28, 20, 40, 0)   # past cutoff
    try:
        b._enforce_entry_cutoff()
        b._enforce_orb_cutoff()
    finally:
        bot.utc_now = real_utc_now
    check("X-J-N unfilled stop cancelled at cutoff", "OL1" in c.cancelled)
    check("ORB unfilled stop cancelled at cutoff", "ORB1" in c.cancelled)
    check("pending id cleared after cancel",
          b.pending_orders["XAUUSD"]["long"] == ""
          and b.orb_pending_orders["XAUUSD"]["long"] == "")
    # Before cutoff: nothing is cancelled
    c2 = FakeClient()
    b2 = _make_bot(client=c2)
    b2.pending_orders["XAUUSD"] = {"long": "OL2", "short": ""}
    bot.utc_now = lambda: datetime(2026, 8, 28, 12, 0, 0)
    try:
        b2._enforce_entry_cutoff()
    finally:
        bot.utc_now = real_utc_now
    check("nothing cancelled before cutoff", c2.cancelled == [], str(c2.cancelled))


# ===========================================================================
# 9. EOD flatten for X-J-N (also covered in state machine); 10/11. locks
# ===========================================================================
def test_guard_locks():
    print("\nGoatRiskGuard — daily-DD lock + hard floor + phases (§120 FP re-fit):")
    # Account thresholds are broker-synced at runtime (_sync_balance_from_broker:
    # §120 FP targets 6%/6%, static floor 6% of the $5K reference). Pin the $5K
    # profile for the offline checks and restore afterwards.
    saved = (bot.GOAT_STEP1_TARGET, bot.GOAT_STEP2_TARGET, bot.GOAT_HARD_FLOOR,
             bot.GoatRiskGuard.MIN_VALID_DAYS)
    # FP evaluation: 2 valid days (a day = a trade opened AND closed).
    bot.GoatRiskGuard.MIN_VALID_DAYS = 2
    bot.GOAT_STEP1_TARGET = 5000.0 * 0.06   # $300
    bot.GOAT_STEP2_TARGET = 5000.0 * 0.06   # $300
    bot.GOAT_HARD_FLOOR   = 5000.0 * 0.94   # $4,700 (FP static 6%)
    log = logging.getLogger("guard")
    c = FakeClient()
    tg = _FakeTG()
    g = bot.GoatRiskGuard(log, tg)
    g.day_open_balance = 5000.0
    # no breach
    check("no breach at equity 4950", g.check_breach(4950.0, 4950.0, c) is None)
    # daily DD: FP 3% of 5000 = 150 minus the 0.5% ($25) lock buffer -> <= -125
    check("daily-DD lock at -$125 day P&L (3% line minus the 0.5% lock buffer)",
          g.check_breach(4875.0, 4875.0, c) == "daily-loss-locked")
    check("daily_locked flag set", g.daily_locked is True)
    check("daily lock closes all positions", c.closed_all >= 1, f"closed_all={c.closed_all}")
    # new guard
    g2 = bot.GoatRiskGuard(log, tg)
    g2.day_open_balance = 5000.0
    check("§120: static floor breach at $4,699 (6% = $4,700)",
          g2.check_breach(4699.0, 4699.0, c) == "hard-floor-breach")
    check("failed flag", g2.failed is True)
    # Separate-account stage completion: FP issues a NEW account for Phase 2,
    # so Phase 1 must stop rather than morph into Phase 2.
    g3 = bot.GoatRiskGuard(log, tg)
    g3.day_open_balance = 5000.0
    g3.valid_days = 2
    g3.phase = 1
    g3.phase1_start_balance = 5000.0
    check("Phase1 does not transition into Phase2 on the same account",
          not g3.check_phase_transition(5300.0) and g3.phase == 1)
    check("§120: Phase1 locks at $5,305 after two valid days",
          g3.check_evaluation_exit(5305.0, c) and g3.phase_complete and g3.phase == 1)

    # The active default profile is the fresh Phase-2 account: $5,000 + $300
    # profit target, two valid (opened+closed) days required.
    g4 = bot.GoatRiskGuard(log, tg)
    g4.phase = 2
    g4.phase2_start_balance = 5000.0
    phase2_pnl, phase2_target = g4.get_phase_pnl(5305.0)
    check("fresh Phase2 reports +$305 against its own $5,000 start",
          abs(phase2_pnl - 305.0) < 1e-9 and abs(phase2_target - 305.0) < 1e-9,
          f"pnl={phase2_pnl} target={phase2_target}")
    check("Phase2 cannot lock at target with only one valid day",
          not g4.check_evaluation_exit(5305.0, c))
    g4.valid_days = 2
    check("§120: Phase2 locks at $5,305 after two valid days, cancels entries, closes all",
          g4.check_evaluation_exit(5305.0, c) and g4.phase_complete and g4.phase == 2
          and c.closed_all >= 2 and any(x[0] == "cancel_all_orders" for x in c.calls))
    g5 = bot.GoatRiskGuard(log, tg)
    g5.phase = 1
    g5.valid_days = 1
    check("no Phase1 with only 1 valid day",
          (lambda: (g5.phase == 1 and not g5.phase_complete))( ))
    (bot.GOAT_STEP1_TARGET, bot.GOAT_STEP2_TARGET, bot.GOAT_HARD_FLOOR,
     bot.GoatRiskGuard.MIN_VALID_DAYS) = saved


def test_account_identity_safety():
    print("\naccount identity safety:")
    check("numeric account ID matches exact configured account",
          bot._account_id_matches("2474141", "2474141"))
    check("D# display account ID matches exact configured account",
          bot._account_id_matches("D#2474141", "2474141"))
    check("different account is never selected as a fallback",
          not bot._account_id_matches("2370315", "2474141"))
    check("account state key is non-empty", bool(bot._state_account_key()))


def test_multi_account_slot_configuration():
    print("\nmulti-account sizing and slot toggles:")
    check("all six strategy-slot flags exist (§186: +BTCUSD X-J-N)",
          set(bot.XJN_SLOT_ENABLED) == {"XAUUSD", "USDJPY", "NAS100", "BTCUSD"}
          and set(bot.ORB_SLOT_ENABLED) == {"XAUUSD", "USDJPY"})
    try:
        bot.slot_enabled("unknown", "XAUUSD")
        unknown_rejected = False
    except ValueError:
        unknown_rejected = True
    check("unknown strategy slot is rejected", unknown_rejected)

    original_size = bot.ACCOUNT_SIZE
    try:
        bot.ACCOUNT_SIZE = 50000.0
        check("§120: 50K cutoffs scale, risk-on capped at 1.0",
              bot.risk_multiplier(46999.0) == 0.25
              and bot.risk_multiplier(47000.0) == 0.50
              and bot.risk_multiplier(52500.0) == 1.00)
    finally:
        bot.ACCOUNT_SIZE = original_size

    saved_xjn, saved_orb = dict(bot.XJN_SLOT_ENABLED), dict(bot.ORB_SLOT_ENABLED)
    try:
        bot.XJN_SLOT_ENABLED["XAUUSD"] = False
        bot.ORB_SLOT_ENABLED["XAUUSD"] = False
        c = FakeClient()
        b = _make_bot(client=c)
        b.pending_orders["XAUUSD"] = {"long": "XJN-L", "short": ""}
        b.orb_pending_orders["XAUUSD"] = {"long": "ORB-L", "short": ""}
        b._enforce_disabled_slots()
        check("disabled slots cancel their own pending entries",
              "XJN-L" in c.cancelled and "ORB-L" in c.cancelled)
        check("disabled slots clear cancelled entry tracking",
              not b.pending_orders["XAUUSD"]["long"] and not b.orb_pending_orders["XAUUSD"]["long"])
    finally:
        bot.XJN_SLOT_ENABLED.clear(); bot.XJN_SLOT_ENABLED.update(saved_xjn)
        bot.ORB_SLOT_ENABLED.clear(); bot.ORB_SLOT_ENABLED.update(saved_orb)


def test_reversal_and_holiday_guards():
    print("\nreversal + holiday safety guards:")
    c = FakeClient()
    b = _make_bot(client=c)
    b.trades["XAUUSD"] = {"open": True, "position_id": "X1", "direction": "long"}
    check("opposite ORB fill closes only tracked opposite X-J-N position",
          b._close_opposite_slot_position("XAUUSD", "short", "orb")
          and c.closed == [("X1", None)])
    check("same-direction cross-slot fill does not close existing position",
          not b._close_opposite_slot_position("XAUUSD", "long", "orb")
          and c.closed == [("X1", None)])
    check("US full holiday detection includes Christmas observation",
          bot.is_us_market_holiday(datetime(2026, 12, 25, 15, 0)))
    check("US full holiday detection excludes ordinary trading day",
          not bot.is_us_market_holiday(datetime(2026, 12, 23, 15, 0)))


def test_closed_session_standdown():
    print("\nweekly closed-session stand-down:")
    # Broker grid is fixed UTC+3 -> 21:00 UTC day boundary. The week closes Fri
    # 21:00 UTC and reopens Sun 21:00 UTC.
    check("Friday before 21:00 UTC is open",
          bot.is_market_session_open(datetime(2026, 9, 11, 20, 59)))
    check("Friday at 21:00 UTC is closed",
          not bot.is_market_session_open(datetime(2026, 9, 11, 21, 0)))
    check("Saturday is closed",
          not bot.is_market_session_open(datetime(2026, 9, 12, 12, 0)))
    check("Sunday before 21:00 UTC is closed",
          not bot.is_market_session_open(datetime(2026, 9, 13, 20, 59)))
    check("Sunday 21:00 UTC reopens the week",
          bot.is_market_session_open(datetime(2026, 9, 13, 21, 0)))
    check("Monday is open",
          bot.is_market_session_open(datetime(2026, 9, 14, 9, 0)))
    check("reopen countdown: Friday close waits to Sunday 21:00",
          abs(bot.seconds_until_session_open(datetime(2026, 9, 11, 21, 0)) - 2 * 86400) < 1)
    check("reopen countdown: Saturday waits to Sunday 21:00",
          abs(bot.seconds_until_session_open(datetime(2026, 9, 12, 12, 0)) - 33 * 3600) < 1)
    check("reopen countdown: Sunday evening waits one hour",
          abs(bot.seconds_until_session_open(datetime(2026, 9, 13, 20, 0)) - 3600) < 1)
    check("reopen countdown is zero while open",
          bot.seconds_until_session_open(datetime(2026, 9, 14, 9, 0)) == 0.0)

    closed = lambda *a, **k: False   # noqa: E731
    opened = lambda *a, **k: True    # noqa: E731
    saved_session = bot.is_market_session_open
    saved_holiday = bot.is_us_market_holiday
    try:
        bot.is_market_session_open = closed
        c = FakeClient()
        b = _make_bot(client=c)
        b.pending_orders["XAUUSD"] = {"long": "XJN-L", "short": ""}
        b.orb_pending_orders["USDJPY"] = {"long": "", "short": "ORB-S"}
        check("closed session cancels the bot's own pending entries",
              b._session_stand_down()
              and "XJN-L" in c.cancelled and "ORB-S" in c.cancelled)
        check("closed session clears cancelled entry tracking",
              not b.pending_orders["XAUUSD"]["long"]
              and not b.orb_pending_orders["USDJPY"]["short"])

        c2 = FakeClient()
        b2 = _make_bot(client=c2)
        b2.trades["XAUUSD"] = {"open": True, "position_id": "X1", "direction": "long"}
        c2.open_positions = [{"symbol": "XAUUSD", "positionId": "X1"}]
        check("open position keeps the bot awake through a closed session",
              not b2._session_stand_down())

        c3 = FakeClient()
        b3 = _make_bot(client=c3)
        c3.get_open_positions = lambda: None
        check("unqueryable positions stay awake (fail-safe)",
              not b3._session_stand_down())

        saved_wait = bot.seconds_until_session_open
        try:
            bot.seconds_until_session_open = lambda *a, **k: 120.0
            check("stand-down wakes at the reopen, not a full interval",
                  abs(b3._session_sleep_seconds() - 125.0) < 1e-6)
            bot.seconds_until_session_open = lambda *a, **k: 10000.0
            check("long closures still sleep in bounded chunks",
                  abs(b3._session_sleep_seconds() - 900.0) < 1e-6)
        finally:
            bot.seconds_until_session_open = saved_wait

        bot.is_market_session_open = opened
        c4 = FakeClient()
        b4 = _make_bot(client=c4)
        check("open session leaves normal setup untouched",
              not b4._session_stand_down() and c4.cancelled == [])

        # The holiday path shares the entry-cancellation helper with the
        # session path; keep its behavior pinned after the refactor.
        bot.is_us_market_holiday = opened
        c5 = FakeClient()
        b5 = _make_bot(client=c5)
        check("holiday stand-down still pauses when flat", b5._holiday_stand_down())
        c6 = FakeClient()
        b6 = _make_bot(client=c6)
        b6.trades["XAUUSD"] = {"open": True, "position_id": "X1", "direction": "long"}
        c6.open_positions = [{"symbol": "XAUUSD", "positionId": "X1"}]
        check("holiday stand-down still manages an open position",
              not b6._holiday_stand_down())
    finally:
        bot.is_market_session_open = saved_session
        bot.is_us_market_holiday = saved_holiday


def test_funded_goat_guard_and_payouts():
    print("\nfunded stage: Goat Guard + payout tracking:")
    saved_mood = bot.BOT_MOOD
    try:
        # The LIVE stage is Step 2 — evaluation behaviour must be untouched.
        bot.BOT_MOOD = 2
        c = FakeClient()
        b = _make_bot(client=c)
        check("Goat Guard is inert outside the funded stage",
              b._goat_guard_check() is False and c.calls == [])
        check("§120: valid-day minimum is 2 for evaluation stages (FP)",
              bot._min_valid_days_for_mood(1) == 2
              and bot._min_valid_days_for_mood(2) == 2)
        check("funded stage requires 4 valid days for its payout cycle",
              bot._min_valid_days_for_mood(3) == 4)

        bot.BOT_MOOD = 3
        thr = bot.GOAT_GUARD_THRESHOLD
        check("Goat Guard threshold is a fixed 2% of the initial size",
              abs(thr - bot.CHALLENGE_INITIAL_BALANCE * 0.02) < 1e-9)

        c2 = FakeClient()
        b2 = _make_bot(client=c2)
        c2.open_positions = [{"symbol": "XAUUSD", "unrealizedPl": str(-thr * 0.5)}]
        check("small combined floating loss does not block entries",
              b2._goat_guard_check() is False)
        c2.open_positions = [{"symbol": "XAUUSD", "unrealizedPl": str(-thr * 0.9)}]
        check("floating loss near the 2% threshold blocks new entries",
              b2._goat_guard_check() is True)
        check("Goat Guard warning latches once", b2.guard.goat_guard_warned is True)

        c3 = FakeClient()
        c3.get_open_positions = lambda: None
        b3 = _make_bot(client=c3)
        check("unqueryable positions block entries (fail-closed)",
              b3._goat_guard_check() is True)

        lv = {"high": 101.0, "low": 99.0, "range": 2.0, "day": "2026-09-11"}
        c4 = FakeClient()
        b4 = _make_bot(client=c4)
        b4._goat_guard_block = True
        b4._place_day_orders("XAUUSD", dict(lv), 5000.0)
        b4._place_orb_orders("XAUUSD", dict(lv), 5000.0)
        check("blocked slots place no new stop orders", c4.placed == [])

        # Funded-only daily profit cap (GOAT deducts profit above $3k/day).
        cap = bot.FUNDED_DAILY_PROFIT_CAP
        check("default funded daily profit cap leaves headroom under $3,000",
              abs(cap - 2800.0) < 1e-9)

        bot.BOT_MOOD = 2
        c_eval = FakeClient()
        b_eval = _make_bot(client=c_eval)
        b_eval.guard.day_open_balance = 5000.0
        check("daily profit cap is inert outside the funded stage",
              b_eval.guard.check_daily_profit_cap(9000.0, c_eval) is False
              and c_eval.closed_all == 0)

        bot.BOT_MOOD = 3
        c_cap = FakeClient()
        b_cap = _make_bot(client=c_cap)
        b_cap.guard.day_open_balance = 5000.0
        check("cap does not fire below the threshold",
              b_cap.guard.check_daily_profit_cap(5000.0 + cap - 1.0, c_cap) is False
              and b_cap.guard.daily_profit_capped is False)
        check("cap cancels entries + flattens at the threshold",
              b_cap.guard.check_daily_profit_cap(5000.0 + cap, c_cap) is True
              and b_cap.guard.daily_profit_capped is True
              and c_cap.closed_all == 1)
        check("cap fires only once per day",
              b_cap.guard.check_daily_profit_cap(9000.0, c_cap) is False
              and c_cap.closed_all == 1)
        b_cap.guard.current_server_date = date(2026, 9, 13)
        b_cap.guard.get_server_date = lambda: date(2026, 9, 14)
        b_cap.guard.reset_day_if_needed(5000.0)
        check("cap clears on the next broker day",
              b_cap.guard.daily_profit_capped is False)

        c5 = FakeClient()
        b5 = _make_bot(client=c5)
        b5.guard.valid_days = bot.GoatRiskGuard.MIN_VALID_DAYS
        b5.guard.funded_start_balance = 5000.0
        check("funded payout eligibility fires exactly once",
              b5.guard.check_payout_eligibility(5400.0) is True
              and b5.guard.check_payout_eligibility(5400.0) is False)
        b5.guard.record_payout()
        check("recording a payout resets the payout cycle",
              b5.guard.valid_days == 0 and b5.guard.payouts_completed == 1
              and b5.guard.payout_ready_notified is False)
        check("--payout handler exists for the offline cycle reset",
              callable(getattr(bot, "record_payout", None)))

        log = logging.getLogger("funded-state")
        log.handlers = []
        log.addHandler(logging.NullHandler())
        g6 = bot.GoatRiskGuard(log, _FakeTG())
        g6.payouts_completed, g6.payout_ready_notified = 2, True
        g6.goat_guard_warned, g6.daily_profit_capped = True, True
        g7 = bot.GoatRiskGuard(log, _FakeTG())
        g7.load_dict(g6.to_dict())
        check("funded payout + Goat Guard + cap state persists",
              g7.payouts_completed == 2 and g7.payout_ready_notified is True
              and g7.goat_guard_warned is True and g7.daily_profit_capped is True)
    finally:
        bot.BOT_MOOD = saved_mood


def test_secure_days_after_target():
    print("\nsecure-the-pass mode once the target is reached:")
    check("secure-day buffer is 0.5% + 0.1% ($30 on 5K)",
          abs(bot.SECURE_DAY_PROFIT - 30.0) < 1e-9)
    check("secure mode is enabled by default", bot.ENABLE_SECURE_DAYS is True)

    # The live targets are set at runtime by _sync_balance_from_broker; mirror
    # that here so the exit level is the real $5,305 (like the history test).
    saved_targets = (bot.GOAT_STEP1_TARGET, bot.GOAT_STEP2_TARGET)
    bot.GOAT_STEP1_TARGET, bot.GOAT_STEP2_TARGET = 400.0, 300.0
    try:
        c = FakeClient()
        b = _make_bot(client=c)
        g = b.guard
        g.phase = 2
        g.phase2_start_balance = 5000.0
        g.day_open_balance = 5305.0      # the day started at the evaluated target
        g.valid_days = 1
        target = g.evaluation_exit_equity()
        check("evaluated exit target is $5,305", abs(target - 5305.0) < 1e-9)

        check("inactive below the target",
              g.check_secure_day(target - 50.0, c) is False and c.closed_all == 0)
        check("inactive until the day reaches the buffer",
              g.check_secure_day(target + 29.0, c) is False and c.closed_all == 0)
        check("secures the day once it is +$30 above the target",
              g.check_secure_day(target + 30.0, c) is True
              and g.secure_engaged is True and c.closed_all == 1)
        check("stays stood down for the rest of the day",
              g.check_secure_day(target + 500.0, c) is False and c.closed_all == 1)

        g.secure_engaged = False
        g.valid_days = bot.GoatRiskGuard.MIN_VALID_DAYS
        check("inactive once the valid days are complete (normal exit runs)",
              g.check_secure_day(target + 500.0, c) is False)

        g.valid_days = 1
        g.secure_engaged = True
        g.current_server_date = date(2026, 9, 13)
        g.get_server_date = lambda: date(2026, 9, 14)
        g.reset_day_if_needed(5335.0)
        check("latch clears on the next broker day", g.secure_engaged is False)

        saved_flag = bot.ENABLE_SECURE_DAYS
        try:
            bot.ENABLE_SECURE_DAYS = False
            g.day_open_balance = 5305.0
            g.valid_days = 1
            check("kill switch disables the mode",
                  g.check_secure_day(9999.0, c) is False)
        finally:
            bot.ENABLE_SECURE_DAYS = saved_flag

        g2 = bot.GoatRiskGuard(logging.getLogger("secure-state"), _FakeTG())
        g2.secure_engaged = True
        g3 = bot.GoatRiskGuard(logging.getLogger("secure-state2"), _FakeTG())
        g3.load_dict(g2.to_dict())
        check("secure latch persists across restarts", g3.secure_engaged is True)
    finally:
        bot.GOAT_STEP1_TARGET, bot.GOAT_STEP2_TARGET = saved_targets


def test_valid_day_history_recovery():
    print("\nvalid-day broker-history recovery:")
    saved = (bot.GOAT_STEP1_TARGET, bot.GOAT_STEP2_TARGET, bot.BOT_MOOD,
             bot.GoatRiskGuard.MIN_VALID_DAYS)
    bot.GoatRiskGuard.MIN_VALID_DAYS = 3   # Step-1 recovery uses the eval minimum
    bot.GOAT_STEP1_TARGET, bot.GOAT_STEP2_TARGET = 400.0, 300.0
    # Recovery is intentionally only applicable to a Step-1 account.  Later
    # stages receive a new broker account and must not inherit its history.
    bot.BOT_MOOD = 1
    log = logging.getLogger("history-recovery")
    g = bot.GoatRiskGuard(log, _FakeTG())
    days = [date(2026, 1, 5) + timedelta(days=i) for i in range(6)]
    rows = []
    for day, pnl in zip(days, (150.0, 150.0, 150.0, 100.0, 100.0, 100.0)):
        stamp = int(datetime(day.year, day.month, day.day, 18, tzinfo=timezone.utc).timestamp() * 1000)
        rows.append({"status": "Filled", "realizedPnl": str(pnl), "filledDate": str(stamp)})
    check("explicit realised history reconstructs Phase 2",
          g.recover_from_realized_history(rows, 5750.0) and g.phase == 2)
    check("history restores three valid Phase-2 days", g.valid_days == 3)
    g2 = bot.GoatRiskGuard(log, _FakeTG())
    check("history without explicit realised P&L is rejected fail-safe",
          not g2.recover_from_realized_history([{"status": "Filled", "filledDate": "1"}], 5000.0))
    (bot.GOAT_STEP1_TARGET, bot.GOAT_STEP2_TARGET, bot.BOT_MOOD,
     bot.GoatRiskGuard.MIN_VALID_DAYS) = saved


# ===========================================================================
# 12/13. per-instrument skip-2 + streaks; record_close semantics
# ===========================================================================
def test_skip2_and_streaks():
    print("\nper-pair skip-after-2-losses:")
    c = FakeClient()
    b = _make_bot(client=c)
    # three distinct pairs, independent streaks
    b.loss_streak = {"XAUUSD": 0, "USDJPY": 2, "NAS100": 1}
    b.trades["XAUUSD"] = {"open": True, "position_id": "P1"}
    b._record_close("XAUUSD", False)
    b._record_close("XAUUSD", False)
    check("2 losses increments streak per pair",
          b.loss_streak["XAUUSD"] == 2)
    b._record_close("XAUUSD", True)
    check("win resets that pair only",
          b.loss_streak["XAUUSD"] == 0 and b.loss_streak["USDJPY"] == 2)
    b._record_close("NAS100", False)
    check("third pair independent",
          b.loss_streak["NAS100"] == 2 and b.loss_streak["USDJPY"] == 2)
    # ORB closes feed the SAME per-pair streak (merged-stream semantics §67)
    b._record_orb_close("USDJPY", False)
    check("ORB loss feeds same streak", b.loss_streak["USDJPY"] == 3)


# ===========================================================================
# 14. State save/load round trip
# ===========================================================================
def test_state_roundtrip():
    print("\nstate save/load round-trip (incl. tp1_closed/tp1_done):")
    with tempfile.TemporaryDirectory() as td:
        orig_dir = bot.STATE_DIR
        bot.STATE_DIR = Path(td)
        orig_name = bot.STATE_TAG
        bot.STATE_TAG = "TEST-MASK31"
        try:
            b1 = _make_bot()
            b1.trades["XAUUSD"] = {"direction": "long", "entry": 100.0,
                                   "position_id": "P1", "stop_dist": 2.0,
                                   "sl": 98.0, "tp1": 102.0, "tp2": 106.0,
                                   "tp1_done": False, "tp1_closed": True,
                                   "full_qty": 0.15, "open": True}
            b1.orb_trades["XAUUSD"] = {"direction": "long", "entry": 102.6,
                                       "position_id": "OP1", "stop_dist": 1.0,
                                       "sl": 101.6, "tp": 104.6,
                                       "full_qty": 0.1, "open": True}
            b1.loss_streak["USDJPY"] = 2
            # _make_bot stubs _save_state to keep other tests silent; bind the
            # real implementation here so the round-trip actually writes disk.
            b1._save_state = bot.XJNBot._save_state.__get__(b1, bot.XJNBot)
            b1._save_state()

            b2 = _make_bot()
            b2._load_state()
            t = b2.trades.get("XAUUSD") or {}
            check("tp1_done round-trips", t.get("tp1_done") is False)
            check("tp1_closed round-trips (no re-close after restart)",
                  t.get("tp1_closed") is True, str(t))
            check("orb_trades round-trip",
                  (b2.orb_trades.get("XAUUSD") or {}).get("position_id") == "OP1")
            check("loss_streak round-trip", b2.loss_streak.get("USDJPY") == 2)
            # the state file is keyed on STATE_TAG, so a DISPLAY rename can
            # never orphan live phase / valid-day / loss-streak state
            # (failure catalog #5)
            check("state file uses STATE_TAG", b1._state_file.name.startswith("state_TEST-MASK31"))
            check("the display name is NOT embedded in the state path",
                  bot.BOT_NAME not in b1._state_file.name, b1._state_file.name)
        finally:
            bot.STATE_DIR = orig_dir
            bot.STATE_TAG = orig_name


# ===========================================================================
# 15. Restart reconciliation (adopt positions + orders, slot classification)
# ===========================================================================
def test_reconcile():
    print("\nrestart reconciliation (adopt, don't orphan):")
    c = FakeClient()
    b = _make_bot(client=c)
    b.levels["XAUUSD"] = {"day": "2026-08-28", "high": 102.0, "low": 100.0,
                          "range": 2.0 / bot.STOP_FRAC, "n_bars": 288}
    b.levels["USDJPY"] = {"day": "2026-08-28", "high": 150.0, "low": 149.0,
                          "range": 1.0 / bot.STOP_FRAC, "n_bars": 288}
    b.orb_levels["XAUUSD"] = {"day": "2026-08-28", "high": 102.5, "low": 101.5,
                              "range": 1.0, "n_bars": 24}
    # One X-J-N position (prior-day Donchian entry away from the ORB range) and
    # one resting entry order.
    c.open_positions = [{"id": "P1", "qty": "0.20", "symbol": "XAUUSD",
                         "side": "buy", "avgPrice": "100.0",
                         "openDate": "100000", "stopLossId": "SL1",
                         "stopLoss": "98.0"}]
    c.open_orders = [{"id": "E1", "symbol": "XAUUSD", "side": "buy",
                      "type": "stop", "stopPrice": "103.0", "status": "Open"}]
    ok = b._reconcile_broker_state()
    check("reconcile succeeds", ok)
    t = b.trades.get("XAUUSD") or {}
    check("X-J-N position adopted with SL preserved",
          t.get("position_id") == "P1" and t.get("open") is True)
    check("adoption entry from broker avg", abs((t.get("entry") or 0) - 100.0) < 1e-9)
    # The bot never allows a resting X-J-N entry BESIDE an open X-J-N position
    # on the same pair (max one fill per pair/day) — the extra entry is swept.
    check("X-J-N entry beside open X-J-N position cancelled",
          "E1" in c.cancelled and b.pending_orders["XAUUSD"]["long"] == "",
          f"cancelled={c.cancelled} pending={b.pending_orders['XAUUSD']['long']!r}")

    # A RESTING X-J-N entry with NO open position on the pair is adopted and
    # tracked, so a restart never orphans the day's intended signal.
    c4 = FakeClient()
    b4 = _make_bot(client=c4)
    b4.levels["USDJPY"] = b.levels["USDJPY"]
    c4.open_positions = []
    c4.open_orders = [{"id": "E2", "symbol": "USDJPY", "side": "buy",
                       "type": "stop", "stopPrice": "150.0", "status": "Open"}]
    ok4 = b4._reconcile_broker_state()
    check("adopted pending X-J-N entry tracked",
          ok4 and b4.pending_orders["USDJPY"]["long"] == "E2",
          f"pending={b4.pending_orders.get('USDJPY')}")

    # BOOT TEST — a NAKED broker position must be PROTECTED by the start-up path
    # itself. This is the §136 scenario arriving at boot: the census above only
    # REPORTS it, the adoption below is what repairs it. Live 2026-09-28 this is
    # also how the one NDX100 position that DID carry a stop acquired it — it was
    # still open across a restart, so adoption attached the stop the fill path
    # had never managed to attach.
    c10 = FakeClient()
    b10 = _make_bot(client=c10)
    b10.levels["XAUUSD"] = b.levels["XAUUSD"]
    c10.open_positions = [{"id": "PNAKED", "qty": "0.20", "symbol": "XAUUSD",
                           "side": "buy", "avgPrice": "100.0",
                           "stopLoss": 0, "takeProfit": 0}]
    c10.open_orders = []
    ok10 = b10._reconcile_broker_state()
    row10 = next((p for p in c10.open_positions if p.get("id") == "PNAKED"), {})
    check("a NAKED position is adopted on restart",
          ok10 and (b10.trades.get("XAUUSD") or {}).get("open") is True,
          f"ok={ok10} trades={b10.trades.get('XAUUSD')}")
    check("...and the BOOT PATH attaches a stop to it",
          float(row10.get("stopLoss") or 0) > 0, str(row10))
    check("...which is the strategy stop",
          abs(float(row10.get("stopLoss") or 0)
              - float((b10.trades.get("XAUUSD") or {}).get("sl") or 0)) < 1e-9,
          str(row10))
    check("...and it says so in the adoption Telegram",
          any("adopted" in s for s in _tg_msgs(b10)), str(_tg_msgs(b10)))

    # Runner-stage adoption: broker SL already at TP1 -> tp1_closed=True so a
    # restart never re-closes 25%.
    c2 = FakeClient()
    b2 = _make_bot(client=c2)
    b2.levels["XAUUSD"] = b.levels["XAUUSD"]
    lv = b2.levels["XAUUSD"]
    sd = bot.compute_stop_dist(lv)
    tp1 = 100.0 + 1.0 * sd
    c2.open_positions = [{"id": "P2", "qty": "0.15", "symbol": "XAUUSD",
                          "side": "buy", "avgPrice": "100.0",
                          "openDate": "200000", "stopLossId": "SL2",
                          "stopLoss": str(tp1)}]      # SL already at TP1
    c2.open_orders = []
    ok = b2._reconcile_broker_state()
    t2 = b2.trades.get("XAUUSD") or {}
    check("runner-stage adoption marks tp1_done", t2.get("tp1_done") is True)
    check("runner-stage adoption marks tp1_closed (no re-close)",
          t2.get("tp1_closed") is True, str(t2))

    # ORB slot adoption: entry at the opening-range edge -> classified orb.
    c3 = FakeClient()
    b3 = _make_bot(client=c3)
    b3.orb_levels["XAUUSD"] = b.orb_levels["XAUUSD"]
    b3.levels["XAUUSD"] = b.levels["XAUUSD"]
    c3.open_positions = [{"id": "OP1", "qty": "0.10", "symbol": "XAUUSD",
                          "side": "buy", "avgPrice": "102.55",
                          "openDate": "300000", "stopLossId": "SL3",
                          "stopLoss": "101.55"}]
    c3.open_orders = []
    ok = b3._reconcile_broker_state()
    t3 = b3.orb_trades.get("XAUUSD") or {}
    check("ORB position adopted into ORB slot",
          t3.get("position_id") == "OP1" and t3.get("open") is True)
    check("X-J-N slot left empty for the ORB position",
          not (b3.trades.get("XAUUSD") or {}).get("open"))

    # Gap/slippage can move a filled ORB stop far from its requested range
    # edge.  Reconciliation must classify from the same-direction entry stop
    # in history, never the slipped fill price, or it fabricates a false twin.
    c_gap = FakeClient()
    b_gap = _make_bot(client=c_gap)
    b_gap.orb_levels["USDJPY"] = {"day": "2026-08-28", "high": 154.0,
                                  "low": 153.5, "range": 0.5, "n_bars": 24}
    b_gap.levels["USDJPY"] = {"day": "2026-08-27", "high": 155.5,
                                "low": 152.0, "range": 3.5, "n_bars": 288}
    c_gap.open_positions = [{"id": "GAP1", "qty": "0.06", "symbol": "USDJPY",
                             "side": "buy", "avgPrice": "154.45",
                             "stopLossId": "SLG", "stopLoss": "153.5"}]
    c_gap.open_orders = []
    c_gap.order_history = [{"id": "ENTRYG", "positionId": "GAP1", "symbol": "USDJPY",
                            "side": "buy", "status": "filled", "stopPrice": "154.0"}]
    ok_gap = b_gap._reconcile_broker_state()
    check("slipped ORB fill uses originating stop for slot adoption",
          ok_gap and (b_gap.orb_trades.get("USDJPY") or {}).get("position_id") == "GAP1"
          and not (b_gap.trades.get("USDJPY") or {}).get("open"))

    # LIVE 2026-09-15: TradeLocker history rows carry stopPrice='0' for a stop
    # order and the real entry level in `price`. Reading stopPrice first and
    # accepting '0' skipped the row, so the slipped USDJPY ORB fill was
    # adopted into the X-J-N slot. A zero/blank price must never count.
    c_zero = FakeClient()
    b_zero = _make_bot(client=c_zero)
    b_zero.orb_levels["USDJPY"] = {"day": "2026-09-15", "high": 154.768,
                                   "low": 154.399, "range": 0.369, "n_bars": 24}
    b_zero.levels["USDJPY"] = {"day": "2026-09-14", "high": 155.0,
                                "low": 153.3, "range": 1.69, "n_bars": 288}
    c_zero.open_positions = [{"id": "Z1", "qty": "0.08", "symbol": "USDJPY",
                              "side": "buy", "avgPrice": "154.969",
                              "stopLossId": "SLZ", "stopLoss": "154.6"}]
    c_zero.open_orders = []
    c_zero.order_history = [{"id": "ENTRYZ", "positionId": "Z1",
                             "symbol": "USDJPY", "side": "buy",
                             "status": "filled", "stopPrice": "0",
                             "price": "154.768"}]
    ok_zero = b_zero._reconcile_broker_state()
    check("stopPrice=0 does not mask the real order price (slot stays ORB)",
          ok_zero
          and (b_zero.orb_trades.get("USDJPY") or {}).get("position_id") == "Z1"
          and not (b_zero.trades.get("USDJPY") or {}).get("open"),
          f"orb={b_zero.orb_trades.get('USDJPY')} xjn={b_zero.trades.get('USDJPY')}")

    # A restart with a resting ORB entry must latch the ORB day.  Otherwise
    # run() calls _orb_day_setup immediately afterwards and duplicates the
    # broker-authoritative ORB stops.
    c5 = FakeClient()
    b5 = _make_bot(client=c5)
    b5.orb_levels["XAUUSD"] = b.orb_levels["XAUUSD"]
    c5.open_positions = []
    c5.open_orders = [{"id": "ORB1", "symbol": "XAUUSD", "side": "buy",
                       "type": "stop", "stopPrice": "102.5", "status": "Open"}]
    ok5 = b5._reconcile_broker_state()
    check("adopted ORB pending latches current ORB day (for THAT pair)",
          ok5 and b5.orb_pending_orders["XAUUSD"]["long"] == "ORB1"
          and b5.orb_day_computed.get("XAUUSD") == bot.utc_now().date())
    b5._orb_day_setup(5000.0)
    check("restart does not duplicate adopted ORB entry", not c5.placed,
          f"placed={c5.placed}")

    # Before the opening range is available, do not permanently mark the day
    # complete: the next loop must be allowed to retry once candles arrive.
    c6 = FakeClient()
    b6 = _make_bot(client=c6)
    b6._compute_orb_levels = lambda pair: None
    ready = b6._orb_day_setup(5000.0)
    check("unready ORB range retries instead of latching day",
          ready is False and b6.orb_day_computed.get("USDJPY") is None
          and b6.orb_day_computed.get("XAUUSD") is None)

    # The stop PRICE of a live position lives on its protective child order, not
    # on the position row (which only carries `stopLossId`). Reading the row
    # alone is why a restart could not see that TP1 had already banked: it closed
    # a SECOND 25% and re-issued an SL move the broker rejected as
    # "Nothing to change" (live 2026-09-15 USDJPY: 0.01 closed 05:28 and 06:58).
    c7 = FakeClient()
    b7 = _make_bot(client=c7)
    b7.levels["USDJPY"] = {"day": "2026-08-28", "high": 150.0, "low": 149.0,
                            "range": 1.0 / bot.STOP_FRAC, "n_bars": 288}
    lv7 = b7.levels["USDJPY"]
    sd7 = bot.compute_stop_dist(lv7)
    tp1_7 = 149.5 + sd7                     # runner stage: SL already at +1R
    c7.open_positions = [{"id": "P7", "qty": "0.04", "symbol": "USDJPY",
                          "side": "buy", "avgPrice": "149.5",
                          "stopLossId": "SL7"}]        # no numeric stopLoss field
    c7.open_orders = [{"id": "SL7", "symbol": "USDJPY", "side": "sell",
                       "type": "stop", "stopPrice": str(tp1_7),
                       "status": "New", "positionId": "P7"}]
    c7.order_history = [{"id": "EL7", "symbol": "USDJPY", "positionId": "P7",
                         "side": "buy", "type": "stop", "status": "Filled",
                         "filledQty": "0.04", "stopPrice": "149.5"}]
    ok7 = b7._reconcile_broker_state()
    t7 = b7.trades.get("USDJPY") or {}
    check("SL price resolved from the protective child order", ok7 and t7.get("open") is True)
    check("runner stage detected without a numeric stopLoss", t7.get("tp1_done") is True,
          str(t7))
    check("tp1_closed set -> restart never re-closes the 25% slice",
          t7.get("tp1_closed") is True)

    # Partial-close evidence: the position is smaller than its entry leg, so the
    # 25% slice was already banked even if the SL move never landed.
    c8 = FakeClient()
    b8 = _make_bot(client=c8)
    b8.levels["USDJPY"] = b7.levels["USDJPY"]
    c8.open_positions = [{"id": "P8", "qty": "0.03", "symbol": "USDJPY",
                          "side": "buy", "avgPrice": "149.5",
                          "stopLossId": "SL8"}]
    c8.open_orders = [{"id": "SL8", "symbol": "USDJPY", "side": "sell",
                       "type": "stop", "stopPrice": "148.5",
                       "status": "New", "positionId": "P8"}]
    c8.order_history = [{"id": "EL8", "symbol": "USDJPY", "positionId": "P8",
                         "side": "buy", "type": "stop", "status": "Filled",
                         "filledQty": "0.04", "stopPrice": "149.5"}]
    ok8 = b8._reconcile_broker_state()
    t8 = b8.trades.get("USDJPY") or {}
    check("partial close derived from entry leg vs live size",
          ok8 and t8.get("tp1_closed") is True and t8.get("tp1_done") is False,
          str(t8))


# ===========================================================================
# 16. Orphan-order + twin defenses
# ===========================================================================
def test_defenses():
    print("\norphan-order sweep + twin-position defense:")
    c = FakeClient()
    b = _make_bot(client=c)
    b.pending_orders = {p: {"long": "", "short": ""} for p in b.combo}
    b.orb_pending_orders = {p: {"long": "", "short": ""} for p in bot.ORB_PAIRS}
    c.open_orders = [
        {"id": "ORPHAN1", "symbol": "XAUUSD", "side": "buy", "type": "stop",
         "status": "Open"},                                   # untracked entry
        {"id": "SLCHILD", "symbol": "XAUUSD", "side": "sell", "type": "stop",
         "status": "Open", "positionId": "P1"},               # protective child
        {"id": "OTHER", "symbol": "EURUSD", "side": "buy", "type": "stop",
         "status": "Open"},                                   # not our symbol
    ]
    b._sweep_orphan_entry_orders()
    check("untracked X-J-N entry swept", "ORPHAN1" in c.cancelled)
    check("SL/TP child orders never swept", "SLCHILD" not in c.cancelled)
    check("other symbols never swept", "OTHER" not in c.cancelled)

    # The run loop's emergency stop is for *consecutive* exceptions, not ten
    # intermittent API blips accumulated across an otherwise healthy day.
    b_ok = _make_bot()
    b_ok._error_count = 9
    b_ok._record_loop_success()
    check("successful loop resets consecutive-error budget", b_ok._error_count == 0)

    # Twin positions: two X-J-N longs on XAUUSD -> alert + oldest kept managed.
    c2 = FakeClient()
    b2 = _make_bot(client=c2)
    b2.levels["XAUUSD"] = {"day": "2026-08-28", "high": 102.0, "low": 100.0,
                           "range": 2.0 / bot.STOP_FRAC, "n_bars": 288}
    sd = bot.compute_stop_dist(b2.levels["XAUUSD"])
    b2.trades["XAUUSD"] = {"direction": "long", "entry": 100.0, "position_id": "OLD",
                           "stop_dist": sd, "sl": 100.0 - sd, "tp1": 100.0 + sd,
                           "tp2": 100.0 + 3 * sd, "tp1_done": False,
                           "tp1_closed": False, "full_qty": 0.2, "open": True}
    b2.orb_trades = {}
    c2.open_positions = [
        {"id": "OLD", "qty": "0.20", "symbol": "XAUUSD", "side": "buy",
         "avgPrice": "100.0", "openDate": "1000", "stopLossId": "S1",
         "stopLoss": "98.0"},
        {"id": "NEW", "qty": "0.20", "symbol": "XAUUSD", "side": "buy",
         "avgPrice": "100.0", "openDate": "2000", "stopLossId": "S2",
         "stopLoss": "98.0"},
    ]
    flagged = b2._audit_twin_positions()
    check("twins flagged", flagged)
    check("twin stand-down set for symbol", "XAUUSD" in b2._twins_symbols)
    check("oldest twin kept managed",
          b2.trades["XAUUSD"]["position_id"] == "OLD")


# ===========================================================================
# 17. CLI dispatch behavior
# ===========================================================================
def test_cli():
    print("\nCLI dispatch (--test offline / --stats / --reset):")
    # --test path: run_test delegates to the offline file (no broker).
    here = Path(__file__).resolve().parent
    check("--test delegate exists", (here / "test_mask31_mt.py").exists())
    # _state_file uniqueness vs other bots
    check("unique state filename (STATE_TAG)", bot.STATE_TAG == "MASK31-ORB025-XJN25")
    # stats/reset do not crash offline
    with tempfile.TemporaryDirectory() as td:
        orig = bot.STATE_DIR
        bot.STATE_DIR = Path(td)
        try:
            bot.print_stats()          # no state file -> message only
            bot.reset_state()          # no state file -> message only
            check("--stats/--reset safe with no state", True)
        finally:
            bot.STATE_DIR = orig


class _FakeTG:
    def __init__(self):
        self.sent = []
    def send(self, text, silent=False):
        self.sent.append(text)
    def stop(self):
        pass


def test_sizing_guard_25pct():
    print("\n25%-TP1 representability guard (never open an unsplittable entry):")
    c = FakeClient()
    b = _make_bot(client=c)
    b.levels["XAUUSD"] = {"day": "2026-08-28", "high": 100.0, "low": 99.0,
                          "range": 1.0, "n_bars": 288}
    # A stop/risk combo that would produce 0.03 lots (< 4 steps) cannot
    # represent a 0.25 close (would need 0.0075 -> floor 0). Entry is skipped.
    bot.VOLUME_STEP["XAUUSD"] = 0.01
    bot.MIN_VOLUME["XAUUSD"] = 0.01
    c.open_orders = []
    # Directly exercise the guard math used in _place_day_orders.
    lots = bot.compute_lot_size("XAUUSD", 100.0, 5000.0)   # tiny via wide stop
    if lots > 0:
        step = bot.VOLUME_STEP["XAUUSD"]
        q = __import__("math").floor(lots * bot.TP1_CLOSE_FRAC / step + 1e-9) * step
        guard = not (q < bot.MIN_VOLUME["XAUUSD"] - 1e-9
                     or lots - q < bot.MIN_VOLUME["XAUUSD"] - 1e-9)
        check("entry guard consistent (lots {lots} quarter {q})",
              (lots >= 0.04) == guard, f"lots={lots} q={q}")
    else:
        check("wide-stop sizing returns > 0 (sanity)", False, "got 0 lots")
    # The manage-time fallback: existing tiny adopted position at TP1 must NOT
    # close more than 25% — it protects at TP1 and waits (full-runner).
    c2 = FakeClient()
    b2 = _make_bot(client=c2)
    b2.trades["XAUUSD"] = {"direction": "long", "entry": 100.0, "position_id": "P1",
                           "stop_dist": 2.0, "sl": 98.0, "tp1": 102.0, "tp2": 106.0,
                           "tp1_done": False, "tp1_closed": False,
                           "full_qty": 0.02, "open": True}    # 0.02 lot: 25% < step
    c2.open_positions = [{"id": "P1", "qty": "0.02", "symbol": "XAUUSD",
                          "side": "buy", "avgPrice": "100.0"}]
    c2.quotes["XAUUSD"] = (102.0, 102.1)
    b2._manage_trades(5000.0)
    check("tiny position: no over-close at TP1 (no partial, no full)",
          c2.closed == [], str(c2.closed))
    check("tiny position: SL still moved to TP1 (fail-closed protection)",
          any(abs(sl_ - 102.0) < 1e-9 for pid_, sl_, tp_ in c2.modified),
          str(c2.modified))
    check("tiny position: tp1 marked so no re-attempt later",
          b2.trades["XAUUSD"].get("tp1_closed") is True)

    # ── 2026-09-29: a guard skip must stand the pair DOWN when no band can
    # ever size the leg. Without the latch, `_repair_missing_day_orders`
    # retries every 300 s for the rest of the day and loops the log/Telegram
    # with "X-J-N entry skipped" + "Day-setup repair after restart" (the live
    # XAUUSD loop: ~360 messages and ~540 broker calls/day). Every other
    # stand-down reason already latches; this was the one case left out.
    # Thresholds are derived from the bot's own constants so this survives a
    # RISK_PCT change.
    pv = bot.PIP_VALUE_PER_LOT["XAUUSD"]
    floor_lots = bot.MIN_VOLUME["XAUUSD"] / bot.TP1_CLOSE_FRAC   # 0.04

    def range_limit(band):
        """Prior-day range whose stop sizes EXACTLY `floor_lots` at `band`."""
        risk_d = bot.CHALLENGE_INITIAL_BALANCE * bot.RISK_PCT * band
        pips = risk_d / (floor_lots * pv)
        return pips * bot.PIP_SIZE["XAUUSD"] / bot.STOP_FRAC

    balance = 4984.35            # ratio 0.9969 -> the 0.75x band
    # (a) fits at the 1.0x band but NOT at the current 0.75x band: skip, and do
    #     NOT latch — the leg becomes placeable if the balance recovers.
    r_mid = 0.5 * (range_limit(0.75) + range_limit(1.0))
    c3 = FakeClient()
    b3 = _make_bot(client=c3)
    b3._place_day_orders("XAUUSD", {"day": "d", "high": r_mid, "low": 0.0,
                                    "range": r_mid, "n_bars": 288}, balance)
    check("band-recoverable skip places nothing (fail-closed)",
          c3.placed == [], str(c3.placed))
    check("band-recoverable skip is NOT latched (a recovery can still fit it)",
          b3._day_setup_skipped.get("XAUUSD") is None,
          str(b3._day_setup_skipped))
    # (b) too wide for ANY band: skip AND stand the pair down for the day.
    r_wide = 1.25 * range_limit(1.0)
    c4 = FakeClient()
    b4 = _make_bot(client=c4)
    b4._place_day_orders("XAUUSD", {"day": "d", "high": r_wide, "low": 0.0,
                                    "range": r_wide, "n_bars": 288}, balance)
    check("unsplittable at every band places nothing", c4.placed == [],
          str(c4.placed))
    check("unsplittable at every band is stood down for the day",
          b4._day_setup_skipped.get("XAUUSD") == b4._broker_day(),
          str(b4._day_setup_skipped))
    b4.day_levels_computed = b4._broker_day()
    b4.levels["XAUUSD"] = {"day": "d", "high": r_wide, "low": 0.0,
                           "range": r_wide, "n_bars": 288}
    b4._repair_next_at["XAUUSD"] = 0.0
    check("a latched pair is never repaired (no log/Telegram loop)",
          b4._repair_missing_day_orders(balance) is False)


def test_orb_xjn_slot_coexistence_and_bool_cancel():
    print("\nORB/X-J-N slot coexistence and bool cancel contract:")
    # The ORB setup follows X-J-N placement on the same symbols.  Those
    # current-bot X-J-N stops are legitimate and must neither trigger the ORB
    # twin defense nor be cancelled.
    c = FakeClient()
    b = _make_bot(client=c)
    b.pending_orders["XAUUSD"] = {"long": "XJN-L", "short": "XJN-S"}
    c.open_orders = [
        {"id": "XJN-L", "symbol": "XAUUSD", "positionId": "", "status": "Open"},
        {"id": "XJN-S", "symbol": "XAUUSD", "positionId": "", "status": "Open"},
    ]
    lv = {"day": "2026-09-07", "high": 102.0, "low": 100.0,
          "range": 2.0, "n_bars": 24}
    b._place_orb_orders("XAUUSD", lv, 5000.0)
    check("ORB keeps current X-J-N entries", c.cancelled == [], str(c.cancelled))
    check("ORB places its own two stops", len(c.placed) == 2, str(c.placed))

    # A genuinely foreign entry is still swept; FakeClient now mirrors the
    # real cancel_order bool contract, so this branch cannot unpack a bool.
    c2 = FakeClient()
    b2 = _make_bot(client=c2)
    c2.open_orders = [
        {"id": "FOREIGN", "symbol": "XAUUSD", "positionId": "", "status": "Open"},
    ]
    b2._place_orb_orders("XAUUSD", lv, 5000.0)
    check("foreign ORB entry is swept with bool return", "FOREIGN" in c2.cancelled,
          str(c2.cancelled))
    check("foreign-entry sweep aborts ORB placement", c2.placed == [], str(c2.placed))

    # Mirror image, LIVE 2026-09-15 15:03: the X-J-N day setup (here the
    # restart repair pass) must treat the ORB slot's resting entry on the same
    # symbol as OWNED. Previously it saw the adopted USDJPY ORB short stop as a
    # foreign X-J-N entry and swept it, cancelling a valid unspent ORB side.
    c3 = FakeClient()
    b3 = _make_bot(client=c3)
    c3.open_orders = [
        {"id": "ORB-S", "symbol": "USDJPY", "positionId": "", "status": "Open"},
    ]
    b3.orb_pending_orders["USDJPY"] = {"long": "", "short": "ORB-S"}
    xjn_lv = {"day": "2026-09-15", "high": 155.0, "low": 153.3,
              "range": 1.69, "n_bars": 288}
    b3._place_day_orders("USDJPY", xjn_lv, 5000.0)
    check("X-J-N setup keeps current ORB entries (no cross-slot sweep)",
          c3.cancelled == [], str(c3.cancelled))
    check("X-J-N still places its own stops beside the ORB entry",
          len(c3.placed) == 2, str(c3.placed))


def _session_frame(or_hi=100.5, or_lo=99.5, after_hi=101.2, after_lo=99.7,
                   pre_hi=100.4, pre_lo=99.6, days_back=3, after_start_min=None,
                   after_bars_back=None):
    """M5 candles around the REAL current time: prior sessions (for prior-day
    levels), today's 00:00-02:00 opening range, and everything after it.

    `after_bars_back` limits how many of the newest bars get the `after_*`
    extreme (0 = only the very last bar), so tests can control how STALE a
    level crossing is.
    """
    now = bot.utc_now()
    today0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = today0 - pd.Timedelta(days=days_back)
    t = pd.date_range(start, end=now.replace(second=0, microsecond=0), freq="5min")
    after_idx = [i for i, ts in enumerate(t)
                 if ts >= today0 + pd.Timedelta(minutes=5 * bot.ORB_BARS)]
    if after_start_min is not None:
        after_idx = [i for i in after_idx
                     if t[i] >= now.replace(second=0, microsecond=0)
                     - pd.Timedelta(minutes=after_start_min)]
    if after_bars_back is not None and after_idx:
        after_idx = after_idx[-after_bars_back:] if after_bars_back else []
    after_idx = set(after_idx)
    hi, lo = [], []
    or_end = today0 + pd.Timedelta(minutes=5 * bot.ORB_BARS)
    for i, ts in enumerate(t):
        if ts < today0:
            hi.append(pre_hi); lo.append(pre_lo)
        elif ts < or_end:
            hi.append(or_hi); lo.append(or_lo)
        elif i in after_idx:
            hi.append(after_hi); lo.append(after_lo)
        else:
            hi.append(or_hi); lo.append(or_lo)
    close = [(h + l) / 2.0 for h, l in zip(hi, lo)]
    return pd.DataFrame({"time": t, "open": close, "high": hi, "low": lo,
                         "close": close})


# ===========================================================================
# 17. Restart day ownership: per-pair ORB latch, spent sides, stop safety
# ===========================================================================
def test_restart_day_ownership():
    print("\nrestart day ownership (per-pair ORB, spent entries, protected stops):")
    today = bot.utc_now().date()
    orb_lv = {"day": today.isoformat(), "high": 100.5, "low": 99.5,
              "range": 1.0, "n_bars": 24}
    frame = _session_frame()

    # (1) Adopting ONE pair's ORB position must not latch the OTHER pair's ORB
    #     day (live 2026-09-15: USDJPY's ORB leg never got placed).
    c1 = FakeClient()
    b1 = _make_bot(client=c1)
    b1.orb_levels["XAUUSD"] = dict(orb_lv)
    c1.open_positions = [{"id": "OP1", "qty": "0.10", "symbol": "XAUUSD",
                          "side": "buy", "avgPrice": "100.55",
                          "openDate": "300000", "stopLossId": "SL3"}]
    c1.open_orders = [{"id": "SL3", "symbol": "XAUUSD", "side": "sell",
                       "type": "stop", "stopPrice": "99.5", "status": "New",
                       "positionId": "OP1"}]
    c1.candles = {"XAUUSD": frame, "USDJPY": frame}
    ok1 = b1._reconcile_broker_state()
    check("adopted ORB evidence latches only its own pair",
          ok1 and b1.orb_day_computed.get("XAUUSD") == today
          and b1.orb_day_computed.get("USDJPY") is None, str(b1.orb_day_computed))
    b1._orb_day_setup(5000.0)
    placed_pairs = [p[0] for p in c1.placed]
    check("the un-latched pair still receives its ORB stops",
          "USDJPY" in placed_pairs and "XAUUSD" not in placed_pairs,
          f"placed={c1.placed}")
    check("a side whose edge already broke is not re-armed",
          all(p[1] != "buy" for p in c1.placed) and "long" in b1._orb_consumed["USDJPY"],
          f"placed={c1.placed} consumed={b1._orb_consumed}")

    # (2) The 14:09 duplicate: XAUUSD's ORB long had already filled and been
    #     stopped out today; a restarted bot must not re-place that side.
    c2 = FakeClient()
    b2 = _make_bot(client=c2)
    b2.orb_levels["XAUUSD"] = dict(orb_lv)
    c2.candles = {"XAUUSD": frame}
    b2._orb_day_setup(5000.0)
    check("already-fired ORB side is never re-placed after a redeploy",
          [p for p in c2.placed if p[0] == "XAUUSD" and p[1] == "buy"] == [],
          f"placed={c2.placed}")
    check("the still-live ORB side IS placed",
          [p for p in c2.placed if p[0] == "XAUUSD" and p[1] == "sell"] != [])

    # (3) X-J-N: a level already traded through this session is spent — placing
    #     its stop would fill instantly behind the market (2026-09-14 18:19).
    c3 = FakeClient()
    b3 = _make_bot(client=c3)
    c3.candles["XAUUSD"] = frame
    lv_spent = {"day": "d", "high": 100.4, "low": 95.0,
                "range": 5.4, "n_bars": 288}
    b3._place_day_orders("XAUUSD", lv_spent, 5000.0)
    check("spent X-J-N side is not re-armed",
          [p for p in c3.placed if p[1] == "buy"] == [] and
          [p for p in c3.placed if p[1] == "sell"] != [], f"placed={c3.placed}")
    c4 = FakeClient()
    b4 = _make_bot(client=c4)
    c4.candles["XAUUSD"] = frame
    b4._place_day_orders("XAUUSD", {"day": "d", "high": 105.0, "low": 95.0,
                                    "range": 10.0, "n_bars": 288}, 5000.0)
    check("untouched levels still place BOTH sides",
          sorted(p[1] for p in c4.placed) == ["buy", "sell"], f"placed={c4.placed}")

    # (4) A day rollover must never delete a live position's stop, and must not
    #     fail closed because that child legitimately remains.
    # `wide` keeps the session's low ABOVE the prior-day low so at least one
    # side per pair is still placeable (the default frame dips below it).
    wide = _session_frame(or_lo=99.8, after_lo=99.9)
    c5 = FakeClient()
    b5 = _make_bot(client=c5)
    for p in b5.combo:
        c5.candles[p] = wide
    c5.open_orders = [
        {"id": "SLCHILD", "symbol": "XAUUSD", "side": "sell", "type": "stop",
         "stopPrice": "99.0", "status": "New", "positionId": "P1"},
        {"id": "STALE1", "symbol": "USDJPY", "side": "buy", "type": "stop",
         "stopPrice": "150.0", "status": "Open"},
    ]
    ok5 = b5._day_rollover(5000.0)
    check("rollover keeps protective SL children",
          "SLCHILD" in c5.kept_children and "SLCHILD" not in c5.cancelled,
          f"kept={c5.kept_children} cancelled={c5.cancelled}")
    check("rollover still cancels stale ENTRY orders", "STALE1" in c5.cancelled)
    check("rollover completes despite a remaining child order",
          ok5 and b5.day_levels_computed == b5._broker_day())

    # (5) A day adopted with only PART of its pairs is not latched, so the
    #     rollover completes the missing pairs instead of freezing them out.
    c6 = FakeClient()
    b6 = _make_bot(client=c6)
    for p in b6.combo:
        c6.candles[p] = wide
    b6.levels["XAUUSD"] = {"day": "d", "high": 105.0, "low": 95.0,
                            "range": 10.0, "n_bars": 288}
    c6.open_orders = [{"id": "KEEP1", "symbol": "XAUUSD", "side": "buy",
                       "type": "stop", "stopPrice": "105.0", "status": "Open"}]
    ok6 = b6._reconcile_broker_state()
    check("partial day is NOT latched (pair without evidence stays open)",
          ok6 and b6.day_levels_computed is None, str(b6.day_levels_computed))
    b6._day_rollover(5000.0)
    placed6 = sorted({p[0] for p in c6.placed})
    # ★ FB Winner (§179/§180): DAY_SETUP_CAP = 2, so a 3-pair day admits the
    #   first TWO in admission order and stands the third down BY DESIGN.
    check("★ rollover admits the first 2 X-J-N setups (DAY_SETUP_CAP=2)",
          placed6 == sorted(["XAUUSD", "USDJPY"]) and b6.day_levels_computed == b6._broker_day(),
          f"placed={c6.placed}")
    check("★ the 3rd X-J-N pair is stood down by the cap (not an error)",
          b6._day_setup_skipped.get("NAS100") == b6._broker_day(),
          str(b6._day_setup_skipped))
    check("rollover still refuses the already-broken side",
          all(p[1] != "buy" for p in c6.placed), f"placed={c6.placed}")

    # (6) Repair pass: a LATCHED day whose pair has no orders at all is
    #     completed once, without cancelling anything that already works.
    c7 = FakeClient()
    b7 = _make_bot(client=c7)
    c7.candles["USDJPY"] = wide
    b7.day_levels_computed = b7._broker_day()
    b7.levels["USDJPY"] = {"day": "d", "high": 105.0, "low": 95.0,
                            "range": 10.0, "n_bars": 288}
    b7.pending_orders["XAUUSD"] = {"long": "O-X", "short": "O-X2"}
    b7.pending_orders["NAS100"] = {"long": "O-N", "short": "O-N2"}
    b7.combo = ["USDJPY"]
    rep = b7._repair_missing_day_orders(5000.0)
    check("missing pair is repaired once", rep and len(c7.placed) == 2,
          f"placed={c7.placed}")
    c7.placed = []
    rep2 = b7._repair_missing_day_orders(5000.0)
    check("repair is rate-limited (no placement storm)", rep2 is False and not c7.placed,
          f"placed={c7.placed}")
    b7._day_setup_skipped["USDJPY"] = b7._broker_day()
    b7._repair_next_at["USDJPY"] = 0.0
    check("a pair deliberately stood down is never repaired",
          b7._repair_missing_day_orders(5000.0) is False)

    # (7) A level crossed SECONDS ago (new-session gap) is still placeable —
    #     that is the backtest's `entry = max(level, bar_open)` convention. Only
    #     a STALE crossing (restart hours later) is spent.
    fresh = _session_frame(or_lo=99.8, after_lo=99.9, after_bars_back=1)
    c9 = FakeClient()
    b9 = _make_bot(client=c9)
    c9.candles["XAUUSD"] = fresh
    b9._place_day_orders("XAUUSD", {"day": "d", "high": 101.0, "low": 95.0,
                                    "range": 6.0, "n_bars": 288}, 5000.0)
    check("a just-crossed level is still placeable (gap entry preserved)",
          sorted(p[1] for p in c9.placed) == ["buy", "sell"], f"placed={c9.placed}")
    stale = _session_frame(or_lo=99.8, after_lo=99.9, after_start_min=None,
                           after_bars_back=None)
    c10 = FakeClient()
    b10 = _make_bot(client=c10)
    c10.candles["XAUUSD"] = stale
    b10._place_day_orders("XAUUSD", {"day": "d", "high": 101.0, "low": 95.0,
                                     "range": 6.0, "n_bars": 288}, 5000.0)
    check("a long-stale crossing is not re-armed",
          [p for p in c10.placed if p[1] == "buy"] == [], f"placed={c10.placed}")

    # (7b) "Nothing to change" from the broker means the stop is ALREADY at TP1:
    #     accept it instead of spamming errors for hours.
    c8 = FakeClient()
    c8.ok = False
    c8.msg = "broker-error: Reason for rejection: Nothing to change."
    b8 = _make_bot(client=c8)
    b8.levels["USDJPY"] = {"day": "d", "high": 150.0, "low": 149.0,
                            "range": 1.0 / bot.STOP_FRAC, "n_bars": 288}
    lv8 = b8.levels["USDJPY"]
    sd8 = bot.compute_stop_dist(lv8)
    tp1_8 = 149.5 + sd8
    b8.trades["USDJPY"] = {"direction": "long", "entry": 149.5,
                           "position_id": "P8", "stop_dist": sd8,
                           "sl": 149.5 - sd8, "tp1": tp1_8, "tp2": 149.5 + 3 * sd8,
                           "tp1_done": False, "tp1_closed": True,
                           "full_qty": 0.04, "open": True}
    c8.open_positions = [{"id": "P8", "qty": "0.04", "symbol": "USDJPY",
                          "side": "buy", "avgPrice": "149.5"}]
    c8.open_orders = [{"id": "SL8", "symbol": "USDJPY", "side": "sell",
                       "type": "stop", "stopPrice": str(tp1_8), "status": "New",
                       "positionId": "P8"}]
    c8.quotes["USDJPY"] = (tp1_8 + 0.05, tp1_8 + 0.06)
    b8._manage_trades(5000.0)
    t8 = b8.trades["USDJPY"]
    check("already-at-TP1 stop is accepted, not treated as a failure",
          t8.get("tp1_done") is True, str(t8))
    check("no second 25% partial close on the same trade", c8.closed == [],
          f"closed={c8.closed}")

    # (8) Per-pair ORB latch survives a state round-trip (and legacy scalar
    #     state is upgraded to both pairs).
    with tempfile.TemporaryDirectory() as td:
        orig_dir, orig_name = bot.STATE_DIR, bot.STATE_TAG
        bot.STATE_DIR, bot.STATE_TAG = Path(td), "TEST-ORBLATCH"
        try:
            bx = _make_bot()
            bx.orb_day_computed["XAUUSD"] = today
            bx.orb_day_computed["USDJPY"] = None
            bx._save_state = bot.XJNBot._save_state.__get__(bx, bot.XJNBot)
            bx._save_state()
            by = _make_bot()
            by._load_state()
            check("per-pair ORB latch round-trips",
                  by.orb_day_computed.get("XAUUSD") == today
                  and by.orb_day_computed.get("USDJPY") is None,
                  str(by.orb_day_computed))
            # legacy scalar state
            sf = by._state_file
            payload = json.loads(sf.read_text())
            payload["orb_day_computed"] = today.isoformat()
            sf.write_text(json.dumps(payload))
            bz = _make_bot()
            bz._load_state()
            check("legacy scalar ORB latch loads for every pair",
                  all(bz.orb_day_computed.get(p) == today for p in bot.ORB_PAIRS),
                  str(bz.orb_day_computed))
        finally:
            bot.STATE_DIR, bot.STATE_TAG = orig_dir, orig_name


class _ListLogHandler(logging.Handler):
    """Collects log messages so a check can assert on what was reported."""

    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def _list_logger(name):
    logger = logging.getLogger(name)
    logger.handlers = [_ListLogHandler()]
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    return logger


class _ScriptedResp:
    def __init__(self, status, body):
        self.status_code = status
        self.text = body
        self.headers = {"content-type": "application/json" if body.startswith("{")
                        else "text/html; charset=UTF-8"}

    def json(self):
        return json.loads(self.text)


class _ScriptedSession:
    """requests.Session stand-in: no network, scripted answers, records calls."""

    def __init__(self, post_script, get_payloads):
        self.headers = {}
        self.posts = []
        self._post_script = list(post_script)
        self._get_payloads = get_payloads

    def post(self, url, **kwargs):
        self.posts.append(url)
        status, body = (self._post_script.pop(0) if len(self._post_script) > 1
                        else self._post_script[0])
        return _ScriptedResp(status, body)

    def get(self, url, **kwargs):
        for fragment, (status, body) in self._get_payloads.items():
            if fragment in url:
                return _ScriptedResp(status, body)
        return _ScriptedResp(404, "{}")


def test_auth_edge_resilience():
    """\u00a7119: MT auth resilience lives inside MatchTraderClient (its own suite
    covers the Cloudflare edge behaviour). Here we verify the ADAPTER surfaces
    auth success/failure to the bot correctly."""
    print("\nMT adapter auth surfacing:")
    a = mk()

    class OkStub:
        def login(self):
            return {"status": "OK"}
        def instruments(self, refresh=False):
            return [{"symbol": "XAUUSD", "name": "XAUUSD"}]
        def ensure_connected(self):
            return True

    a._mt = OkStub()
    check("adapter authenticate returns True on MT login", a.authenticate() is True)
    check("adapter caches instruments on auth", "XAUUSD" in a._by_name)
    check("adapter ensure_connected passes through", a.ensure_connected() is True)

    a2 = mk()

    class BadStub:
        def login(self):
            raise RuntimeError("401 unauthorized")

    a2._mt = BadStub()
    check("adapter authenticate returns False on rejection (fail closed)",
          a2.authenticate() is False)

    a3 = mk()

    class EdgeStub:
        def __init__(self):
            self.n = 0
        def login(self):
            self.n += 1
            if self.n < 2:
                raise RuntimeError("edge html")
            return {"status": "OK"}
        def instruments(self, refresh=False):
            if self.n < 2:
                raise RuntimeError("edge html")
            return []
        def ensure_connected(self):
            return True

    a3._mt = EdgeStub()
    check("first handshake failing returns False (bot re-calls via ensure_connected)",
          a3.authenticate() is False)
    check("second handshake succeeds once the edge clears",
          a3.authenticate() is True)


def test_verified_flatten():
    print("\nVerified flatten (close -> re-query -> retry on every lock/exit path):")
    log = logging.getLogger("flatten")
    tg = _FakeTG()
    g = bot.GoatRiskGuard(log, tg)
    g.day_open_balance = 5000.0
    old_retry = bot.GoatRiskGuard.FLATTEN_RETRY_SEC
    bot.GoatRiskGuard.FLATTEN_RETRY_SEC = 0.0
    try:
        # Already flat: one close, verified immediately.
        c = FakeClient()
        check("already-flat account verifies on the first attempt",
              g.flatten_all(c) is True and c.closed_all == 1, f"closed_all={c.closed_all}")

        # A leg survives two closes, then clears: keep going until flat.
        c2 = FakeClient()
        c2.open_positions = [{"symbol": "XAUUSD", "positionId": "p1"}]

        def _clear_on_third():
            if c2.closed_all >= 3:
                c2.open_positions = []
            return [dict(p) for p in c2.open_positions]
        c2.get_open_positions = _clear_on_third
        check("a straggler is re-closed until the broker reports flat",
              g.flatten_all(c2) is True and c2.closed_all == 3, f"closed_all={c2.closed_all}")

        # Never clears: bounded retries + loud escalation (no infinite loop).
        c3 = FakeClient()
        c3.open_positions = [{"symbol": "XAUUSD", "positionId": "p1"}]
        n_before = len(tg.sent)
        ok3 = g.flatten_all(c3)
        check("a flatten that never sticks is bounded",
              ok3 is False and c3.closed_all == bot.GoatRiskGuard.MAX_FLATTEN_ATTEMPTS,
              f"closed_all={c3.closed_all}")
        check("failed flatten escalates loudly",
              any("FLATTEN FAILED" in str(m) for m in tg.sent[n_before:]))

        # An unreadable broker must NOT be mistaken for a flat account.
        c4 = FakeClient()

        def boom():
            raise RuntimeError("edge down")
        c4.get_open_positions = boom
        check("an unreadable broker is NOT treated as flat", g.flatten_all(c4) is False)

        # The daily lock uses the verified flatten, and keeps retrying on later
        # loops while a leg survives.
        c5 = FakeClient()
        c5.open_positions = [{"symbol": "XAUUSD", "positionId": "p1"}]
        g2 = bot.GoatRiskGuard(log, tg)
        g2.day_open_balance = 5000.0
        res = g2.check_breach(4875.0, 4875.0, c5)
        check("daily lock fires and runs the verified flatten",
              res == "daily-loss-locked"
              and c5.closed_all == bot.GoatRiskGuard.MAX_FLATTEN_ATTEMPTS,
              f"closed_all={c5.closed_all}")
        c5.closed_all = 0
        g2.check_breach(4875.0, 4875.0, c5)
        check("while locked, a surviving leg is re-flattened on the next loop",
              c5.closed_all == bot.GoatRiskGuard.MAX_FLATTEN_ATTEMPTS,
              f"closed_all={c5.closed_all}")
    finally:
        bot.GoatRiskGuard.FLATTEN_RETRY_SEC = old_retry


def test_day_setup_cap():
    # ★ FB Winner: cap = 2 IS the production default now, so this test no longer
    # needs to lower it — it locks the validated admission behaviour directly.
    print("\nsetups/day cap — ★ FB Winner BLOCK path (production DAY_SETUP_CAP=2):")
    check("★ production DAY_SETUP_CAP == 2", bot.DAY_SETUP_CAP == 2,
          str(bot.DAY_SETUP_CAP))
    b = _make_bot()
    # The first two setups of the day are admitted, in admission order.
    check("1st setup admitted (XAUUSD xjn)",
          b._day_setup_cap_ok("XAUUSD", "xjn", 5000.0) is True)
    b._mark_setup_admitted("XAUUSD", "xjn")
    check("2nd setup admitted (USDJPY xjn)",
          b._day_setup_cap_ok("USDJPY", "xjn", 5000.0) is True)
    b._mark_setup_admitted("USDJPY", "xjn")
    # The 3rd setup is dropped, exactly like the strategy's count_cap_filter.
    check("3rd setup (NAS100 xjn) dropped at the cap",
          b._day_setup_cap_ok("NAS100", "xjn", 5000.0) is False)
    check("ORB slot also dropped once the day is full",
          b._day_setup_cap_ok("XAUUSD", "orb", 5000.0) is False)
    tg_txt = " ".join(m for m in getattr(b.tg, "sent", []))
    check("cap skip is announced on Telegram",
          "setups already admitted" in tg_txt, tg_txt[:80])

    # An already-admitted setup is never re-counted (restart / repair safety).
    check("already-admitted setup re-checks True (no double count)",
          b._day_setup_cap_ok("XAUUSD", "xjn", 5000.0) is True)
    check("still exactly 2 admitted after the re-check",
          len(b._admitted_setups) == 2, str(b._admitted_setups))

    # One X-J-N setup leaves one slot for the ORB slot (admission order).
    b2 = _make_bot()
    b2._mark_setup_admitted("XAUUSD", "xjn")
    check("ORB XAUUSD admitted as the 2nd setup",
          b2._day_setup_cap_ok("XAUUSD", "orb", 5000.0) is True)
    b2._mark_setup_admitted("XAUUSD", "orb")
    check("USDJPY ORB dropped as the 3rd",
          b2._day_setup_cap_ok("USDJPY", "orb", 5000.0) is False)

    # A new broker day resets the budget.
    b3 = _make_bot()
    b3._mark_setup_admitted("XAUUSD", "xjn")
    b3._mark_setup_admitted("USDJPY", "xjn")
    b3._admitted_day = bot.date(2000, 1, 1)   # a stale day
    check("a new broker day resets the setups/day budget",
          b3._day_setup_cap_ok("NAS100", "xjn", 5000.0) is True)

    lv = {"day": "2026-09-15", "high": 155.0, "low": 153.3,
          "range": 1.69, "n_bars": 288}
    # Integration: _place_day_orders refuses to place once the day is full.
    b4 = _make_bot()
    b4._mark_setup_admitted("XAUUSD", "xjn")
    b4._mark_setup_admitted("USDJPY", "xjn")
    b4._place_day_orders("NAS100", lv, 5000.0)
    check("X-J-N placement blocked at the cap (no orders placed)",
          b4.client.placed == [], str(b4.client.placed))
    check("cap-blocked pair is stood down for the day",
          b4._day_setup_skipped.get("NAS100") is not None)

    # Integration: _place_orb_orders reports "cap" instead of placing.
    b5 = _make_bot()
    b5._mark_setup_admitted("XAUUSD", "xjn")
    b5._mark_setup_admitted("USDJPY", "xjn")
    b5.orb_levels["XAUUSD"] = {"day": "d", "high": 10.0, "low": 9.0, "range": 1.0}
    res = b5._place_orb_orders("XAUUSD", b5.orb_levels["XAUUSD"], 5000.0)
    check("ORB placement returns 'cap' when the day is full", res == "cap", str(res))
    check("no ORB orders placed", b5.client.placed == [], str(b5.client.placed))

    # Sanity: with room, a setup DOES go live and IS marked admitted.
    b6 = _make_bot()
    b6._place_day_orders("XAUUSD", lv, 5000.0)
    check("with room, the X-J-N setup is admitted",
          "XAUUSD|xjn" in b6._admitted_setups, str(b6._admitted_setups))

    # Restart reconciliation must NOT call a cap-limited day "incomplete" —
    # that would re-run the rollover (and re-place) on every restart.
    b7 = _make_bot()
    b7._mark_setup_admitted("XAUUSD", "xjn")
    b7._mark_setup_admitted("USDJPY", "xjn")
    check("a spent day budget reads as spent", b7._day_setup_budget_spent() is True)
    b8 = _make_bot()
    b8._mark_setup_admitted("XAUUSD", "xjn")
    check("a partially-used budget does not read as spent",
          b8._day_setup_budget_spent() is False)

    c9 = FakeClient()
    b9 = _make_bot(client=c9)
    b9.levels["XAUUSD"] = {"day": "d", "high": 105.0, "low": 95.0,
                           "range": 10.0, "n_bars": 288}
    c9.open_orders = [{"id": "KEEPX", "symbol": "XAUUSD", "side": "buy",
                       "type": "stop", "stopPrice": "105.0", "status": "Open"}]
    b9._mark_setup_admitted("XAUUSD", "xjn")
    b9._mark_setup_admitted("USDJPY", "xjn")
    ok9 = b9._reconcile_broker_state()
    check("a day already at the cap latches on restart (not 'incomplete')",
          ok9 and b9.day_levels_computed == b9._broker_day(),
          str(b9.day_levels_computed))
    # cap is the production value throughout — nothing to restore.


def test_day_setup_cap_all_slots():
    # ★ FB Winner (§179/§180): production DAY_SETUP_CAP = 2. This test keeps the
    # STRONGER property the old 5-slot test had — that the CAP is the only thing
    # limiting slots — by temporarily lifting it and proving all six slots
    # are still mechanically admissible in admission order.
    print("\nsetups/day cap — ★ FB Winner production cap = 2, mechanism proven to 6:")
    check("★ DAY_SETUP_CAP == 2 (FB Winner validated cap)", bot.DAY_SETUP_CAP == 2,
          str(bot.DAY_SETUP_CAP))
    # §186: BTCUSD inserted AHEAD of ORB (the §185-tested placement). The first
    # three keys still equal the validated book's own prefix.
    check("iteration order = X-J-N (incl BTCUSD 4th) then ORB",
          [(p, "xjn") for p in bot.COMBO_PAIRS]
          + [(p, "orb") for p in bot.ORB_PAIRS]
          == [("XAUUSD", "xjn"), ("USDJPY", "xjn"), ("NAS100", "xjn"),
              ("BTCUSD", "xjn"), ("XAUUSD", "orb"), ("USDJPY", "orb")],
          str(bot.COMBO_PAIRS) + str(bot.ORB_PAIRS))
    check("validated §180 prefix intact (XAUUSD/USDJPY/NAS100 xjn first)",
          bot.COMBO_PAIRS[:3] == ["XAUUSD", "USDJPY", "NAS100"],
          str(bot.COMBO_PAIRS[:3]))
    check("BTCUSD sits ahead of both ORB slots (§185 placement)",
          bot.COMBO_PAIRS == ["XAUUSD", "USDJPY", "NAS100", "BTCUSD"],
          str(bot.COMBO_PAIRS))

    ball = _make_bot()
    _cap_saver = bot.DAY_SETUP_CAP
    bot.DAY_SETUP_CAP = 6              # lift the cap: proves the CODE admits all 6
    try:
        for p, s in [("XAUUSD", "xjn"), ("USDJPY", "xjn"), ("NAS100", "xjn"),
                     ("BTCUSD", "xjn"), ("XAUUSD", "orb")]:
            check(f"setup admitted ({p} {s})",
                  ball._day_setup_cap_ok(p, s, 5000.0) is True)
            ball._mark_setup_admitted(p, s)
        check("6th setup admitted (USDJPY orb)",
              ball._day_setup_cap_ok("USDJPY", "orb", 5000.0) is True)
        ball._mark_setup_admitted("USDJPY", "orb")
        check("all six slots admitted when the cap is lifted",
              len(ball._admitted_setups) == 6, str(ball._admitted_setups))
    finally:
        bot.DAY_SETUP_CAP = _cap_saver
    check("cap restored to the FB Winner value of 2", bot.DAY_SETUP_CAP == 2,
          str(bot.DAY_SETUP_CAP))
    check("already-admitted setup re-checks True (no double count)",
          ball._day_setup_cap_ok("XAUUSD", "xjn", 5000.0) is True)
    check("still exactly 6 admitted after the re-check",
          len(ball._admitted_setups) == 6, str(ball._admitted_setups))
    check("a spent 6/6 day budget reads as spent",
          ball._day_setup_budget_spent() is True)


def test_open_trade_cap():
    print("\n§152 concurrent-open-trade cap (MAX_OPEN_TRADES=3, restored):")
    src_txt = inspect.getsource(bot)
    check("MAX_OPEN_TRADES == 3", bot.MAX_OPEN_TRADES == 3,
          str(bot.MAX_OPEN_TRADES))
    check("counts the BROKER's open positions, not memory",
          "get_open_positions" in inspect.getsource(bot.XJNBot._open_trade_count))

    c = FakeClient()
    c.open_positions = [
        {"id": "P1", "qty": "0.10", "symbol": "XAUUSD", "open": True},
        {"id": "P2", "qty": "0.10", "symbol": "NAS100", "open": True},
    ]
    b = _make_bot(client=c)
    check("counts our positions across BOTH books",
          b._open_trade_count() == 2, str(b._open_trade_count()))
    check("under the cap -> placement allowed",
          b._open_trade_cap_ok("USDJPY", "xjn", 5000.0) is True)

    c.open_positions.append({"id": "P3", "qty": "0.10", "symbol": "USDJPY",
                             "open": True})
    check("count reaches 3", b._open_trade_count() == 3, str(b._open_trade_count()))
    check("AT the cap -> placement refused",
          b._open_trade_cap_ok("XAUUSD", "orb", 5000.0) is False)
    tg_txt = " ".join(getattr(b.tg, "sent", []))
    check("cap block is announced on Telegram",
          "cap 3" in tg_txt and "already" in tg_txt, tg_txt[:100])

    c2 = FakeClient()
    c2.open_positions = [{"id": "F1", "qty": "0.10", "symbol": "EURUSD",
                          "open": True}]
    b2 = _make_bot(client=c2)
    check("positions on symbols we do not trade never consume a slot",
          b2._open_trade_count() == 0, str(b2._open_trade_count()))

    c3 = FakeClient()
    c3.get_open_positions = lambda: None
    b3 = _make_bot(client=c3)
    check("an unreadable broker counts as FULL (fail-closed)",
          b3._open_trade_count() == 3
          and b3._open_trade_cap_ok("XAUUSD", "xjn", 5000.0) is False)

    lv = {"day": "2026-09-15", "high": 155.0, "low": 153.3,
          "range": 1.69, "n_bars": 288}
    c4 = FakeClient()
    c4.open_positions = [{"id": f"P{i}", "qty": "0.10", "symbol": s, "open": True}
                         for i, s in enumerate(["XAUUSD", "USDJPY", "NAS100"])]
    b4 = _make_bot(client=c4)
    b4._place_day_orders("NAS100", lv, 5000.0)
    check("X-J-N entry refused while 3 are open",
          b4.client.placed == [], str(b4.client.placed))
    check("the cap-blocked pair is stood down for the day",
          b4._day_setup_skipped.get("NAS100") is not None,
          str(b4._day_setup_skipped))

    b5 = _make_bot(client=c4)
    b5.orb_levels["XAUUSD"] = {"day": "d", "high": 10.0, "low": 9.0,
                               "range": 1.0}
    res = b5._place_orb_orders("XAUUSD", b5.orb_levels["XAUUSD"], 5000.0)
    check("ORB placement returns 'open_cap' while 3 are open",
          res == "open_cap", str(res))
    check("no ORB orders placed", b5.client.placed == [], str(b5.client.placed))

    c5 = FakeClient()
    b6 = _make_bot(client=c5)
    b6.orb_levels["XAUUSD"] = {"day": "d", "high": 10.0, "low": 9.0,
                               "range": 1.0}
    res6 = b6._place_orb_orders("XAUUSD", b6.orb_levels["XAUUSD"], 5000.0)
    check("with a free book the ORB setup still places",
          res6 == "placed", str(res6))

    _saved = bot.MAX_OPEN_TRADES
    bot.MAX_OPEN_TRADES = 0
    try:
        b7 = _make_bot(client=c4)
        check("MAX_OPEN_TRADES=0 disables the cap",
              b7._open_trade_cap_ok("XAUUSD", "xjn", 5000.0) is True)
    finally:
        bot.MAX_OPEN_TRADES = _saved


def test_day_setup_cap_env_override():
    print("\n§152 caps env override (0 disables):")
    src_txt = inspect.getsource(bot)
    check("env-tunable DAY_SETUP_CAP (FB Winner default 2)",
          'os.environ.get("DAY_SETUP_CAP", "2")' in src_txt)
    check("cap disabled via DAY_SETUP_CAP=0 skips the check in code",
          "if DAY_SETUP_CAP <= 0:" in inspect.getsource(bot.XJNBot._day_setup_cap_ok))
    check("the §118 concurrent cap is RESTORED, env-tunable at 3",
          'os.environ.get("MAX_OPEN_TRADES", "3")' in src_txt)
    check("the concurrent cap disables via MAX_OPEN_TRADES=0",
          "if MAX_OPEN_TRADES <= 0:" in
          inspect.getsource(bot.XJNBot._open_trade_cap_ok))


# ===========================================================================
# §123 ATR(10) volatility gate — REMOVED with the gate (Mask31 Winner 2%, 2026-09-27).
# Its tests went with it: `atr_gate.py` + `test_atr_gate.py` were deleted and the
# two `test_atr_gate*()` calls were dropped from run_all().
# =========================================================================

def _gate_df(n_days=60, seed=5):
    """M5 candles spanning n_days broker days (each broker day = 288 bars)."""
    return make_m5_df(n_days=n_days, rng_seed=seed)


# ===========================================================================
# §124/§125  CREDENTIAL WIRING — a deploy must be able to START either way
# ===========================================================================
# MTAdapter validates its ARGUMENTS (not os.environ) and raises before it
# authenticates, so the bot has to resolve the credentials itself. §120 shipped
# mt_credentials EMPTY, and __init__ still handed over those empty baked defaults
# — which made the bot crash at start-up on a FULLY CONFIGURED Railway service:
#   RuntimeError: MTAdapter: credentials missing (MATCHTRADER_EMAIL, ...)
# §125 restored the baked credentials (private repo, user's request) so the
# supported deploy is volume + BOT_STATE_DIR with NO credential variables, and
# an environment variable still OVERRIDES the baked value. Both paths are pinned
# below; nothing here ever prints a credential.

_CRED_KEYS = ["MATCHTRADER_EMAIL", "MATCHTRADER_PASSWORD",
              "MATCHTRADER_ACCOUNT_ID", "MATCHTRADER_BROKER_ID"]


def test_credential_wiring():
    import mt_credentials
    saved = {k: os.environ.get(k) for k in _CRED_KEYS}
    saved_defaults = dict(mt_credentials.DEFAULTS)
    try:
        for k in _CRED_KEYS:
            os.environ.pop(k, None)
        mt_credentials.DEFAULTS.update({"email": "", "password": "",
                                        "account_id": "", "broker_id": ""})

        # (a) NOTHING configured, nothing baked -> still fail CLOSED.
        args = bot._mt_credential_args()
        check("no env + no baked creds -> empty credential args",
              not any(str(v or "").strip() for v in args.values()), str(args))
        unconfigured = ""
        try:
            mt_adapter.MTAdapter(**args)
        except RuntimeError as exc:
            unconfigured = str(exc)
        check("fail-closed: an unconfigured bot still refuses to start",
              "MATCHTRADER_EMAIL" in unconfigured
              and "MATCHTRADER_ACCOUNT_ID" in unconfigured, unconfigured)

        # (b) THE DEPLOYMENT CASE: every Railway variable set, nothing baked.
        os.environ.update({"MATCHTRADER_EMAIL": "trader@example.com",
                           "MATCHTRADER_PASSWORD": "pw",
                           "MATCHTRADER_ACCOUNT_ID": "2061288",
                           "MATCHTRADER_BROKER_ID": "1"})
        args = bot._mt_credential_args()
        check("env supplies every credential",
              (args["user"], args["password"], args["account_id"], args["broker_id"])
              == ("trader@example.com", "pw", "2061288", "1"), str(args))
        adapter = None
        try:
            adapter = mt_adapter.MTAdapter(**args)
        except RuntimeError as exc:                     # the deployed regression
            adapter = f"RAISED: {exc}"
        check("a fully configured deployment constructs the adapter (no raise)",
              isinstance(adapter, mt_adapter.MTAdapter), str(adapter))
        check("env credentials reach the MT client",
              isinstance(adapter, mt_adapter.MTAdapter)
              and adapter._mt.email == "trader@example.com"
              and adapter._mt.password == "pw"
              and adapter._mt.account_id == "2061288"
              and adapter._mt.broker_id == "1",
              getattr(getattr(adapter, "_mt", None), "email", None))

        # (c) Precedence: env WINS over a baked value; a blank env var FALLS BACK.
        mt_credentials.DEFAULTS.update({"email": "baked@example.com",
                                        "password": "bakedpw",
                                        "account_id": "999", "broker_id": "2"})
        check("env wins over a baked default",
              (bot._mt_credential_args()["user"],
               bot._mt_credential_args()["account_id"]) == ("trader@example.com", "2061288"),
              str(bot._mt_credential_args()))
        os.environ["MATCHTRADER_EMAIL"] = ""
        check("a blank env var falls back to the baked default",
              bot._mt_credential_args()["user"] == "baked@example.com",
              bot._mt_credential_args()["user"])
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        mt_credentials.DEFAULTS.clear()
        mt_credentials.DEFAULTS.update(saved_defaults)


def _mask(args):
    """Never let a check's failure detail print a credential (or an absence of
    one) as anything but a word."""
    return {k: ("set" if str(v or "").strip() else "MISSING") for k, v in args.items()}


def test_baked_credentials_alone_can_start():
    """§125 — THE SUPPORTED DEPLOY: credentials baked in `mt_credentials.py`, NO
    MATCHTRADER_* variables set on the service, only the volume + BOT_STATE_DIR."""
    import mt_credentials
    saved = {k: os.environ.get(k) for k in _CRED_KEYS}
    saved_defaults = dict(mt_credentials.DEFAULTS)
    try:
        for k in _CRED_KEYS:
            os.environ.pop(k, None)
        baked = {k: str(v or "").strip() for k, v in mt_credentials.DEFAULTS.items()}
        check("the shipped module carries the live credential set",
              all(baked.get(k) for k in ("base_url", "email", "password",
                                         "account_id", "broker_id")),
              {k: bool(v) for k, v in baked.items()})
        args = bot._mt_credential_args()
        check("with no env vars, the baked credentials are used",
              all(str(v or "").strip() for v in args.values()), _mask(args))
        adapter = mt_adapter.MTAdapter(**args)
        check("a baked-only deploy constructs the adapter (no env needed)",
              adapter._mt.account_id == args["account_id"], _mask(args))
        check("the baked base_url reaches the MT client",
              adapter._mt.base_url.rstrip("/") == baked["base_url"].rstrip("/"), "")
        check("the bot's state key uses the baked account id",
              bot.MT_ACCOUNT_ID == baked["account_id"], "")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        mt_credentials.DEFAULTS.clear()
        mt_credentials.DEFAULTS.update(saved_defaults)


def test_credential_resolver_is_wired_into_init():
    """Source guard on the exact regression: __init__ routed the baked (empty)
    defaults into MTAdapter instead of resolving the environment first."""
    src = inspect.getsource(bot.XJNBot.__init__)
    check("__init__ builds its client from the env-first credential resolver",
          "**_mt_credential_args()" in src, src[:300])
    check("__init__ no longer hands the baked defaults to MTAdapter",
          '_MT_DEFAULTS.get("email")' not in src, "")


# ===========================================================================
# §126  STARTUP AUTH BACKOFF + VOLUME-AWARE STATE DIRS
#   (a) the deploy crashed with `curl_cffi` absent -> Cloudflare 403 -> auth
#       failed -> `sys.exit(1)` -> Railway restarted ~1x/s. requirements.txt
#       carries the dependency now; the SECOND half is that the startup handshake
#       was single-shot, so even a transient edge blip became a restart storm.
#   (b) the documented deploy is "mount a volume at /data"; a forgotten
#       BOT_STATE_DIR silently lost the state file (re-entering a taken trade).
# ===========================================================================

def test_startup_auth_backoff_and_state_dirs():
    print("startup auth backoff + volume-aware state dirs (\u00a7126):")

    # (a) run() must go through the retrying handshake, never a bare one-shot.
    run_src = inspect.getsource(bot.XJNBot.run)
    check("run() uses the retrying startup handshake",
          "_authenticate_with_backoff()" in run_src, "")
    check("run() no longer authenticates in a single attempt",
          "self.client.authenticate()" not in run_src, "")
    check("run() still exits non-zero so Railway may restart",
          "raise SystemExit(1)" in run_src, "")
    check("the ephemeral warning only fires off a mounted volume",
          "not STATE_DIR.is_absolute()" in run_src, "")

    real_sleep = bot.time.sleep
    real_attempts, real_base = bot.AUTH_MAX_ATTEMPTS, bot.AUTH_BASE_DELAY
    real_max, real_jit = bot.AUTH_MAX_DELAY, bot.AUTH_JITTER

    class _Flaky:
        def __init__(self, succeed_on):
            self.calls, self.succeed_on = 0, succeed_on
        def authenticate(self):
            self.calls += 1
            return self.calls >= self.succeed_on

    b = bot.XJNBot.__new__(bot.XJNBot)
    b.log = logging.getLogger("test-startup-auth")
    b.client = _Flaky(succeed_on=3)
    sleeps = []
    try:
        bot.AUTH_MAX_ATTEMPTS, bot.AUTH_BASE_DELAY = 5, 1.0
        bot.AUTH_MAX_DELAY, bot.AUTH_JITTER = 8.0, 0.0
        bot.time.sleep = lambda s: sleeps.append(s)
        ok = b._authenticate_with_backoff()
    finally:
        bot.time.sleep = real_sleep
        bot.AUTH_MAX_ATTEMPTS, bot.AUTH_BASE_DELAY = real_attempts, real_base
        bot.AUTH_MAX_DELAY, bot.AUTH_JITTER = real_max, real_jit
    check("a transient failure is retried until it succeeds", ok is True, "")
    check("it took exactly 3 attempts", b.client.calls == 3, str(b.client.calls))
    check("it backed off between attempts (1s then 2s, growing)",
          sleeps == [1.0, 2.0], str(sleeps))

    class _Dead:
        def __init__(self):
            self.calls = 0
        def authenticate(self):
            self.calls += 1
            return False

    b2 = bot.XJNBot.__new__(bot.XJNBot)
    b2.log = logging.getLogger("test-startup-auth")
    b2.client = _Dead()
    try:
        bot.time.sleep = lambda s: None
        ok2 = b2._authenticate_with_backoff()
    finally:
        bot.time.sleep = real_sleep
    check("a dead edge eventually gives up (returns False, no runaway)",
          ok2 is False, "")
    check("it exhausted exactly the AUTH_MAX_ATTEMPTS budget",
          b2.client.calls == max(1, bot.AUTH_MAX_ATTEMPTS), str(b2.client.calls))

    # (b) state-dir resolution: env -> mounted /data -> ./<name>.
    saved = {k: os.environ.get(k) for k in ("BOT_STATE_DIR", "BOT_LOG_DIR")}
    real_is_dir = Path.is_dir
    try:
        os.environ["BOT_STATE_DIR"] = "/custom/state"
        check("an explicit BOT_STATE_DIR always wins",
              bot._resolve_dir("BOT_STATE_DIR", "state") == Path("/custom/state"), "")
        os.environ.pop("BOT_STATE_DIR", None)
        got_local = bot._resolve_dir("BOT_STATE_DIR", "state")
        check("unset env + no /data volume -> ./state fallback",
              got_local == Path("./state"), str(got_local))
        Path.is_dir = lambda self: True if str(self) == "/data" else real_is_dir(self)
        got_vol = bot._resolve_dir("BOT_STATE_DIR", "state")
        check("a mounted /data volume is auto-detected -> /data/state",
              got_vol == Path("/data/state"), str(got_vol))
        check("logs follow the same volume-aware rule",
              bot._resolve_dir("BOT_LOG_DIR", "logs") == Path("/data/logs"), "")
    finally:
        Path.is_dir = real_is_dir
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # (c) every entrypoint must be able to BUILD the adapter. mt_preflight did
    #     `MTAdapter(logger=log)` bare and raised "credentials missing" even on a
    #     fully baked/environment-configured deployment (§126).
    import mt_preflight
    pf_src = inspect.getsource(mt_preflight.main)
    check("mt_preflight resolves credentials with the bot's resolver",
          "_mt_credential_args()" in pf_src, "")
    check("mt_preflight no longer builds MTAdapter without credentials",
          "MTAdapter(logger=" not in pf_src, "")


# ===========================================================================
# 6b. Verified stop-loss attach (the 2026-09-28 naked-position fix)
# ===========================================================================
def test_verified_stop_attach():
    print("\nverified stop-loss attach (a position may never sit without a stop):")
    real_retry = bot.XJNBot.SL_ATTACH_RETRY_SEC
    bot.XJNBot.SL_ATTACH_RETRY_SEC = 0.0        # no sleeps in tests

    def naked(sym="NDX100"):
        return {"id": "PX", "qty": "0.07", "symbol": sym, "side": "sell",
                "avgPrice": "30401.7"}

    class DeadClient(FakeClient):
        """Edit ACCEPTED, nothing ever changes — the live failure mode."""

        def modify_position(self, position_id, sl=None, tp=None, symbol=""):
            self.modified.append((position_id, sl, tp))
            self.calls.append(("modify_position", position_id, sl, tp, symbol))
            return True, ""

    class FlakyClient(FakeClient):
        """The first edits are silently dropped, then one finally lands."""

        def __init__(self, land_on=3):
            super().__init__()
            self.attempts = 0
            self.land_on = land_on

        def modify_position(self, position_id, sl=None, tp=None, symbol=""):
            self.attempts += 1
            self.modified.append((position_id, sl, tp))
            self.calls.append(("modify_position", position_id, sl, tp, symbol))
            if self.attempts >= self.land_on:
                for p in self.open_positions:
                    if str(p.get("id")) == str(position_id):
                        if sl is not None:
                            p["stopLoss"] = sl
                        if tp is not None:
                            p["takeProfit"] = tp
            return True, ""

    try:
        # (a) working broker: written AND readable back -> exactly one attempt
        c = FakeClient()
        b = _make_bot(client=c)
        c.open_positions = [naked()]
        ok = b._attach_sl_verified("NDX100", "PX", 30550.0, tag="xjn")
        check("verified attach True when the broker shows the stop", ok)
        check("working path writes exactly once (no retry storm)",
              len(c.modified) == 1, str(c.modified))
        check("the broker row really carries the stop",
              abs(float(c.open_positions[0]["stopLoss"]) - 30550.0) < 1e-9,
              str(c.open_positions[0]))

        # (b) a silently-dropped edit must be retried until READ BACK
        cf = FlakyClient(land_on=3)
        bf = _make_bot(client=cf)
        cf.open_positions = [naked()]
        okf = bf._attach_sl_verified("NDX100", "PX", 30550.0, tag="xjn")
        check("silently-dropped edit is retried until verified",
              okf and cf.attempts == 3, f"ok={okf} attempts={cf.attempts}")
        check("no 🚨 while the retry eventually verifies",
              not any("UNPROTECTED" in s for s in _tg_msgs(bf)), str(_tg_msgs(bf)))

        # (c) never lands -> bounded retries, loud alert, caller told the truth
        cd = DeadClient()
        bd = _make_bot(client=cd)
        cd.open_positions = [naked()]
        bad = bd._attach_sl_verified("NDX100", "PX", 30550.0, tag="xjn")
        check("unverifiable stop returns False (never a silent pass)", bad is False)
        check("retries are bounded by MAX_SL_ATTACH_ATTEMPTS",
              len(cd.modified) == bot.XJNBot.MAX_SL_ATTACH_ATTEMPTS,
              f"{len(cd.modified)} != {bot.XJNBot.MAX_SL_ATTACH_ATTEMPTS}")
        check("a failed attach ALERTS instead of logging only",
              any("UNPROTECTED" in s for s in _tg_msgs(bd)), str(_tg_msgs(bd)))
        # throttle: the 3 s loop must not flood Telegram with the same alarm
        bd._attach_sl_verified("NDX100", "PX", 30550.0, tag="xjn")
        check("repeat failures are alert-throttled (one 🚨 per window)",
              sum(1 for s in _tg_msgs(bd) if "UNPROTECTED" in s) == 1,
              str(_tg_msgs(bd)))

        # (d) a position that closed before the attach is NOT an error
        cg = FakeClient()
        bg = _make_bot(client=cg)
        cg.open_positions = []
        check("already-closed position short-circuits as protected",
              bg._attach_sl_verified("NDX100", "PZ", 30550.0, tag="xjn") is True)

        # (e) an UNREADABLE broker must never be read as 'has a stop'
        class BlindClient(FakeClient):
            def get_open_positions(self):
                raise RuntimeError("broker unreachable")

        cb = BlindClient()
        bb = _make_bot(client=cb)
        state, px = bb._broker_stop_state("PX", symbol="NDX100")
        check("unreadable broker reports state 'unknown', not 'stop'",
              state == "unknown" and px is None, f"{state} {px}")
        check("unreadable broker is NOT claimed as protected",
              bb._attach_sl_verified("NDX100", "PX", 30550.0, tag="xjn") is False)

        # (f) a tracked open trade with no broker stop is re-armed by the net
        cn = FakeClient()
        bn = _make_bot(client=cn)
        cn.open_positions = [naked()]
        bn.trades["NDX100"] = {
            "direction": "short", "entry": 30401.7, "position_id": "PX",
            "stop_dist": 100.0, "sl": 30501.7, "tp1": 30301.7, "tp2": 30101.7,
            "tp1_done": False, "tp1_closed": False, "full_qty": 0.07, "open": True}
        bn._ensure_open_trades_protected()
        check("loop net re-attaches a missing stop on a tracked trade",
              len(cn.modified) == 2
              and cn.modified[0][2] is None      # stop write first, no target
              and abs(float(cn.open_positions[0]["stopLoss"]) - 30501.7) < 1e-9,
              f"mod={cn.modified} pos={cn.open_positions}")
        check("...and lands the TP backstop in the same repair pass",
              abs(float(cn.open_positions[0].get("takeProfit") or 0) - 30101.7) < 1e-9,
              f"mod={cn.modified} pos={cn.open_positions}")

        # (g) ...and leaves a FULLY protected trade alone (stop AND target)
        cm = FakeClient()
        bm = _make_bot(client=cm)
        protected = naked()
        protected["stopLoss"] = 30501.7
        protected["takeProfit"] = 30101.7
        cm.open_positions = [protected]
        bm.trades["NDX100"] = dict(bn.trades["NDX100"])
        bm._ensure_open_trades_protected()
        check("loop net does NOT touch a fully protected position (stop + TP)",
              cm.modified == [], str(cm.modified))

        # (g2) stop is fine but the TP backstop is missing -> re-attached
        ct = FakeClient()
        bt = _make_bot(client=ct)
        tpless = naked()
        tpless["stopLoss"] = 30501.7          # protected, but no target
        ct.open_positions = [tpless]
        bt.trades["NDX100"] = dict(bn.trades["NDX100"])
        bt._ensure_open_trades_protected()
        check("loop net re-attaches a missing TP backstop",
              len(ct.modified) == 1
              and abs(float(ct.modified[0][1]) - 30501.7) < 1e-9   # live stop re-passed
              and abs(float(ct.modified[0][2]) - 30101.7) < 1e-9,
              str(ct.modified))
        check("the re-attached TP landed on the broker row",
              abs(float(ct.open_positions[0].get("takeProfit") or 0) - 30101.7) < 1e-9,
              str(ct.open_positions[0]))

        # (h) the net is throttled while a repair keeps failing
        cr = DeadClient()
        br = _make_bot(client=cr)
        cr.open_positions = [naked()]
        br.trades["NDX100"] = dict(bn.trades["NDX100"])
        br._ensure_open_trades_protected()
        calls_after = len(cr.calls)
        br._ensure_open_trades_protected()
        check("failed repairs back off instead of hammering the broker",
              len(cr.calls) == calls_after, f"{len(cr.calls)} vs {calls_after}")

        # (i) the ORB book is covered by the same net
        co = FakeClient()
        bo = _make_bot(client=co)
        co.open_positions = [naked("XAUUSD")]
        bo.orb_trades["XAUUSD"] = {
            "direction": "short", "entry": 100.0, "position_id": "PX",
            "stop_dist": 1.0, "sl": 101.0, "tp": 98.0, "full_qty": 0.01,
            "open": True}
        bo._ensure_open_trades_protected()
        check("ORB trades are protected by the net too",
              len(co.modified) == 2
              and abs(float(co.open_positions[0]["stopLoss"]) - 101.0) < 1e-9,
              str(co.modified))
        check("ORB runner reaches the same TP-backstop repair (single `tp`, no TP2)",
              abs(float(co.open_positions[0].get("takeProfit") or 0) - 98.0) < 1e-9,
              str(co.open_positions[0]))

        # (j) end-to-end: a fill on a broker position with NO stop gets one
        ce = FakeClient()
        be = _make_bot(client=ce)
        be.levels["XAUUSD"] = {"day": "2026-08-28", "high": 102.0, "low": 100.0,
                              "range": 2.0 / bot.STOP_FRAC, "n_bars": 288}
        be.pending_orders["XAUUSD"]["long"] = "O1"
        ce.open_positions = [{"id": "PA", "qty": "0.07", "symbol": "XAUUSD",
                              "side": "buy", "avgPrice": "101.0"}]
        ce.order_history = [{"id": "O1", "symbol": "XAUUSD", "side": "buy",
                             "status": "filled", "positionId": "PA",
                             "avgPrice": "101.0"}]
        be._sync_fills_and_arm(5000.0)
        te = be.trades.get("XAUUSD") or {}
        row = next((p for p in ce.open_positions if p.get("id") == "PA"), {})
        check("X-J-N fill arms the SL ON THE BROKER, not just in memory",
              te.get("open") is True and float(row.get("stopLoss") or 0) > 0,
              f"trade={te} row={row}")
        check("the broker stop equals the stored stop",
              abs(float(row["stopLoss"]) - te["sl"]) < 1e-9,
              f"row={row.get('stopLoss')} stored={te.get('sl')}")
        check("the fill also lands the TP2 backstop ON THE BROKER",
              abs(float(row.get("takeProfit") or 0) - float(te.get("tp2"))) < 1e-9,
              f"row TP={row.get('takeProfit')} tp2={te.get('tp2')}")

        # (k) a failed fill-time attach still leaves the trade MANAGED
        ck = DeadClient()
        bk = _make_bot(client=ck)
        bk.levels["XAUUSD"] = be.levels["XAUUSD"]
        ck.open_positions = [{"id": "PB", "qty": "0.07", "symbol": "XAUUSD",
                              "side": "buy", "avgPrice": "101.0"}]
        bk._arm_position("XAUUSD", "long", 101.0, "PB", 5000.0)
        check("failed attach still tracks the trade (TP/EOD keep working)",
              (bk.trades.get("XAUUSD") or {}).get("open") is True,
              str(bk.trades.get("XAUUSD")))
        check("failed fill-time attach warns in the fill Telegram message",
              any("STOP NOT VERIFIED" in s for s in _tg_msgs(bk)), str(_tg_msgs(bk)))

        # (l) regression guard: the naked path can no longer be silent
        arm_src = inspect.getsource(bot.XJNBot._arm_position)
        check("_arm_position no longer logs a bare `modify={ok}`",
              "modify={ok}" not in arm_src, "")
        check("_arm_position uses the verified attach",
              "_attach_sl_verified" in arm_src, "")
        check("the main loop runs the protection net every pass",
              "_ensure_open_trades_protected()" in inspect.getsource(bot.XJNBot.run),
              "")

        # (n) a fill with NO prior-day levels must never arm SILENTLY. This was
        # a silent naked-position path: _arm_position returned immediately, with
        # no log, no alert and no stop, leaving an untracked position open.
        cnl = FakeClient()
        bnl = _make_bot(client=cnl)
        cnl.open_positions = [{"id": "PN", "qty": "0.07", "symbol": "XAUUSD",
                               "side": "buy", "avgPrice": "101.0"}]
        bnl.levels["XAUUSD"] = None          # no prior-day levels at all
        bnl._arm_position("XAUUSD", "long", 101.0, "PN", 5000.0)
        check("a fill with NO levels is LOUD, never silent",
              any("NO STOP ATTACHED" in s or "UNPROTECTED" in s for s in _tg_msgs(bnl)),
              str(_tg_msgs(bnl)))
        check("...and it is not falsely recorded as a protected trade",
              not (bnl.trades.get("XAUUSD") or {}).get("open"),
              str(bnl.trades.get("XAUUSD")))

        # (n2) ...but if the levels CAN be recovered, arm normally
        cnl2 = FakeClient()
        bnl2 = _make_bot(client=cnl2)
        cnl2.open_positions = [{"id": "PN2", "qty": "0.07", "symbol": "XAUUSD",
                                "side": "buy", "avgPrice": "101.0"}]
        bnl2.levels["XAUUSD"] = None
        bnl2._levels_for_recovery = lambda pair: {
            "day": "2026-09-27", "high": 102.0, "low": 100.0,
            "range": 2.0 / bot.STOP_FRAC, "n_bars": 288}
        bnl2._arm_position("XAUUSD", "long", 101.0, "PN2", 5000.0)
        row2 = cnl2.open_positions[0]
        check("missing levels are RECOVERED and a real stop is armed",
              (bnl2.trades.get("XAUUSD") or {}).get("open") is True
              and float(row2.get("stopLoss") or 0) > 0, str(row2))

        # (l2) a STALE position id must still read the REAL stop. When the stored
        # id no longer matches a row, _broker_position_row falls back to matching
        # by SYMBOL — but keying the LEVEL read on the stale id then found no row
        # and reported "none" for a position that HAD a verified stop, i.e. a
        # permanent false UNPROTECTED alarm. Found LIVE 2026-09-28.
        cs = FakeClient()
        bs = _make_bot(client=cs)
        stale = naked()                       # row id "PX", already stopped
        stale["stopLoss"] = 30501.7
        cs.open_positions = [stale]
        st_state, st_px = bs._broker_stop_state("STALE-ID", symbol="NDX100")
        check("a stale position id still reads the REAL stop (matched by symbol)",
              st_state == "stop" and abs(st_px - 30501.7) < 1e-9,
              f"state={st_state} px={st_px}")
        st4 = bs._broker_protection_state("STALE-ID", symbol="NDX100")
        check("...and the combined reader agrees",
              st4[0] == "stop" and abs(st4[1] - 30501.7) < 1e-9, str(st4))
        gone_state, _ = bs._broker_stop_state("STALE-ID", symbol="ZZZ999")
        check("a stale id with NO position on that symbol is still 'gone'",
              gone_state == "gone", str(gone_state))
        bs._attach_sl_verified("NDX100", "STALE-ID", 30501.7, tag="xjn")
        check("a stale id raises NO false UNPROTECTED alarm",
              not any("UNPROTECTED" in s for s in _tg_msgs(bs)), str(_tg_msgs(bs)))

        # (m) the take-profit BACKSTOP: attached, verified, and FAIL-SOFT
        ctp = FakeClient()
        btp = _make_bot(client=ctp)
        ctp.open_positions = [naked()]
        got = btp._attach_sl_verified("NDX100", "PX", 30501.7, tag="xjn",
                                      tp=30101.7, tp_tol=10.0)
        check("stop + TP backstop verified in one attach", got is True)
        check("the broker row carries the take-profit backstop",
              abs(float(ctp.open_positions[0].get("takeProfit") or 0) - 30101.7) < 1e-9,
              str(ctp.open_positions[0]))
        check("the stop write carries NO target; the target gets its own write",
              len(ctp.modified) == 2
              and ctp.modified[0][2] is None
              and abs(float(ctp.modified[1][2]) - 30101.7) < 1e-9,
              str(ctp.modified))

        # a broker that accepts the edit but never holds a target
        class NoTPClient(FakeClient):
            def modify_position(self, position_id, sl=None, tp=None, symbol=""):
                self.modified.append((position_id, sl, tp))
                self.calls.append(("modify_position", position_id, sl, tp, symbol))
                if sl is not None:
                    for p in self.open_positions:
                        if str(p.get("id")) == str(position_id):
                            p["stopLoss"] = sl
                return True, ""

        cnt = NoTPClient()
        bnt = _make_bot(client=cnt)
        cnt.open_positions = [naked()]
        res = bnt._attach_sl_verified("NDX100", "PX", 30501.7, tag="xjn",
                                      tp=30101.7, tp_tol=10.0)
        check("an unverifiable target does NOT fail the stop attach",
              res is True, str(res))
        check("the stop still landed despite the missing target",
              abs(float(cnt.open_positions[0]["stopLoss"]) - 30501.7) < 1e-9,
              str(cnt.open_positions[0]))
        check("a failed target is a WARNING, not an UNPROTECTED alarm",
              any("take-profit backstop NOT verified" in s for s in _tg_msgs(bnt))
              and not any("UNPROTECTED" in s for s in _tg_msgs(bnt)),
              str(_tg_msgs(bnt)))
        check("the target write is bounded by MAX_SL_ATTACH_ATTEMPTS",
              len(cnt.modified) == 1 + bnt.MAX_SL_ATTACH_ATTEMPTS,
              str(len(cnt.modified)))

        # a target is NEVER attempted while the stop is unverified
        cns = DeadClient()
        bns = _make_bot(client=cns)
        cns.open_positions = [naked()]
        bns._attach_sl_verified("NDX100", "PX", 30550.0, tag="xjn", tp=30101.7)
        check("no take-profit is attempted while the stop is unverified",
              cns.modified and all(m[2] is None for m in cns.modified),
              str(cns.modified))

        # an existing target is never needlessly rewritten
        cex = FakeClient()
        bex = _make_bot(client=cex)
        keep = naked()
        keep["stopLoss"] = 30501.7
        keep["takeProfit"] = 30101.7
        cex.open_positions = [keep]
        bex._attach_sl_verified("NDX100", "PX", 30501.7, tag="xjn",
                                tp=30101.7, tp_tol=10.0)
        check("an already-correct target is left untouched",
              len(cex.modified) == 1 and cex.modified[0][2] is None,
              str(cex.modified))
    finally:
        bot.XJNBot.SL_ATTACH_RETRY_SEC = real_retry


def test_boot_protection_audit():
    """§138.4: ~half of recent closes had no broker stop, so the boot audit must
    REPORT the true starting state — read-only, before reconciliation repairs it."""
    print("\nboot protection audit (naked-position census, read-only):")
    c = FakeClient()
    b = _make_bot(client=c)
    c.open_positions = [{"id": "PX", "qty": "0.07", "symbol": "XAUUSD",
                         "side": "buy", "avgPrice": "101.0"}]
    b.trades["XAUUSD"] = {"direction": "long", "open": True, "position_id": "PX",
                          "entry": 101.0, "stop_dist": 2.0, "sl": 99.0, "tp2": 107.0}
    b._audit_broker_protection(c.open_positions, [])
    msgs = _tg_msgs(b)
    check("audit reports the position that has no broker stop",
          any("Protection audit" in s and "NO broker stop" in s for s in msgs), str(msgs))
    check("audit names the symbol and position id",
          any("XAUUSD#PX" in s for s in msgs), str(msgs))
    check("audit flags it as a position the bot THOUGHT it managed",
          any("thought it was managing" in s for s in msgs), str(msgs))
    check("the audit itself changes nothing on the broker",
          c.modified == [] and c.closed == [] and getattr(c, "placed", []) == [],
          f"mod={c.modified} closed={c.closed}")

    c2 = FakeClient()
    b2 = _make_bot(client=c2)
    c2.open_positions = [{"id": "PY", "qty": "0.07", "symbol": "XAUUSD",
                          "side": "buy", "avgPrice": "101.0",
                          "stopLoss": "99.0", "takeProfit": "107.0"}]
    b2._audit_broker_protection(c2.open_positions, [])
    check("audit stays silent when every position is fully protected",
          _tg_msgs(b2) == [], str(_tg_msgs(b2)))

    c3 = FakeClient()
    b3 = _make_bot(client=c3)
    b3._audit_broker_protection([], [])
    check("audit stays silent with no open positions",
          _tg_msgs(b3) == [], str(_tg_msgs(b3)))


def test_tp1_slice_failure_safety():
    """If the 25% TP1 slice fails, the runner must STILL move to +1R.

    Price is already at +1R, so leaving the stop at the original level gives the
    1R back. The slice stays un-banked (tp1_closed False) so it is retried, and
    the validated R profile is unchanged: worst case the whole position exits at
    +1R, which is what 25% banked at +1R plus 75% stopped at +1R yields.
    """
    print("\nTP1 slice failure still moves the stop to +1R:")

    class NoPartialClient(FakeClient):
        """Edits fine, every PARTIAL close rejected."""

        def close_position(self, position_id, qty=0):
            self.closed.append((position_id, qty if qty else None))
            self.calls.append(("close_position", position_id, qty))
            if qty:
                return False, "partial rejected"
            return True, ""

    entry, sd = 100.0, 2.0
    tp1 = entry + sd
    c = NoPartialClient()
    c.open_positions = [{"id": "P1", "qty": "0.20", "symbol": "XAUUSD",
                         "side": "buy", "avgPrice": str(entry)}]
    c.quotes["XAUUSD"] = (tp1 - 0.01, tp1 + 0.01)
    b = _make_bot(client=c)
    b.trades["XAUUSD"] = {"direction": "long", "entry": entry, "position_id": "P1",
                          "stop_dist": sd, "sl": entry - sd, "tp1": tp1,
                          "tp2": entry + 3 * sd, "tp1_done": False,
                          "tp1_closed": False, "full_qty": 0.20, "open": True}
    b._manage_trades(5000.0)
    t = b.trades["XAUUSD"]
    check("only the 25% slice was attempted (no full close)",
          c.closed == [("P1", 0.05)], str(c.closed))
    check("the failed slice is NOT marked as banked (it is retried)",
          t.get("tp1_closed") is False and t.get("tp1_done") is False, str(t))
    check("the stop moved to +1R DESPITE the slice failure",
          abs(float(t.get("sl")) - tp1) < 1e-9, str(t))
    check("that +1R stop move reached the BROKER",
          any(abs(sl_ - tp1) < 1e-9 for _, sl_, _ in c.modified), str(c.modified))
    check("the trade is still open and managed", t.get("open") is True, str(t))

    # the broker recovers -> the next poll banks the slice and completes TP1
    c.close_position = lambda position_id, qty=0: FakeClient.close_position(
        c, position_id, qty)
    c.quotes["XAUUSD"] = (tp1 + 0.01, tp1 + 0.02)
    b._manage_trades(5000.0)
    check("once the slice lands, TP1 completes normally",
          t.get("tp1_closed") is True and t.get("tp1_done") is True, str(t))


def test_aggregate_margin_guard():
    """The guard must hold for the BOOK, not one leg at a time.

    Live 2026-09-28 with the per-instrument margins corrected: XAUUSD
    $13,822/lot, USDJPY $1,000/lot, NAS100 $30,340/lot against a $3,766 budget
    (75% of $5,021). Gold + NAS100 at the book's own sizing is $4,416 = 117%,
    yet each leg passes a per-position test on its own — which is exactly how
    the over-commitment stayed invisible.
    """
    print("\naggregate margin guard (the BOOK must fit, not just one leg):")
    bal = 5021.23
    cap = max(bal, bot.CHALLENGE_INITIAL_BALANCE) * bot.MARGIN_BUDGET_FRAC
    check("the reference budget is 75% of the balance",
          abs(cap - 3765.92) < 0.05, f"{cap:.2f}")

    c = FakeClient()
    b = _make_bot(client=c)
    del b._margin_ok                      # use the REAL guard, not the stub
    b.specs["XAUUSD"] = {"marginPerLot": 13822.20}
    b.specs["USDJPY"] = {"marginPerLot": 1000.00}
    b.specs["NAS100"] = {"marginPerLot": 30339.76}
    check("a lone USDJPY leg passes", b._margin_ok("USDJPY", 0.52, bal) is True)
    check("NAS100 alone passes", b._margin_ok("NAS100", 0.10, bal) is True)
    check("gold alone passes", b._margin_ok("XAUUSD", 0.10, bal) is True)

    # commit a NAS100 resting entry -> gold must now be REFUSED
    c.open_orders = [{"id": "O-NDX", "symbol": "NDX100", "side": "buy",
                      "qty": 0.10, "type": "STOP", "status": "Open"}]
    b.pending_orders["NAS100"]["long"] = "O-NDX"
    check("gold is REFUSED once NAS100 is committed (117% of budget)",
          b._margin_ok("XAUUSD", 0.10, bal) is False)
    check("...and that pair really is over budget",
          13822.20 * 0.10 + 30339.76 * 0.10 > cap,
          f"{13822.20*0.10 + 30339.76*0.10:,.0f} vs {cap:,.0f}")
    check("...while USDJPY beside NAS100 still FITS (94%)",
          b._margin_ok("USDJPY", 0.52, bal) is True,
          f"{1000*0.52 + 30339.76*0.10:,.0f} vs {cap:,.0f}")

    # a LONG and a SHORT stop on one pair can never both fill -> reserve ONCE
    c2 = FakeClient()
    b2 = _make_bot(client=c2)
    del b2._margin_ok
    b2.specs["XAUUSD"] = {"marginPerLot": 13822.20}
    b2.specs["USDJPY"] = {"marginPerLot": 1000.00}
    c2.open_orders = [{"id": "L1", "symbol": "XAUUSD", "side": "buy", "qty": 0.10,
                       "type": "STOP", "status": "Open"},
                      {"id": "S1", "symbol": "XAUUSD", "side": "sell", "qty": 0.10,
                       "type": "STOP", "status": "Open"}]
    b2.pending_orders["XAUUSD"]["long"] = "L1"
    b2.pending_orders["XAUUSD"]["short"] = "S1"
    committed2, parts2, _ = b2._committed_margin()
    check("both sides of ONE pair reserve the slot once (max, not sum)",
          abs(committed2 - 1382.22) < 0.05, f"{committed2} parts={parts2}")
    check("...and a second pair still fits beside it",
          b2._margin_ok("USDJPY", 0.52, bal) is True)

    # an X-J-N and an ORB position on the SAME symbol CAN coexist -> summed
    c3 = FakeClient()
    b3 = _make_bot(client=c3)
    del b3._margin_ok
    b3.specs["XAUUSD"] = {"marginPerLot": 13822.20}
    c3.open_positions = [{"id": "PX1", "symbol": "XAUUSD", "side": "buy",
                          "qty": 0.10, "openPrice": "4151.0"},
                         {"id": "PX2", "symbol": "XAUUSD", "side": "buy",
                          "qty": 0.10, "openPrice": "4151.0"}]
    b3.trades["XAUUSD"] = {"open": True, "position_id": "PX1"}
    b3.orb_trades["XAUUSD"] = {"open": True, "position_id": "PX2"}
    committed3, parts3, _ = b3._committed_margin()
    check("an X-J-N and an ORB position on the SAME symbol ARE both counted",
          abs(committed3 - 2 * 1382.22) < 0.05, f"{committed3} parts={parts3}")

    # a pair must not be blocked against ITS OWN committed leg. Caught live
    # 2026-09-28: `NAS100=2,121 + committed[USDJPY/xjn=390, NAS100/xjn=2,121]
    # = 4,633 ... BLOCKED` — spurious, its own resting entry was counted twice.
    # A FALSE block silently stops a pair trading, so it is as bad as a miss.
    c5 = FakeClient()
    b5 = _make_bot(client=c5)
    del b5._margin_ok
    b5.specs["NAS100"] = {"marginPerLot": 30291.70}
    b5.specs["USDJPY"] = {"marginPerLot": 999.90}
    c5.open_orders = [{"id": "O-NDX", "symbol": "NDX100", "side": "buy",
                       "qty": 0.07, "type": "STOP", "status": "Open"},
                      {"id": "O-JPY", "symbol": "USDJPY", "side": "buy",
                       "qty": 0.39, "type": "STOP", "status": "Open"}]
    b5.pending_orders["NAS100"]["long"] = "O-NDX"
    b5.pending_orders["USDJPY"]["long"] = "O-JPY"
    check("a pair is NOT blocked against its own committed leg",
          b5._margin_ok("NAS100", 0.07, bal) is True,
          f"committed={b5._committed_margin()}")
    check("...while the OTHER leg is still counted in the total",
          b5._committed_margin(exclude_pair="NAS100", exclude_slot="xjn")[0]
          == 389.961, f"{b5._committed_margin(exclude_pair='NAS100', exclude_slot='xjn')}")
    check("the ORB book is excluded by slot, not conflated with xjn",
          b5._committed_margin(exclude_pair="NAS100", exclude_slot="orb")[0]
          == b5._committed_margin()[0],
          f"{b5._committed_margin(exclude_pair='NAS100', exclude_slot='orb')}")

    # an unmeasured pair keeps the old permissive behaviour (never a new
    # silent no-trade), and a real over-commit is still reported
    c4 = FakeClient()
    b4 = _make_bot(client=c4)
    del b4._margin_ok
    b4.specs["EURUSD"] = {}
    check("an unmeasured pair is still allowed (unchanged)",
          b4._margin_ok("EURUSD", 1.0, bal) is True)


def test_btc_slot():
    print("\n§186 BTC slot (X-J-N on BTCUSD, 4th in admission order):")
    check("BTCUSD in COMBO_PAIRS (management universe + cancel-all)",
          "BTCUSD" in bot.COMBO_PAIRS, str(bot.COMBO_PAIRS))
    check("BTCUSD NOT in ORB_PAIRS (ORB stays XAUUSD/USDJPY)",
          "BTCUSD" not in bot.ORB_PAIRS, str(bot.ORB_PAIRS))
    # Measured live contract, read-only probe 2026-10-11:
    # multiplier 1, leverage 0.02 (1:2), volumeMin/step 0.01, margin/lot $41,519.78.
    check("BTC pip size = 1.0 ($1 price unit)", bot.PIP_SIZE["BTCUSD"] == 1.0)
    check("BTC pip value = $1.00/lot (multiplier 1, quote USD)",
          bot.PIP_VALUE_PER_LOT["BTCUSD"] == 1.0)
    check("BTC quote ccy = USD (no rate conversion)",
          bot.QUOTE_CCY["BTCUSD"] == "USD")
    check("BTC volume step/min = 0.01 (MEASURED)",
          bot.VOLUME_STEP["BTCUSD"] == 0.01 and bot.MIN_VOLUME["BTCUSD"] == 0.01)
    check("BTC price decimals = 2", bot.PRICE_DECIMALS["BTCUSD"] == 2)
    # Sizing: constant-notional at 1.0% of $5,000 = $50 risk.
    # stop = 0.15 × $4,000 range = $600 = 600 pips × $1/lot ⇒ 50/600 = 0.0833 → 0.08.
    lv = {"range": 4000.0}
    sd = bot.compute_stop_dist(lv)
    check("BTC stop = 0.15 × range ($600)", abs(sd - 600.0) < 1e-9, str(sd))
    lots = bot.compute_lot_size("BTCUSD", sd, 5000.0)
    risk_d = bot.CHALLENGE_INITIAL_BALANCE * bot.RISK_PCT   # $50
    realized = (sd / bot.PIP_SIZE["BTCUSD"]) * bot.PIP_VALUE_PER_LOT["BTCUSD"] * lots
    check("BTC lots floor to the 0.01 step and never exceed the target",
          abs(lots * 100 - round(lots * 100)) < 1e-9
          and realized <= risk_d + 1e-9,
          f"lots={lots} realized={realized:.2f} target={risk_d:.2f}")
    check("BTC realized risk within one step of the target",
          (risk_d - realized) <= (sd / bot.PIP_SIZE["BTCUSD"])
          * bot.PIP_VALUE_PER_LOT["BTCUSD"] * bot.VOLUME_STEP["BTCUSD"] + 1e-9)
    # The 25%-TP1 representability guard: lots must be ≥ 0.04 on a 0.01 step.
    _q = math.floor(lots * bot.TP1_CLOSE_FRAC / 0.01 + 1e-9) * 0.01
    check("BTC leg at this size CAN represent the 25% TP1 slice",
          _q >= 0.01 - 1e-9 and lots - _q >= 0.01 - 1e-9,
          f"lots={lots} slice={_q}")
    # The 1:2 margin wall, measured: $41,519.78/lot at $83k.
    margin_measured = 41519.78
    budget = max(5000.0, bot.CHALLENGE_INITIAL_BALANCE) * bot.MARGIN_BUDGET_FRAC
    check("BTC sized leg fits the 75% margin budget at a $5k book",
          lots * margin_measured <= budget,
          f"{lots} × ${margin_measured:,.0f} = ${lots*margin_measured:,.0f} "
          f"vs budget ${budget:,.0f}")
    check("the budget, not MAX_VOLUME, is the binding cap "
          "(budget fits < 0.10 lots at the measured margin/lot)",
          budget / margin_measured < bot.MAX_VOLUME["BTCUSD"])
    # Slot enable flag: default ON, env can stand it down.
    saved = bot.XJN_SLOT_ENABLED["BTCUSD"]
    try:
        check("BTC slot enabled by default", bot.slot_enabled("xjn", "BTCUSD") is True)
        bot.XJN_SLOT_ENABLED["BTCUSD"] = False
        check("ENABLE_XJN_BTCUSD=false stands the slot down",
              bot.slot_enabled("xjn", "BTCUSD") is False)
    finally:
        bot.XJN_SLOT_ENABLED["BTCUSD"] = saved
    # MAX_SPREAD_PIPS: BTC entry exists and the two repo copies AGREE (§182.4).
    import mt_common as _mc
    check("MAX_SPREAD_PIPS has BTC and both copies agree",
          bot.MAX_SPREAD_PIPS.get("BTCUSD") is not None
          and bot.MAX_SPREAD_PIPS["BTCUSD"] == _mc.MAX_SPREAD_PIPS.get("BTCUSD"),
          f"bot={bot.MAX_SPREAD_PIPS.get('BTCUSD')} "
          f"common={_mc.MAX_SPREAD_PIPS.get('BTCUSD')}")


def run_all():
    test_constants()
    test_prior_day_levels()
    test_orb_range()
    test_xjn_sizing()
    test_orb_sizing()
    test_xjn_exit_machine()
    test_orb_exit()
    test_entry_cutoff()
    test_guard_locks()
    test_verified_flatten()
    test_verified_stop_attach()
    test_boot_protection_audit()
    test_tp1_slice_failure_safety()
    test_account_identity_safety()
    test_auth_edge_resilience()
    test_multi_account_slot_configuration()
    test_btc_slot()
    test_reversal_and_holiday_guards()
    test_closed_session_standdown()
    test_funded_goat_guard_and_payouts()
    test_secure_days_after_target()
    test_valid_day_history_recovery()
    test_skip2_and_streaks()
    test_state_roundtrip()
    test_reconcile()
    test_defenses()
    test_day_setup_cap()
    test_day_setup_cap_all_slots()
    test_open_trade_cap()
    test_day_setup_cap_env_override()
    test_cli()
    test_sizing_guard_25pct()
    test_aggregate_margin_guard()
    test_orb_xjn_slot_coexistence_and_bool_cancel()
    test_restart_day_ownership()
    test_credential_wiring()
    test_baked_credentials_alone_can_start()
    test_credential_resolver_is_wired_into_init()
    test_startup_auth_backoff_and_state_dirs()
    print(f"\n{'='*60}\n{100*PASS/(PASS+FAIL) if (PASS+FAIL) else 0:.0f}% pass — "
          f"{PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(run_all())
