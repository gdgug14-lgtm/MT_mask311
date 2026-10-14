#!/usr/bin/env python3
"""
Mask31 Winner 2% — live Match-Trader bot (FundingPips 2-Step Pro evaluation)
═══════════════════════════════════════════════════════════════════════════════
Platform   : Match-Trader (FundingPips) via mt_adapter.MTAdapter
Instruments: XAUUSD + USDJPY + NAS100 + BTCUSD (X-J-N) + XAUUSD + USDJPY (ORB)
Strategy   : **★ FB WINNER STRATEGY** (ported 2026-10-08, §179/§180) — the
             Mask31 winner-A book re-validated and re-sized. THREE knobs changed
             for this port (risk 1.0%/leg, DAY_SETUP_CAP 2, display name); the
             §179/§180 train sweep is what selected them. Prior history: the
             2026-09-29 re-config ran 1.25%/leg with all 5 slots eligible.

             [X-J-N slot — NEW 25%-TP1 exit structure]
               BUY STOP  at prior day's high / SELL STOP at prior day's low
               (max 1 fill per instrument/day), stop = 0.15 × prior range
               2-TP: TP1 +1R CLOSE 25% + SL→TP1 | TP2 +3R runner (75%) | EOD

             [ORB slot — the Mask31 addition, XAUUSD + USDJPY only]
               Opening range = first 24 M5 bars of the UTC day (00:00→01:55)
               BUY STOP at range high / SELL STOP at range low, placed once
               the range locks (~02:00 UTC), max ORB_MAX_TRADES fills/day
               stop = 1.0 × range, single TP at +2R, stop-first exits,
               EOD flatten, 16:30-ET cutoff (same as X-J-N).
               ORB risk = ORB_RISK_MULT × the FB Winner 1.0% X-J-N risk per
               trade. (This file: ORB_RISK_MULT = 0.25 → 0.25% per ORB trade)

             Day cap : at most DAY_SETUP_CAP = 2 SETUPS per broker day, in the
               funding engine's admission order (XAUUSD/USDJPY/NAS100/BTCUSD
               X-J-N, then ORB XAUUSD, ORB USDJPY) — the ★ FB Winner validated cap
               (§179/§180, 2026-10-08), which is exactly
               `nyrange_fp.count_cap_filter(base, 2)`. Was 5 of 5 (§152) and
               2 of 5 before that.
             Trade cap: at most MAX_OPEN_TRADES = 3 positions OPEN at once,
               across BOTH books (the §118 cap, restored 2026-09-29 at 3;
               §134 had removed it). Evaluated when an entry is placed, from
               the BROKER's own open-position count, fail-closed.
             Risk    : RISK_PCT = 1.0% of $5,000 per X-J-N leg (dynamic
                       multiplier by balance: 0.25/0.50/0.75/1.00×). ★ FB Winner
                       — the only size whose OOS pass rate is INSENSITIVE to the
                       daily-DD lock's fill (70% ideal / gap-honest / +$25 slip);
                       ≥1.5% collapses under slippage (2% → 33%). §179/§180.
             No ATR gate (removed 2026-09-27 — it is HARMFUL on the pass-window
             metric this strategy is selected on: RESULTS.md §§130/131/132).
FP rules   : Step1 +6% ($300) | Step2 +6% ($300) | static floor 6% ($4,700)
             Daily DD 3% of day-open balance | valid day = a trade opened AND
             closed, >= 2 per step | Day boundary: server date (UTC+3)
             Daily-DD lock: at −3% day P&L + 0.5% ($25) buffer, close ALL + stop

Backtest   : ★ FB Winner (§179/§180, 2026-10-08) — 1.0%/leg + 2/day cap + live
             guards ON. ~55–70% of independent non-overlapping 60-day FundingPips
             windows pass (OOS 60–80%); 70% under ideal, gap-honest AND +$25/event
             lock slippage alike. Dominant uncertainty is the daily-DD lock FILL
             (20–35 points). Margin guard fires 0× on OOS at these sizes.
             Superseded §146 "all slots + conc 3" @1.25%: 90% OOS ideal but
             63.6% → 27.3% under §132 honest-fill stress. RESULTS.md §§179/180.

Usage:
  python3 matchtrader_mask31_mt.py --test   # OFFLINE unit tests (NO broker/orders)
  python3 matchtrader_mask31_mt.py --stats  # Print current state
  python3 matchtrader_mask31_mt.py --reset  # Reset stored state
  python3 matchtrader_mask31_mt.py          # Live trading (Match-Trader)

Platform: Match-Trader (FundingPips) via mt_adapter.MTAdapter — the TradeLocker
client was swapped for the adapter; the bot body is byte-equivalent.
Credentials: baked mt_credentials.DEFAULTS (env MATCHTRADER_* still wins).
Env vars:
  DAY_SETUP_CAP     = 2 (FB Winner; 0 disables the setups/day cap)
  MAX_OPEN_TRADES   = 3 (0 disables the concurrent-open-position cap)
  ENABLE_XJN_BTCUSD = false to stand the §186 BTC slot down (default: on)
  MAX_COMMITTED_RISK_USD (unused by default; the setups/day cap governs)
  BOT_STATE_DIR     = state directory (Railway volume)
  BOT_MOOD          = 1 (Phase 1 eval — the MT default) / 2 / 3
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (optional; baked defaults exist)
"""

import os
import sys
import json
import logging
import logging.handlers
import math
import random
import tempfile
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone, date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import pytz


# ===========================================================================
# SECTION A: CREDENTIALS + CONFIG (env vars — never hardcode)
# ===========================================================================

# Credentials are supplied ONLY through Railway env vars — no secrets or
# default accounts are committed (per the build-a-new-bot checklist).
# §119 port: the TradeLocker credential block is REMOVED. The Match-Trader
# credentials arrive through mt_credentials.DEFAULTS (env still wins) and are
# consumed by mt_adapter.MTAdapter in XJNBot.__init__.
# §120 TACTICS MODE: baked credentials REMOVED. Env-only, fail-closed
# (MatchTraderClient raises before authenticating when a required value is
# missing) — the bot cannot trade until the deployment provides them.
from mt_credentials import DEFAULTS as _MT_DEFAULTS  # (idempotent import)
MT_ACCOUNT_ID = str(os.environ.get("MATCHTRADER_ACCOUNT_ID",
                                   _MT_DEFAULTS.get("account_id", ""))).strip()
if not MT_ACCOUNT_ID:
    # §120 TACTICS MODE: no baked account id. The state-file key needs a stable
    # tag even when unconfigured (offline tests, stateless tactics runs) — but a
    # LIVE start is still impossible: MTAdapter raises before authenticating.
    MT_ACCOUNT_ID = "UNCONFIGURED"

# ── Auth resilience (edge / WAF answers) ───────────────────────────────────
# The platform sits behind Cloudflare, and an HTML challenge / proxy page is an
# EDGE answer, NOT a credential problem. Retry the auth handshake with backoff
# and log the real HTTP answer, so one deploy log answers the question.
# §126: these knobs are wired into XJNBot._authenticate_with_backoff() — the
# STARTUP handshake used to be single-shot + `sys.exit(1)`, so one transient
# refusal made Railway restart the container about once a second.
AUTH_MAX_ATTEMPTS = int(os.environ.get("AUTH_MAX_ATTEMPTS", "5"))
AUTH_BASE_DELAY   = float(os.environ.get("AUTH_BASE_DELAY", "6"))
AUTH_MAX_DELAY    = float(os.environ.get("AUTH_MAX_DELAY", "60"))
AUTH_JITTER       = float(os.environ.get("AUTH_JITTER", "2"))

# §119 port: Telegram credentials come from the baked MT credential module
# (mt_credentials.DEFAULTS) or env — never hardcoded here.
from mt_credentials import DEFAULTS as _MT_DEFAULTS
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", _MT_DEFAULTS.get("telegram_bot_token", ""))
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID", _MT_DEFAULTS.get("telegram_chat_id", ""))


def _mt_credential_args() -> dict:
    """Credentials for MTAdapter: ENVIRONMENT FIRST, then baked defaults.

    §120 TACTICS MODE stripped every baked credential, but __init__ kept passing
    `_MT_DEFAULTS.get(...)` (always "" now) straight into MTAdapter. MTAdapter
    validates its ARGUMENTS — not the environment — so a fully configured Railway
    deployment still died at start-up with "MTAdapter: credentials missing
    (MATCHTRADER_EMAIL, ...)". The environment is resolved here instead; a value
    missing from BOTH layers resolves to "" and MTAdapter still raises, so the
    fail-closed guarantee (§120) is unchanged.
    """
    env = os.environ.get
    return {
        "user": env("MATCHTRADER_EMAIL") or _MT_DEFAULTS.get("email"),
        "password": env("MATCHTRADER_PASSWORD") or _MT_DEFAULTS.get("password"),
        "account_id": env("MATCHTRADER_ACCOUNT_ID") or _MT_DEFAULTS.get("account_id"),
        "broker_id": env("MATCHTRADER_BROKER_ID") or _MT_DEFAULTS.get("broker_id"),
    }

# ── Account profile + independently switchable strategy slots ──────────────
# One Railway deployment manages exactly one account. Clone the service for
# another account, then change only its environment configuration; never mix
# credentials, state, or daily-DD locks across accounts in one process.
try:
    ACCOUNT_SIZE = float(os.environ.get("ACCOUNT_SIZE", "5000"))
except ValueError as exc:
    raise ValueError("ACCOUNT_SIZE must be a positive USD amount") from exc
if not math.isfinite(ACCOUNT_SIZE) or ACCOUNT_SIZE <= 0:
    raise ValueError("ACCOUNT_SIZE must be a positive finite USD amount")


def _env_bool(name: str, default: bool = True) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    value = value.strip().casefold()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true/false (or 1/0), got {value!r}")


# Keep every supported pair in the management universe. A disabled slot blocks
# new entries only: any existing broker position/order remains reconciled and
# receives its normal stop/TP/EOD safety management.
# §186 (2026-10-11): BTCUSD added as the 4th X-J-N slot, AHEAD of the ORB
# slots in the admission order — the §185 result on the §179/§180 grid: added
# LAST, BTC is structurally inert under cap 2 (24 legs in 2 years, no window
# changes); placed ahead of ORB it displaces ORB legs and lifts TRAIN under the
# +$25-slip stress 27.3% -> 45.5% with OOS unchanged at 70% and no cell worse.
# Full leg size (1.0x, same as the other X-J-N legs). Live MT contract probed
# read-only 2026-10-11: multiplier 1, leverage 0.02 (1:2) => margin/lot =
# price/2 (~$41,520/lot at $83k), volumeMin/step 0.01. The 1:2 margin wall is
# REAL at this account size — the aggregate guard will refuse BTC legs whose
# sized volume does not fit the 75% budget; §185 modelled exactly this (44
# refusals) and the net window effect stayed positive. Disable the slot with
# ENABLE_XJN_BTCUSD=false.
COMBO_PAIRS = ["XAUUSD", "USDJPY", "NAS100", "BTCUSD"]
ORB_PAIRS = ["XAUUSD", "USDJPY"]
XJN_SLOT_ENABLED = {
    "XAUUSD": _env_bool("ENABLE_XJN_XAUUSD"),
    "USDJPY": _env_bool("ENABLE_XJN_USDJPY"),
    "NAS100": _env_bool("ENABLE_XJN_NAS100"),
    "BTCUSD": _env_bool("ENABLE_XJN_BTCUSD"),
}
ORB_SLOT_ENABLED = {
    "XAUUSD": _env_bool("ENABLE_ORB_XAUUSD"),
    "USDJPY": _env_bool("ENABLE_ORB_USDJPY"),
}


def slot_enabled(strategy: str, pair: str) -> bool:
    """Whether this deployment may create a new entry for a strategy slot."""
    if strategy == "xjn":
        return bool(XJN_SLOT_ENABLED.get(pair, False))
    if strategy == "orb":
        return bool(ORB_SLOT_ENABLED.get(pair, False))
    raise ValueError(f"Unknown strategy slot {strategy!r}")

# Pip size (price units per pip) — market convention
PIP_SIZE: Dict[str, float] = {
    "XAUUSD": 0.1,      # gold quoted to 0.01, pip = 0.1
    "USDJPY": 0.01,
    "NAS100": 1.0,      # point = pip for the index CFD
    "BTCUSD": 1.0,      # $1 price unit = 1 "pip" (multiplier 1 => $1/price-unit/lot)
}
# USD value of one pip per 1.0 lot — MEASURED from the live broker
# (pip_value = pip_size × lotSize; lotSize from GET /trade/instruments/{id}):
#   XAUUSD lot=100  → $10.00/pip/lot  (quote=USD, so already USD)
#   USDJPY lot=100000 → 1,000 JPY/pip/lot (quote=JPY — must divide by rate)
#   NAS100 lot=10   → $10.00/pip/lot  (quote=USD)
# ⚠️ BUG FIX (2026-08-19): the old table set USDJPY to $1,000 (JPY treated as
# USD), overstating USDJPY risk ~160×. The real value is ~$6.26/lot at 159.65.
PIP_VALUE_PER_LOT: Dict[str, float] = {
    "XAUUSD": 10.0,
    "USDJPY": 6.3,    # ~1000 JPY ÷ ~159 rate (overridden by get_instrument_spec)
    "NAS100": 10.0,
    "BTCUSD": 1.0,    # multiplier 1, quote USD ⇒ $1 per $1 move per lot
}
# Quote currency per symbol: JPY-quoted pairs need ÷ rate to convert to USD.
QUOTE_CCY: Dict[str, str] = {
    "XAUUSD": "USD",
    "USDJPY": "JPY",
    "NAS100": "USD",
    "BTCUSD": "USD",
}
# Lot/volume limits — from the broker's instrument spec (GET /trade/instruments)
LOT_SIZE: Dict[str, float] = {
    "XAUUSD": 100.0,
    "USDJPY": 100000.0,
    "NAS100": 10.0,
    "BTCUSD": 1.0,     # multiplier 1: 1.0 volume = 1 BTC notional
}
# Price decimals used when rounding SL/TP in order payloads
PRICE_DECIMALS: Dict[str, int] = {
    "XAUUSD": 2,
    "USDJPY": 3,
    "NAS100": 2,
    "BTCUSD": 2,
}
VOLUME_STEP: Dict[str, float] = {
    "XAUUSD": 0.01,
    "USDJPY": 0.01,
    "NAS100": 0.01,
    "BTCUSD": 0.01,    # MEASURED live 2026-10-11 (volumeStep 0.01)
}
MIN_VOLUME: Dict[str, float] = {
    "XAUUSD": 0.01,
    "USDJPY": 0.01,
    "NAS100": 0.01,
    "BTCUSD": 0.01,    # MEASURED live 2026-10-11 (volumeMin 0.01)
}
# MAX_VOLUME is a sanity cap only — the binding constraint for BTC is the
# aggregate margin guard: at 1:2 leverage (~$41.5k margin/lot at $83k) the
# $3,750 budget fits ≈0.09 lots, far below any cap here.
MAX_VOLUME: Dict[str, float] = {
    "XAUUSD": 50.0,
    "USDJPY": 50.0,
    "NAS100": 10.0,
    "BTCUSD": 1.0,
}
# Margin budget guard: never let open-position margin exceed this fraction of
# equity (measured: XAU/NAS run at 20:1 effective, USDJPY at 1,000:1 — the
# broker margin engine, not the spec's 50:1, decides). 0.75 leaves room for
# 3 concurrent positions + free margin.
MARGIN_BUDGET_FRAC = 0.75

# ── Strategy parameters (LOCKED from the backtest — see X-J-N.md) ─────────
CHALLENGE_INITIAL_BALANCE = ACCOUNT_SIZE
RISK_PCT            = 0.010            # ★ FB WINNER STRATEGY = 1.0% per leg (§179/§180,
                                       #   2026-10-08 train-selected). 1.0% keeps the worst day
                                       #   (2 legs x 1% = 2%) under FundingPips' 3% daily limit,
                                       #   and is the only size whose OOS pass rate is INSITIVE to
                                       #   the daily-DD lock's fill: 7P/0F/3T = 70% under ideal,
                                       #   gap-honest AND +$25/event slippage. At >=1.5% the same
                                       #   windows collapse under slippage (2% -> 33%).
                                       #   The paragraph BELOW is the pre-FB-Winner history and is
                                       #   SUPERSEDED (it describes the 1.25% era):
                                       # ── 2026-09-29 re-config (user, §152): risk back to
                                       # 1.25%/leg, all 5 slots eligible, §118 concurrent
                                       # cap restored at 3. §132: flat 1.25% is the
                                       # slippage-proof risk — 70.0% of OOS pass windows
                                       # held FLAT through $20/event of lock slippage while
                                       # 2.0% fell 90% -> 60%. §147.1: all-slots +
                                       # margin guard @1.25% = 90.0% OOS, worst TRAIN
                                       # stress floor (9.1%).
STOP_FRAC           = 0.15             # stop_dist = 0.15 × prior-day range (tight)
TP1_FRAC            = 1.0              # TP1 at +1R — close 25% here (bank 1R)
TP2_FRAC            = 3.0              # TP2 at +3R — close the remaining 75% runner
TP1_CLOSE_FRAC      = 0.25             # §78 winner: fraction closed at TP1 (25%)
                                         # runner keeps 75%; SL moves EXACTLY to TP1
MAX_TRADES_PER_DAY  = 1                # one fill per instrument per day
# ── Entry cutoff (backtest parity — RESULTS.md §60) ────────────────────
# The validated backtest only lets entry stops fill BEFORE 16:30 America/
# New_York within its 17:00-ET label day (= label start + 23h30m). Fills
# after that point are thin-session evening noise: measured −$58 across
# 627 OOS fills (zero EV), but each consumes the pair's ONE trade of the
# day (mx1), trips per-pair skip-2 and stirs the daily-DD lock → OOS pass
# collapses 71.5% → 30.0%. Enforced by XJNBot._enforce_entry_cutoff().
ENTRY_CUTOFF_LAG_MIN = 23 * 60 + 30    # unfilled entry stops die at this age
DAILY_CAP_DOLLARS   = 0.0              # DISABLED — the daily-DD lock handles daily protection

# ── Mask31 ORB supplement (validated: orb_ob24_sf1.0_single_r2.0_mx3, §67) ──
# The daily opening-range breakout (F1KC-BTC winner family) added on the two
# pairs where it is strong (XAU, USDJPY) as a SECOND slot per pair. NAS100 is
# deliberately excluded — §67/§69-70 showed the ORB has no edge on NAS and
# only adds fail tail. ORB legs are sized at ORB_RISK_MULT × the X-J-N risk.
ORB_RISK_MULT     = 0.25              # 0.25× of the FB Winner 1.0% X-J-N risk per ORB trade
ORB_BARS          = 24                # opening range = first 24 M5 bars of the UTC day (00:00→01:55)
ORB_START_MIN     = 0                 # range starts at 00:00 UTC
ORB_STOP_FRAC     = 1.0               # ORB stop = 1.0 × opening-range width (sf1.0)
ORB_TP_R          = 2.0               # single TP at +2.0R (single_r2.0)
ORB_MAX_TRADES    = 3                 # max ORB fills/day/pair (mx3)

# Dynamic-risk multiplier table (applied per trade, scaled to account size).
# It preserves the validated $5K cutoffs exactly: 4700/4850/5000/5100/5250.
def risk_multiplier(balance: float) -> float:
    """Mask31 Winner 2% (§120 RE-FIT + §131/§133): the de-risk half of the old
    table is kept (0.25/0.50/0.75 below the $5,000 base, so a drawdown trades
    smaller), the risk-on half is CAPPED at 1.0. There is NO 1.25x/1.5x band.
    The block that bounds a bad DAY is the daily-DD firewall (3% line + 0.5%
    lock buffer) — see §131.4: the strategy holds overlapping positions by
    design, so a leg-count cap is not the protection."""
    ratio = balance / ACCOUNT_SIZE
    if ratio < 0.94: return 0.25         # protect the 94% static floor
    if ratio < 0.97: return 0.50
    if ratio < 1.00: return 0.75
    return 1.00                          # capped: no 1.25x / 1.5x risk-on bands


# ── The setups-per-day cap (★ FB Winner: DAY_SETUP_CAP = 2 since 2026-10-08) ──
# The book admits at most DAY_SETUP_CAP SETUPS per day, in the funding
# engine's own admission order: X-J-N XAUUSD, X-J-N USDJPY, X-J-N NAS100,
# X-J-N BTCUSD (§186), then ORB XAUUSD, ORB USDJPY. A "setup" is one
# (pair, slot) bracket — whole setups are admitted or dropped. History: 2 of 5
# until 2026-09-29, 5 of 5 (§152) until 2026-10-08, and back to 2 for the
# ★ FB Winner port. Set DAY_SETUP_CAP=0 to disable.
# How many positions may be OPEN AT ONCE is bounded separately, by
# MAX_OPEN_TRADES below — the two knobs are deliberately independent.
# The admission order is the bot's own iteration order — COMBO_PAIRS
# (XAUUSD, USDJPY, NAS100, BTCUSD) at the X-J-N rollover, then ORB_PAIRS
# (XAUUSD, USDJPY) once the opening range locks.
# ⚠️ §186 (2026-10-11): BTCUSD was inserted AHEAD of the ORB slots, so the
# bot's order is now 6 keys and is NO LONGER byte-identical to
# `nyrange_fp.ORDER` (the 5-key §180 grid). That is the §185-tested shape:
# BTC appended LAST under cap 2 is structurally inert (24 legs in 2 years,
# zero window changes); BTC ahead of ORB displaces ORB and lifts TRAIN under
# +$25 slip 27.3% -> 45.5% with OOS unchanged at 70% and no cell worse
# (RESULTS.md §§185/186). The first four X-J-N keys still match the validated
# book's own prefix, so a day where an X-J-N setup fires is unchanged.
# ★ FB WINNER STRATEGY (§179/§180, 2026-10-08): the validated book admits at most
# 2 SETUPS per broker day in this admission order — `nyrange_fp.count_cap_filter(base, 2)`
# reproduces the backtest bit-for-bit, which is what the validated 70% OOS rests on.
# Default changed 5 -> 2 for the FB Winner port (override with DAY_SETUP_CAP).
DAY_SETUP_CAP = int(os.environ.get("DAY_SETUP_CAP", "4"))

# ── §118 concurrent-open-trade cap — RESTORED 2026-09-29 at 3 ───────────────
# §134 removed this in favour of the setups/day cap above. With all five slots
# now eligible it is the knob that bounds how many positions the book can carry
# AT ONCE: a new setup is not placed while MAX_OPEN_TRADES positions are
# already open on our symbols, across BOTH books (X-J-N + ORB).
# Counted from the BROKER's open positions — never from memory, so a restart or
# an adoption cannot hide a leg — and FAIL-CLOSED: an unreadable broker counts
# as "cap reached" (a false "full" skips an entry, which is safe; a false
# "empty" would double the book, which is not). MAX_OPEN_TRADES=0 disables it.
# It is evaluated when an entry is PLACED and the 21:00 rollover starts flat,
# so in practice it binds on the ORB setup (~02:00), on a restart's repair
# pass, and whenever the book is already carrying three legs.
MAX_OPEN_TRADES = int(os.environ.get("MAX_OPEN_TRADES", "4"))

# ── GOAT challenge rules ──────────────────────────────────────────────────
# §120 RE-FIT: FundingPips 2 Step Pro daily DD = 3% of the higher of the
# day's opening balance/equity (floating counts, resets 00:00 UTC+3).
GOAT_DAILY_DD_PCT    = 0.03
# 0.5% buffer = the harness's `lock_buffer` (Mask31 Winner 2%: 0.5% of the
# account = $25 on a $5,000 account). The daily-DD lock fires at day P&L <=
# -3%*day_open + buffer, i.e. -$125 — $25 of real headroom before the firm's
# -$150 (3%) line.
GOAT_DAILY_DD_BUFFER = CHALLENGE_INITIAL_BALANCE * 0.005
# Stop the evaluation with a small realised-P&L cushion rather than leaving a
# passed account exposed while a runner waits for its normal exit.
EVALUATION_EXIT_BUFFER = ACCOUNT_SIZE * 0.001  # 0.1% cushion ($5 on 5K)
BROKER_TZ = pytz.timezone("Etc/GMT-3") # same convention as the reference bot

# ── §123 ATR(10) volatility gate — REMOVED (Mask31 Winner 2%, 2026-09-27) ──
# The pct70 gate is GONE from this bot. §§130/131/132 measured it HARMFUL on the
# metric the strategy is selected on (pass windows): it converts PASS windows
# into TIMEOUTs by cutting 68-78% of the legs, taking Mask31 from 70.0% to 40.0%
# of OOS 60-day windows. Mask31 Winner 2% = the PLAIN winner-A book, NO gate.
# `atr_gate.py` and its tests were deleted with it.

LOOP_INTERVAL_SEC    = 3               # 3-s poll (tight daily-DD watch; user-set 2026-09-24).
                                       # Signals still act at M5 boundaries — the loop only
                                       # samples candle timestamps more often.
M5_CHECK_INTERVAL    = 300             # M5 bar cadence
ORDER_STAGGER_JITTER = (0.5, 2.0)
MAX_SPREAD_PIPS      = {               # kill a signal if spread is out of control
    "XAUUSD": 12.0,                    #   ≈ 1.2 gold dollars
    "USDJPY": 4.0,                     #   ≈ 0.04 yen
    # §119: on MT, NAS100 (NDX100) has multiplier 20 → $20/pip/lot vs TL's $10.
    # The cap is a FRACTION-OF-1R guard, so it halves to keep the same dollar
    # meaning (8.0 TL pips × $10 = $80 ≈ 4.0 MT pips × $20).
    "NAS100": 4.0,                     #   ≈ 8 index points at MT's $20/pip/lot
    # §186: BTC measured live spread 2.00 price units (2026-10-04/11 probes);
    # cap at 20x the median in PRICE units = $40 = 40 pips at pip 1.0 — the
    # SAME number as the mt_common.py copy (§182.4 flagged the copies
    # disagreeing on NAS100; do not repeat that on BTC).
    # NOTE (§182.4, still open): MAX_SPREAD_PIPS is not ENFORCED anywhere yet —
    # this entry keeps the table complete for when the guard is wired.
    "BTCUSD": 40.0,                    #   ≈ $40 (20x the measured 2.00 median)
}

BOT_NAME = "FB Winner Strategy"
# ★ STATE_TAG: the PERSISTED state file name is keyed off a STABLE tag, not the
# display name, so renaming the strategy to "FB Winner Strategy" can never orphan
# phase / valid-day / loss-streak / skip-2 state. A silent state loss would let a
# fresh boot re-enter a trade already taken (failure catalog #5).
STATE_TAG = "MASK31-ORB025-XJN25"
# Persisting state/logs to a Railway-mounted volume lets phase/valid-day state
# survive container restarts. Resolution order, so the documented "mount a
# volume at /data" deploy also works when BOT_STATE_DIR is forgotten — a lost
# state file re-entered a trade already taken on the TradeLocker Mask31, so the
# fallback is deliberately volume-aware (§125 / §126):
#   1. explicit BOT_STATE_DIR / BOT_LOG_DIR
#   2. a mounted /data volume -> /data/state, /data/logs
#   3. ./state, ./logs (local runs)
def _resolve_dir(env_key: str, volume_sub: str) -> Path:
    explicit = os.environ.get(env_key)
    if explicit:
        return Path(explicit)
    if Path("/data").is_dir():
        return Path("/data") / volume_sub
    return Path(f"./{volume_sub}")

STATE_DIR = _resolve_dir("BOT_STATE_DIR", "state"); STATE_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR   = _resolve_dir("BOT_LOG_DIR", "logs");    LOG_DIR.mkdir(parents=True, exist_ok=True)

ACCOUNT_BALANCE      = 0.0
GOAT_STEP1_TARGET    = 0.0
GOAT_STEP2_TARGET    = 0.0
GOAT_HARD_FLOOR      = 0.0

# §119 port deviation: the MT FundingPips account is an EVALUATION
# account (TL default 3 = TL funded stage — not applicable here).
BOT_MOOD = int(os.environ.get("BOT_MOOD", "1"))
_MOOD_LABEL = {1: "STEP 1 EVALUATION (+8%, then stop for new Step-2 credentials)",
               2: "STEP 2 EVALUATION (+6%, then stop for funded credentials)",
               3: "FUNDED (no evaluation target)"}
if BOT_MOOD not in (1, 2, 3):
    raise ValueError(f"BOT_MOOD must be 1 (Step 1), 2 (Step 2), or 3 (Funded), got {BOT_MOOD}")

# ── Minimum valid trading days (official GOAT rule, verified 2026-09-13) ───
# Evaluation stages need 3 valid days. Funded payout cycles need 3 days, or 4
# days for accounts purchased from 2026-07-25 onward (the current cohort), so
# the funded stage defaults to 4. Override with the MIN_VALID_DAYS env var.
def _min_valid_days_for_mood(mood: int) -> int:
    """§120 RE-FIT: FP 2 Step Pro needs MINIMUM 2 valid trading days per phase
    (a day counts when a trade is opened AND fully closed — not a profit
    rule). Funded payout cycles remain env-tunable (default 4)."""
    return int(os.environ.get("MIN_VALID_DAYS", "4" if mood == 3 else "2"))


MIN_VALID_DAYS = _min_valid_days_for_mood(BOT_MOOD)
if not 1 <= MIN_VALID_DAYS <= 30:
    raise ValueError(f"MIN_VALID_DAYS must be 1..30, got {MIN_VALID_DAYS}")

# ── Funded stage (BOT_MOOD=3): Goat Guard + payout rules ──────────────────
# Goat Guard (GOAT FAQ 10742107) applies to funded accounts ONLY and triggers
# when the COMBINED FLOATING LOSS of all open positions reaches a fixed 2% of
# the INITIAL account size ($100 on a 5K account). The first trigger only cuts
# the profit split to 50% (no breach); a SECOND trigger breaches the account
# permanently. The bot cannot observe GOAT's internal position snapshots, so
# instead of counting triggers it stays clear of the threshold: warn once at
# WARN_FRAC, refuse NEW entries at BLOCK_FRAC. Not active in evaluations.
GOAT_GUARD_PCT        = 0.02
GOAT_GUARD_THRESHOLD  = ACCOUNT_SIZE * GOAT_GUARD_PCT
GOAT_GUARD_WARN_FRAC  = 0.75
GOAT_GUARD_BLOCK_FRAC = 0.85

# Funded daily profit cap. GOAT deducts funded profit above $3,000 per trading
# day (no breach, the excess is simply removed), so there is nothing to gain by
# trading past the cap. The bot stops adding at FUNDED_DAILY_PROFIT_CAP —
# default $2,800, leaving headroom under the firm's $3,000. Withdrawal amounts
# and timing stay the user's decision; the bot never caps or stops for payouts.
FUNDED_DAILY_PROFIT_CAP = float(os.environ.get("FUNDED_DAILY_PROFIT_CAP", "2800"))
if FUNDED_DAILY_PROFIT_CAP <= 0:
    raise ValueError("FUNDED_DAILY_PROFIT_CAP must be > 0")
MIN_WITHDRAWAL = 100.0   # firm's minimum payout request (informational only)

# ── "Secure the pass" (evaluation stages) ────────────────────────────────
# Once the active evaluation target is ALREADY reached but the required valid
# days are still missing, there is nothing left to earn and a full TP2/EOD
# cycle can hand the target back. In that window the bot banks one valid day at
# a time: as soon as the day's total P&L reaches SECURE_DAY_PROFIT (0.5% + a
# 0.1% spread/slippage cushion = $30 on a 5K account) it cancels entries,
# flattens, and rests until the next broker day. Before the target is reached
# the bot trades the locked strategy untouched. Set ENABLE_SECURE_DAYS=false to
# disable the mode entirely.
ENABLE_SECURE_DAYS = _env_bool("ENABLE_SECURE_DAYS")
SECURE_DAY_PROFIT  = CHALLENGE_INITIAL_BALANCE * 0.005 + ACCOUNT_SIZE * 0.001  # $30 on 5K


def _account_id_matches(value: Any, requested: str) -> bool:
    """Match the broker's numeric ID with either ``2474141`` or ``D#2474141``.

    ``accNum`` is intentionally excluded: it is commonly ``1`` on several
    accounts and must never select an account by accident.
    """
    def aliases(item: Any) -> set[str]:
        item = str(item or "").strip().casefold()
        plain = item.replace("d#", "", 1) if item.startswith("d#") else item
        return {item, plain}
    return bool(aliases(value) & aliases(requested))


def _state_account_key() -> str:
    """Safe filename component; keeps state from separate broker accounts apart."""
    return "".join(ch if ch.isalnum() else "_" for ch in MT_ACCOUNT_ID)


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def broker_day_start_utc(now: Optional[datetime] = None) -> datetime:
    """Most recent 21:00 UTC (naive) = broker-day start (server tz Etc/GMT-3)."""
    now = now or utc_now()
    c = now.replace(hour=21, minute=0, second=0, microsecond=0)
    if c > now:
        c -= timedelta(days=1)
    return c


def entry_cutoff_deadline(now: Optional[datetime] = None) -> datetime:
    """The moment UNFILLED entry stops must be removed (RESULTS.md §60):
    broker-day start + 23h30m ≈ 16:30 America/New_York next day. Derived
    from the broker-day grid so it survives restarts/reconciliation without
    extra state (same answer as anchoring to actual setup time ± minutes)."""
    return broker_day_start_utc(now) + timedelta(minutes=ENTRY_CUTOFF_LAG_MIN)


def _observed_fixed_holiday(year: int, month: int, day: int) -> date:
    """US market observation rule for a fixed-date holiday."""
    d = date(year, month, day)
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    return d + timedelta(days=(weekday - d.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _easter_sunday(year: int) -> date:
    """Gregorian computus; used only to identify Good Friday."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    return date(year, (h + l - 7 * m + 114) // 31, (h + l - 7 * m + 114) % 31 + 1)


def is_us_market_holiday(now: Optional[datetime] = None) -> bool:
    """Full US market holidays relevant to NAS100/XAUUSD/FX liquidity.

    This intentionally excludes early-close days: those markets remain open,
    and the bot's normal cutoff/EOD controls continue to protect any trade.
    """
    now = now or utc_now()
    utc_time = pytz.utc.localize(now) if now.tzinfo is None else now.astimezone(pytz.utc)
    ny_day = utc_time.astimezone(pytz.timezone("America/New_York")).date()
    y = ny_day.year
    holidays = {
        _observed_fixed_holiday(y, 1, 1),
        _nth_weekday(y, 1, 0, 3),       # MLK Day
        _nth_weekday(y, 2, 0, 3),       # Presidents Day
        _easter_sunday(y) - timedelta(days=2),
        _last_weekday(y, 5, 0),         # Memorial Day
        _observed_fixed_holiday(y, 6, 19),
        _observed_fixed_holiday(y, 7, 4),
        _nth_weekday(y, 9, 0, 1),       # Labor Day
        _nth_weekday(y, 11, 3, 4),      # Thanksgiving
        _observed_fixed_holiday(y, 12, 25),
    }
    return ny_day in holidays


def is_market_session_open(now: Optional[datetime] = None) -> bool:
    """Whether the weekly FX/metals/index session is open.

    The broker grid is a fixed UTC+3 (Etc/GMT-3), so its day boundary is 21:00
    UTC: the trading week closes Friday 21:00 UTC and reopens Sunday 21:00 UTC.
    Only the weekly close is modelled here; daily maintenance breaks and
    early-close sessions keep the normal cutoff/EOD controls.
    """
    now = now or utc_now()
    weekday = now.weekday()                    # Mon=0 .. Sun=6
    if weekday == 5:                           # Saturday: fully closed
        return False
    if weekday == 6 and now.hour < 21:         # Sunday before the weekly reopen
        return False
    if weekday == 4 and now.hour >= 21:        # Friday after the weekly close
        return False
    return True


def seconds_until_session_open(now: Optional[datetime] = None) -> float:
    """Seconds until the next weekly reopen (0.0 when the session is open).

    The only weekly closure is Friday 21:00 UTC -> Sunday 21:00 UTC, so a
    closed session always reopens on the next Sunday 21:00 UTC. Used to wake
    the stand-down exactly at the reopen instead of up to a full heartbeat
    interval late, so the new broker day's setup is not delayed.
    """
    now = now or utc_now()
    if is_market_session_open(now):
        return 0.0
    days_ahead = (6 - now.weekday()) % 7          # closed window reopens Sunday
    reopen = (now + timedelta(days=days_ahead)).replace(
        hour=21, minute=0, second=0, microsecond=0)
    return max(0.0, (reopen - now).total_seconds())


# ===========================================================================
# SECTION B: LOGGING + TELEGRAM (identical to the reference bot)
# ===========================================================================

def setup_logging(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.handlers = []
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s")
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    logger.addHandler(ch)
    fh = logging.handlers.RotatingFileHandler(
        LOG_DIR / f"{name}.log", maxBytes=10 * 1024 * 1024, backupCount=5)
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    return logger


class TelegramNotifier:
    def __init__(self, token, chat_id, bot_name, logger):
        self.token, self.chat_id, self.bot_name, self.logger = token, chat_id, bot_name, logger
        self._url = f"https://api.telegram.org/bot{token}/sendMessage"
        self._queue: deque = deque(maxlen=200)
        self._lock = threading.Lock()
        self._min_cnt: Dict[str, int] = {}
        self._running = bool(token and chat_id)
        if self._running:
            threading.Thread(target=self._loop, daemon=True).start()
        else:
            logger.warning("Telegram not configured — notifications disabled")

    def send(self, text, silent=False):
        if self._running:
            self._queue.append((text, silent))

    def _rate_ok(self):
        minute = utc_now().strftime("%Y%m%d%H%M")
        with self._lock:
            if minute not in self._min_cnt:
                self._min_cnt = {minute: 0}
            if self._min_cnt[minute] >= 20:
                return False
            self._min_cnt[minute] += 1
            return True

    def _loop(self):
        while self._running:
            try:
                if not self._queue:
                    time.sleep(0.5)
                    continue
                if not self._rate_ok():
                    time.sleep(2)
                    continue
                text, silent = self._queue.popleft()
                requests.post(self._url,
                              json={"chat_id": self.chat_id,
                                    "text": f"[{self.bot_name}]\n{text}",
                                    "parse_mode": "HTML",
                                    "disable_notification": silent},
                              timeout=10)
                time.sleep(0.1)
            except Exception as e:
                self.logger.warning(f"Telegram send error: {e}")
                time.sleep(1)


# ===========================================================================
# SECTION C: TRADE LOCKER CLIENT (reference bot + stop order / modify /
#            partial-close extensions)
# ===========================================================================

# ===========================================================================
# SECTION C: BROKER CLIENT
# ===========================================================================
# The TradeLockerClient class is REPLACED by mt_adapter.MTAdapter (§119 port):
# the adapter exposes the exact same surface (authenticate, ensure_connected,
# get_account_state, get_candles_ml, get_instrument_spec, get_quote,
# get_open_positions, get_open_orders, get_orders_history, _row_matches_symbol,
# find_position, has_open_position, place_stop_order, cancel_order,
# cancel_entry_orders, cancel_all_orders, close_position, modify_position,
# measure_margin_per_lot) over the Match-Trader API. See mt_adapter.py.


class GoatRiskGuard:
    # §120 RE-FIT: FP counts a day valid when a trade is OPENED and FULLY
    # CLOSED — no profit threshold. The sentinel 0.0 makes the guard count
    # any day with at least one closed trade; VALID_DAY_MIN stays as the
    # legacy profit threshold for the recovery path (harmless at 0.5%).
    VALID_DAY_RULE = "trade"   # "trade" = FP (opened+closed), "profit" = GOAT
    VALID_DAY_MIN = CHALLENGE_INITIAL_BALANCE * 0.005  # legacy GOAT threshold
    MIN_VALID_DAYS = MIN_VALID_DAYS   # env-configurable: 3 eval / 4 funded payout
    HISTORY_LOOKBACK_DAYS = 120

    def __init__(self, logger, tg):
        self.logger, self.tg = logger, tg
        self.day_open_balance: float = CHALLENGE_INITIAL_BALANCE
        self.current_server_date: Optional[date] = None
        # GOAT issues fresh credentials/accounts at each handoff.  A bot run
        # therefore models exactly the stage selected in BOT_MOOD; it never
        # rolls a passed account forward into a later stage.
        self.phase: int = BOT_MOOD
        self.phase1_start_balance: float = CHALLENGE_INITIAL_BALANCE
        self.phase2_start_balance: Optional[float] = CHALLENGE_INITIAL_BALANCE if BOT_MOOD == 2 else None
        self.funded_start_balance: Optional[float] = CHALLENGE_INITIAL_BALANCE if BOT_MOOD == 3 else None
        self.phase_complete: bool = False
        self.daily_locked: bool = False
        self.lock_reason:  Optional[str] = None
        self.failed:       bool = False
        self.valid_days:   int = 0
        # Funded-stage payout cycle + Goat Guard alert latch.
        self.payouts_completed:     int  = 0
        self.payout_ready_notified: bool = False
        self.goat_guard_warned:     bool = False
        # Funded daily profit cap latch (reset at each broker-day rollover).
        self.daily_profit_capped:   bool = False
        # Pass-secure latch: set once the day's valid-day profit is banked.
        self.secure_engaged:        bool = False
        # §120: closed-trade counter for the FP "opened AND closed" valid-day rule.
        self.day_closed_trades:     int = 0

    def get_server_date(self) -> date:
        return datetime.now(BROKER_TZ).date()

    def reset_day_if_needed(self, balance) -> bool:
        today = self.get_server_date()
        if self.current_server_date == today:
            return False
        if self.current_server_date is not None:
            prev_day_pnl = balance - self.day_open_balance
            self.logger.info(
                f"New server day: {today} | prev day P&L ${prev_day_pnl:+.2f} | "
                f"Phase {self.phase} | balance ${balance:.2f}")
            self.tg.send(
                f"📅 New trading day: {today}\n"
                f"Prev day P&L: ${prev_day_pnl:+.2f}\n"
                f"Balance: ${balance:.2f} | Phase {self.phase}", silent=True)
        else:
            prev_day_pnl = None
        self.day_open_balance    = balance
        self.current_server_date = today
        self.daily_locked        = False
        self.lock_reason         = None
        self.daily_profit_capped = False
        self.secure_engaged      = False
        closed_yesterday = getattr(self, "day_closed_trades", 0)
        if getattr(self, "VALID_DAY_RULE", "profit") == "trade":
            if closed_yesterday > 0:
                self.valid_days += 1
                self.logger.info(f"Valid trading day counted ({self.valid_days}/{GoatRiskGuard.MIN_VALID_DAYS}) — "
                                 f"{closed_yesterday} trade(s) opened and closed (FP rule)")
        elif prev_day_pnl and float(prev_day_pnl) >= GoatRiskGuard.VALID_DAY_MIN:
            self.valid_days += 1
            self.logger.info(f"Valid trading day counted ({self.valid_days}/{GoatRiskGuard.MIN_VALID_DAYS}) — day P&L ${prev_day_pnl:+.2f}")
        self.day_closed_trades = 0
        return True

    def daily_pnl(self, equity):
        return equity - self.day_open_balance

    def _reset_valid_days(self):
        self.valid_days = 0

    @staticmethod
    def _history_value(row: Dict, *keys):
        lowered = {str(k).lower(): v for k, v in row.items()}
        for key in keys:
            value = lowered.get(key.lower())
            if value not in (None, ""):
                return value
        return None

    @staticmethod
    def _history_day(value) -> Optional[date]:
        """Convert a TradeLocker final-order timestamp to the UTC+3 day."""
        try:
            stamp = float(value)
            if stamp > 10_000_000_000:  # milliseconds
                stamp /= 1000.0
            return datetime.fromtimestamp(stamp, tz=timezone.utc).astimezone(BROKER_TZ).date()
        except (TypeError, ValueError, OSError, OverflowError):
            return None

    def recover_from_realized_history(self, rows: List[Dict], balance: float) -> bool:
        """Recover phase and valid days only from explicit realised-P&L rows.

        TradeLocker may expose different order-history columns by broker.  The
        method refuses to guess from fills, prices, or floating P&L: it acts
        only when explicit realised P&L and final-order timestamps reconcile to
        the current balance.  That makes a missing/partial history fail-safe
        rather than falsely declaring an evaluation phase complete.
        """
        by_day: Dict[date, float] = {}
        seen_pnl = False
        for row in rows or []:
            status = str(self._history_value(row, "status") or "").lower()
            if status and status not in {"filled", "closed", "executed"}:
                continue
            raw_pnl = self._history_value(row, "realizedPnl", "realisedPnl",
                                          "realizedPL", "realisedPL", "netProfit")
            if raw_pnl is None:
                continue
            try:
                pnl = float(raw_pnl)
            except (TypeError, ValueError):
                continue
            day = self._history_day(self._history_value(
                row, "closeDate", "closedDate", "filledDate", "filledTime", "createdDate"))
            if day is None:
                continue
            seen_pnl = True
            by_day[day] = by_day.get(day, 0.0) + pnl
        if not seen_pnl:
            self.logger.warning("Valid-day history recovery unavailable: broker returned no explicit realised-P&L fields")
            return False

        ordered = sorted(by_day.items())
        total = sum(pnl for _, pnl in ordered)
        expected = balance - self.phase1_start_balance
        # Reconciliation protects against a response truncated by the broker,
        # manual transfers, commissions omitted from the P&L field, or a wrong
        # account. One valid-day threshold is deliberately generous for cents.
        if abs(total - expected) > GoatRiskGuard.VALID_DAY_MIN:
            self.logger.warning(
                f"Valid-day history recovery rejected: history ${total:+.2f} "
                f"does not reconcile to balance ${expected:+.2f}")
            return False

        # History recovery can only reconstruct a Step-1 account.  Later
        # stages have fresh account IDs and their history starts anew.
        if BOT_MOOD != 1:
            self.logger.info("Valid-day history recovery skipped outside Step 1")
            return False
        phase, valid_days, cumulative = 1, 0, 0.0
        phase2_start = self.phase1_start_balance + GOAT_STEP1_TARGET
        for day, pnl in ordered:
            if phase == 1:
                if pnl >= GoatRiskGuard.VALID_DAY_MIN:
                    valid_days += 1
                cumulative += pnl
                if cumulative >= GOAT_STEP1_TARGET and valid_days >= GoatRiskGuard.MIN_VALID_DAYS:
                    phase, valid_days = 2, 0
                    self.phase2_start_balance = phase2_start
            elif pnl >= GoatRiskGuard.VALID_DAY_MIN:
                valid_days += 1

        # Never overwrite a more advanced persisted state with a history
        # response that is merely incomplete. Equal phase may restore/increase
        # its count after an ephemeral-container restart.
        if phase < self.phase or (phase == self.phase and valid_days < self.valid_days):
            return False
        self.phase = phase
        self.valid_days = valid_days
        self.logger.info(f"Valid days recovered from realised broker history: Phase {phase}, {valid_days}/{GoatRiskGuard.MIN_VALID_DAYS}")
        return True

    def get_phase_pnl(self, balance):
        if self.phase == 1:
            return balance - self.phase1_start_balance, GOAT_STEP1_TARGET
        if self.phase == 2:
            # Step 2 is a fresh account.  Its 6% target is measured from its
            # own initial balance ($5,000 → $5,300), never from the Step-1
            # milestone on the closed predecessor account.
            start = self.phase2_start_balance or CHALLENGE_INITIAL_BALANCE
            return balance - start, GOAT_STEP2_TARGET + EVALUATION_EXIT_BUFFER
        start = self.funded_start_balance or CHALLENGE_INITIAL_BALANCE
        return balance - start, None

    # ── Verified account flatten ──────────────────────────────────────────
    # A lock/breach/exit path must NEVER trust a single best-effort flatten:
    # the Match-Trader adapter closes positions ONE BY ONE (MT has no
    # account-wide flatten endpoint), so a partial failure leaves a live leg
    # running while the bot stands down for the day. Every flatten is therefore
    # CLOSE -> RE-QUERY -> retry until the broker reports no open positions
    # (bounded), and a final failure is escalated loudly for a manual close.
    MAX_FLATTEN_ATTEMPTS = 4
    FLATTEN_RETRY_SEC    = 1.0

    def open_position_count(self, client) -> Optional[int]:
        """Broker-reported open-position count, or None when it could not be
        read. Fail-UNKNOWN: callers must NOT treat a failed query as 'flat'."""
        try:
            rows = client.get_open_positions()
        except Exception:
            return None
        if rows is None:
            return None
        try:
            return len(rows)
        except TypeError:
            return None

    def flatten_all(self, client) -> bool:
        """Close EVERY open position and VERIFY it, retrying until the broker
        reports none. Returns True only when the account is CONFIRMED flat;
        otherwise logs CRITICAL + Telegram so it can be closed by hand."""
        remaining: Optional[int] = None
        for attempt in range(1, self.MAX_FLATTEN_ATTEMPTS + 1):
            client.close_all_positions()
            remaining = self.open_position_count(client)
            if remaining == 0:
                if attempt > 1:
                    self.logger.warning(
                        f"Flatten verified flat after {attempt} attempt(s)")
                return True
            shown = "unreadable" if remaining is None else f"{remaining} position(s)"
            self.logger.warning(
                f"Flatten attempt {attempt}/{self.MAX_FLATTEN_ATTEMPTS}: "
                f"{shown} still open — retrying")
            if attempt < self.MAX_FLATTEN_ATTEMPTS:
                time.sleep(self.FLATTEN_RETRY_SEC)
        self.logger.critical(
            f"🚨 FLATTEN NOT VERIFIED after {self.MAX_FLATTEN_ATTEMPTS} attempts "
            f"({remaining} position(s) still open) — CLOSE MANUALLY NOW")
        self.tg.send(
            f"🚨 FLATTEN FAILED — {remaining if remaining is not None else 'some'} "
            f"position(s) still open after {self.MAX_FLATTEN_ATTEMPTS} attempts.\n"
            f"CLOSE THEM MANUALLY NOW.")
        return False

    def check_breach(self, balance, equity, client) -> Optional[str]:
        if equity <= GOAT_HARD_FLOOR:
            self.failed = True
            self.flatten_all(client)
            self.tg.send(
                f"❌ FAIL | Hard floor breach!\n"
                f"Equity ${equity:.2f} ≤ floor ${GOAT_HARD_FLOOR:.2f}\n"
                f"Bot STOPPED — challenge failed.")
            return "hard-floor-breach"
        dpnl = self.daily_pnl(equity)
        dd_trigger = self.day_open_balance * GOAT_DAILY_DD_PCT - GOAT_DAILY_DD_BUFFER
        if dpnl <= -dd_trigger and not self.daily_locked:
            self.daily_locked = True
            self.lock_reason  = "daily-loss"
            flat = self.flatten_all(client)
            self.tg.send(
                f"⚠️ Daily DD buffer hit — closing all & locking!\n"
                f"Day P&L ${dpnl:.2f} | Limit ${self.day_open_balance * GOAT_DAILY_DD_PCT:.0f} | Buffer ${GOAT_DAILY_DD_BUFFER:.0f}\n"
                f"{'✅ All positions verified closed.' if flat else '🚨 NOT verified flat — see the CRITICAL log!'}\n"
                f"Locked until next server day.")
            return "daily-loss-locked"
        if (self.daily_locked and self.lock_reason == "daily-loss"
                and self.open_position_count(client) not in (0, None)):
            # The lock already fired but a leg survived (a partial flatten, or a
            # fill that raced the close). Keep verifying/retrying every loop
            # until the broker confirms flat.
            self.logger.warning("Daily lock still holds open position(s) — re-flattening")
            self.flatten_all(client)
            return "daily-loss-locked"
        return None

    def check_phase_transition(self, balance):
        """Kept for call-site compatibility; GOAT phases are separate accounts.

        Completion is handled by ``check_evaluation_exit``.  It flattens and
        stops instead of mutating Step 1 into Step 2 on the same credentials.
        """
        return False

    def evaluation_exit_equity(self) -> float:
        """Current-stage target plus the conservative $5 exit cushion."""
        if self.phase == 1:
            return self.phase1_start_balance + GOAT_STEP1_TARGET + EVALUATION_EXIT_BUFFER
        if self.phase == 2:
            return (self.phase2_start_balance or CHALLENGE_INITIAL_BALANCE) + GOAT_STEP2_TARGET + EVALUATION_EXIT_BUFFER
        return float("inf")

    def check_evaluation_exit(self, equity, client) -> bool:
        """Close every bot position and stop once the active evaluation stage has its $5 cushion.

        Equity is deliberate: it captures an in-flight runner before a quote
        reversal can give back the passed-evaluation cushion.  The per-phase
        valid-day rule remains mandatory.
        """
        target = self.evaluation_exit_equity()
        if self.phase in (1, 2) and self.valid_days >= GoatRiskGuard.MIN_VALID_DAYS and equity >= target:
            completed_stage = self.phase
            self.phase_complete = True
            # Cancel resting entries first, then flatten every bot position.
            # At a completed evaluation there must be no orphan stop left live.
            client.cancel_all_orders(symbols=COMBO_PAIRS)
            self.flatten_all(client)
            self.tg.send(
                f"🎉 EVALUATION TARGET LOCKED! Equity ${equity:.2f} ≥ ${target:.2f}\n"
                f"Step {completed_stage} valid days: {self.valid_days}/{GoatRiskGuard.MIN_VALID_DAYS}. "
                f"All positions and entries closed; bot STOPPED. Complete KYC and use the NEW credentials with "
                f"BOT_MOOD={completed_stage + 1}.")
            return True
        return False

    # ── Funded stage (BOT_MOOD=3): payout cycle + Goat Guard ──────────────
    def is_funded(self) -> bool:
        return BOT_MOOD == 3

    def payout_status(self, balance) -> Dict:
        """Funded payout-cycle status: valid days and profit."""
        start = self.funded_start_balance or CHALLENGE_INITIAL_BALANCE
        return {
            "valid_days":        self.valid_days,
            "days_needed":       GoatRiskGuard.MIN_VALID_DAYS,
            "profit":            balance - start,
            "payouts_completed": self.payouts_completed,
        }

    def check_payout_eligibility(self, balance) -> bool:
        """Notify once when the funded payout cycle's valid days are complete."""
        if not self.is_funded() or self.payout_ready_notified:
            return False
        if self.valid_days < GoatRiskGuard.MIN_VALID_DAYS:
            return False
        st = self.payout_status(balance)
        if st["profit"] < MIN_WITHDRAWAL:
            return False
        self.payout_ready_notified = True
        self.logger.info(
            f"Payout eligible: {self.valid_days}/{GoatRiskGuard.MIN_VALID_DAYS} valid "
            f"days, profit ${st['profit']:.2f}")
        self.tg.send(
            f"🏆 Payout eligible — {self.valid_days}/{GoatRiskGuard.MIN_VALID_DAYS} "
            f"valid days, profit ${st['profit']:.2f}\n"
            f"Request it from the GOAT dashboard whenever you want, then run "
            f"--payout to reset the cycle. The bot keeps trading.")
        return True

    def record_payout(self):
        """Reset the funded payout cycle after a payout is received."""
        self.payouts_completed += 1
        self.valid_days = 0
        self.payout_ready_notified = False

    def check_daily_profit_cap(self, equity, client) -> bool:
        """Funded-only: lock in and stand down once the daily profit cap is hit.

        GOAT deducts funded profit above $3,000 per trading day, so there is
        nothing to gain past the configured cap (default $2,800). Once the day's
        profit reaches it, the bot cancels entries, flattens and rests until the
        next broker day. Below the cap it trades with no artificial limits.

        No-op (and no broker call) outside the funded stage or after it fires.
        """
        if not self.is_funded() or self.daily_profit_capped:
            return False
        day_pnl = self.daily_pnl(equity)
        if day_pnl < FUNDED_DAILY_PROFIT_CAP:
            return False
        self.daily_profit_capped = True
        client.cancel_all_orders(symbols=COMBO_PAIRS)
        self.flatten_all(client)
        self.logger.info(
            f"Daily profit cap reached: day P&L ${day_pnl:.2f} ≥ "
            f"${FUNDED_DAILY_PROFIT_CAP:.2f} — flattened, standing down for today")
        self.tg.send(
            f"🎯 Daily profit cap hit — day P&L ${day_pnl:.2f} "
            f"(cap ${FUNDED_DAILY_PROFIT_CAP:.2f})\n"
            f"Entries cancelled and positions closed. Resuming next trading day.")
        return True

    def check_secure_day(self, equity, client) -> bool:
        """Bank one valid day at a time once the evaluation target is reached.

        Active only while the active stage's target is already met (equity ≥
        target + cushion) but the required valid days are still missing — i.e.
        there is nothing left to earn and only days to collect. As soon as the
        day's total P&L reaches SECURE_DAY_PROFIT it cancels entries, flattens
        (account-wide, like the other terminal/lock actions) and rests until the
        next broker day. Before the target is reached this is a no-op and the
        locked strategy runs untouched.

        Returns True when the day has just been secured.
        """
        if not ENABLE_SECURE_DAYS:
            return False
        if self.phase not in (1, 2) or self.phase_complete:
            return False
        if self.secure_engaged or self.valid_days >= GoatRiskGuard.MIN_VALID_DAYS:
            return False
        if equity < self.evaluation_exit_equity():
            return False                      # target not reached yet
        day_pnl = self.daily_pnl(equity)
        if day_pnl < SECURE_DAY_PROFIT:
            return False
        self.secure_engaged = True
        client.cancel_all_orders(symbols=COMBO_PAIRS)
        self.flatten_all(client)
        self.logger.info(
            f"Pass-secure: day P&L ${day_pnl:.2f} ≥ ${SECURE_DAY_PROFIT:.2f} with "
            f"{self.valid_days}/{GoatRiskGuard.MIN_VALID_DAYS} valid days — locked "
            f"in, no new trades until the next broker day")
        self.tg.send(
            f"🛡️ Valid day secured — day P&L ${day_pnl:.2f} "
            f"(target already reached, {self.valid_days}/{GoatRiskGuard.MIN_VALID_DAYS} days)\n"
            f"Entries cancelled and positions closed. No new trades until tomorrow.")
        return True

    def to_dict(self):
        return {
            "day_open_balance":     self.day_open_balance,
            "current_server_date":  self.current_server_date.isoformat() if self.current_server_date else None,
            "phase":                self.phase,
            "phase1_start_balance": self.phase1_start_balance,
            "phase2_start_balance": self.phase2_start_balance,
            "funded_start_balance": self.funded_start_balance,
            "phase_complete":       self.phase_complete,
            "daily_locked":         self.daily_locked,
            "lock_reason":          self.lock_reason,
            "failed":               self.failed,
            "valid_days":           self.valid_days,
            "payouts_completed":     self.payouts_completed,
            "payout_ready_notified": self.payout_ready_notified,
            "goat_guard_warned":     self.goat_guard_warned,
            "daily_profit_capped":   self.daily_profit_capped,
            "secure_engaged":        self.secure_engaged,
        }

    def load_dict(self, d):
        self.day_open_balance      = float(d.get("day_open_balance") or CHALLENGE_INITIAL_BALANCE)
        self.phase                 = int(d.get("phase", 1))
        self.phase1_start_balance  = float(d.get("phase1_start_balance") or CHALLENGE_INITIAL_BALANCE)
        self.phase2_start_balance  = float(d["phase2_start_balance"]) if d.get("phase2_start_balance") is not None else None
        self.funded_start_balance  = float(d["funded_start_balance"]) if d.get("funded_start_balance") is not None else None
        self.phase_complete        = bool(d.get("phase_complete", False))
        self.daily_locked          = bool(d.get("daily_locked", False))
        self.lock_reason           = d.get("lock_reason")
        self.failed                = bool(d.get("failed", False))
        self.valid_days            = int(d.get("valid_days", 0))
        self.payouts_completed     = int(d.get("payouts_completed", 0))
        self.payout_ready_notified = bool(d.get("payout_ready_notified", False))
        self.goat_guard_warned     = bool(d.get("goat_guard_warned", False))
        self.daily_profit_capped   = bool(d.get("daily_profit_capped", False))
        self.secure_engaged        = bool(d.get("secure_engaged", False))
        if self.phase != BOT_MOOD:
            self.logger.warning("Saved stage differs from configured BOT_MOOD; using configured fresh-account stage")
            self.phase = BOT_MOOD
            self.phase_complete = False
            self.valid_days = 0
        if BOT_MOOD == 3:
            if self.funded_start_balance is None:
                self.funded_start_balance = self.day_open_balance
        if d.get("current_server_date"):
            try:
                self.current_server_date = date.fromisoformat(d["current_server_date"])
            except Exception:
                pass


def _sync_balance_from_broker(client, log, guard):
    global ACCOUNT_BALANCE, GOAT_STEP1_TARGET, GOAT_STEP2_TARGET, GOAT_HARD_FLOOR
    st = client.get_account_state()
    live = st["balance"]
    if live <= 0:
        log.warning("Broker returned balance ≤ 0 — thresholds not updated")
        return
    ACCOUNT_BALANCE = live
    ref = CHALLENGE_INITIAL_BALANCE if CHALLENGE_INITIAL_BALANCE > 0 else live
    # §120 RE-FIT: FP 2 Step Pro = 6% / 6% (a NEW account is issued after
    # Phase 1, so each phase anchors to its own account size — 6% of ref
    # for both). Static max loss = 6% of the STARTING size (was 10%).
    GOAT_STEP1_TARGET = ref * 0.06
    GOAT_STEP2_TARGET = ref * 0.06
    GOAT_HARD_FLOOR   = ref * 0.94
    if guard.day_open_balance == 0.0:
        guard.day_open_balance = live
    if guard.phase1_start_balance == 0.0:
        guard.phase1_start_balance = ref
    if BOT_MOOD == 3 and guard.funded_start_balance is None:
        guard.funded_start_balance = live
    log.info(
        f"Live balance: ${live:.2f} | ref: ${ref:.2f} | "
        f"Step1 +${GOAT_STEP1_TARGET:.0f} | Step2 +${GOAT_STEP2_TARGET:.0f} | "
        f"Floor ${GOAT_HARD_FLOOR:.0f}")
    return st


# ===========================================================================
# SECTION E: X-J-N SIGNAL + SIZING
# ===========================================================================

def prior_day_levels(df: pd.DataFrame, broker_tz, now: datetime) -> Optional[Dict]:
    """From M5 candles (UTC), compute the prior trading day's high/low.

    A trading day = broker server date (UTC+3): a bar at time t belongs to
    the day labeled broker_tz date of t. The PRIOR day is the most recently
    completed one.
    """
    if df is None or len(df) < 50:
        return None
    d = df.copy()
    d["day"] = d["time"].dt.tz_localize("UTC").dt.tz_convert(broker_tz).dt.date
    today_label = datetime.now(broker_tz).date()
    days = sorted(set(d["day"]))
    prior = [x for x in days if x < today_label]
    if not prior:
        return None
    # Walk back to the most recent day that actually traded (≥100 M5 bars ≈ a
    # real session). This skips weekend/holiday remnants whose "range" is just
    # the spread (e.g. Sunday USDJPY: 19 bars, range 0.02).
    prior_day = None
    sub = None
    for candidate in reversed(prior):
        s = d[d["day"] == candidate]
        if len(s) >= 100:
            prior_day = candidate
            sub = s
            break
    if prior_day is None or sub is None:
        return None
    return {
        "day":    prior_day.isoformat(),
        "high":   float(sub["high"].max()),
        "low":    float(sub["low"].min()),
        "range":  float(sub["high"].max() - sub["low"].min()),
        "n_bars": len(sub),
    }


# A level/edge crossed within this many minutes may still be placed: at the
# session open (or right after the opening range locks) a stop can sit a few
# ticks behind the market, which is exactly the backtest's gap convention
# (`entry = max(level, bar_open)`). A crossing OLDER than this is spent —
# placing it then would fill instantly at a price the strategy never used.
PLACEMENT_GRACE_MIN = 5.0


def _age_min(ts, now: datetime) -> float:
    """Minutes between a candle timestamp and `now` (both naive UTC).

    Unparseable/missing timestamps return 0.0 ("just crossed") so the caller
    stays permissive rather than silently skipping a whole day's side.
    """
    if ts is None:
        return 0.0
    try:
        if hasattr(ts, "to_pydatetime"):
            ts = ts.to_pydatetime()
        if getattr(ts, "tzinfo", None) is not None:
            ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
        return (now - ts).total_seconds() / 60.0
    except Exception:
        return 0.0


def orb_range_today(df: pd.DataFrame, now: datetime) -> Optional[Dict]:
    """Compute the current UTC day's opening range (first ORB_BARS M5 bars).

    Same causal definition as the validated backtest generator (orb_xjn.py
    gen_daily_orb): the opening range is the high/low of the first ORB_BARS M5
    bars of the UTC day (00:00→01:55 UTC for ORB_BARS=24). We only trade the
    break of that range AFTER the range is locked. Returns None until enough
    bars exist (i.e. before ~02:00 UTC). The UTC day is derived from the bar
    timestamps (UTC), independent of the broker-day label grid.
    """
    if df is None or len(df) < ORB_BARS:
        return None
    d = df.copy()
    utc = d["time"].dt.tz_localize("UTC")
    d["utc_date"] = utc.dt.date
    today = now.date()
    sub = d[d["utc_date"] == today]
    if len(sub) < ORB_BARS:
        return None
    # The opening-range window: first ORB_BARS bars of the UTC day = minute
    # offsets [ORB_START_MIN, ORB_START_MIN + 5*ORB_BARS) from 00:00 UTC.
    start = ORB_START_MIN
    end = start + 5 * ORB_BARS
    mins = utc.dt.hour * 60 + utc.dt.minute
    sub = d[(d["utc_date"] == today) & (mins >= start) & (mins < end)]
    if len(sub) < ORB_BARS:
        return None
    hi = float(sub["high"].max())
    lo = float(sub["low"].min())
    # ONE entry per side per UTC day: the validated generator marks a side as
    # `used` the first time a bar trades through its edge (see
    # orb_xjn.gen_daily_orb) and never re-arms it. Reporting both edges here
    # lets a restarted bot distinguish "this side already had its breakout"
    # from "still waiting" — without it a fresh container re-armed a side that
    # had already traded and lost (live 2026-09-15: the XAUUSD ORB long was
    # stopped out at 06:57 and both stops were re-placed at 14:09).
    after = d[(d["utc_date"] == today) & (mins >= end)]

    def _spent(mask) -> bool:
        if mask is None or not bool(mask.any()):
            return False
        return _age_min(after["time"][mask].min(), now) > PLACEMENT_GRACE_MIN

    broke_long = _spent(after["high"] > hi)
    broke_short = _spent(after["low"] < lo)
    return {
        "day":    today.isoformat(),
        "high":   hi,
        "low":    lo,
        "range":  hi - lo,
        "n_bars": int(len(sub)),
        "broke_long":  bool(broke_long),
        "broke_short": bool(broke_short),
    }


def session_level_breaks(df: pd.DataFrame, levels: Optional[Dict],
                         now: Optional[datetime] = None) -> Dict[str, bool]:
    """Has the CURRENT broker session already traded beyond a prior-day level?

    The X-J-N generator places both stops at the broker-day start and allows ONE
    fill per side per day (MAX_TRADES_PER_DAY = 1). A bar that has already
    traded through a level therefore means that side's entry is spent. Placing
    the stop afterwards leaves it BEHIND the market, so the broker fills it
    instantly at a price the strategy never validated — the live 2026-09-14
    18:19 incident (XAUUSD/USDJPY stops for the new day filled immediately at
    154.377 / 4294.21 instead of the 153.871 / 4326.09 levels).

    Returns {} when candles are unavailable so callers keep their old
    behaviour (place the side) rather than silently skipping a day.
    """
    if df is None or len(df) < 50 or not levels:
        return {}
    now = now or utc_now()
    try:
        d = df.copy()
        t = d["time"]
        if getattr(t.dt, "tz", None) is not None:
            t = t.dt.tz_convert("UTC").dt.tz_localize(None)
        d["_t"] = t
    except Exception:
        return {}
    sub = d[d["_t"] >= broker_day_start_utc(now)]
    if len(sub) == 0:
        return {"long": False, "short": False}

    def _spent(mask) -> bool:
        if mask is None or not bool(mask.any()):
            return False
        return _age_min(sub["_t"][mask].min(), now) > PLACEMENT_GRACE_MIN

    return {
        "long":  _spent(sub["high"] > float(levels["high"])),
        "short": _spent(sub["low"] < float(levels["low"])),
    }


def compute_orb_stop_dist(levels: Dict) -> float:
    return ORB_STOP_FRAC * levels["range"]


def compute_stop_dist(levels: Dict) -> float:
    return STOP_FRAC * levels["range"]


def compute_lot_size(symbol: str, stop_dist: float, balance: float) -> float:
    """Constant-notional sizing: risk dollars / (stop distance in pips × pip value).
    Uses the broker-fetched pip value per lot (see TradeLockerClient.get_instrument_spec)."""
    risk_d = CHALLENGE_INITIAL_BALANCE * RISK_PCT * risk_multiplier(balance)
    stop_pips = stop_dist / PIP_SIZE[symbol]
    if stop_pips <= 0:
        return 0.0
    pip_val = PIP_VALUE_PER_LOT.get(symbol, 10.0)
    lots = risk_d / (stop_pips * pip_val)
    step = VOLUME_STEP.get(symbol, 0.01)
    lots = math.floor(lots / step + 1e-9) * step          # round DOWN to the step
    lots = max(MIN_VOLUME.get(symbol, 0.01),
               min(lots, MAX_VOLUME.get(symbol, 10.0)))
    return round(lots, 2)


def compute_orb_lot_size(symbol: str, stop_dist: float, balance: float) -> float:
    """ORB sizing: the X-J-N constant-notional formula scaled by ORB_RISK_MULT
    (0.25× of the FB Winner 1.0% risk — the de-risked ORB leg; §179/§180)."""
    risk_d = CHALLENGE_INITIAL_BALANCE * RISK_PCT * risk_multiplier(balance) \
        * ORB_RISK_MULT
    stop_pips = stop_dist / PIP_SIZE[symbol]
    if stop_pips <= 0:
        return 0.0
    pip_val = PIP_VALUE_PER_LOT.get(symbol, 10.0)
    lots = risk_d / (stop_pips * pip_val)
    step = VOLUME_STEP.get(symbol, 0.01)
    lots = math.floor(lots / step + 1e-9) * step
    lots = max(MIN_VOLUME.get(symbol, 0.01),
               min(lots, MAX_VOLUME.get(symbol, 10.0)))
    return round(lots, 2)


class XJNBot:
    # ── Verified stop-loss attach (2026-09-28) ──────────────────────────
    # A live position MUST end up with a broker-side stop. A single
    # best-effort modify() is exactly how an NDX100 short ran for ~4 h with
    # NO stop: the edit did not land, the caller only logged `modify={ok}`,
    # and the once-per-process reconcile never came back to it. Every attach
    # is therefore WRITE -> RE-READ THE STOP FROM THE BROKER -> retry
    # (bounded), and every loop re-checks each tracked open trade.
    MAX_SL_ATTACH_ATTEMPTS = 4      # modify attempts before escalating
    SL_ATTACH_RETRY_SEC    = 1.0    # pause between attempts
    SL_REPAIR_INTERVAL_SEC = 60.0   # per pair/slot backoff for the loop net
    SL_ALERT_COOLDOWN_SEC  = 6 * 3600.0   # one 🚨 per pair/slot per window

    def __init__(self):
        self.combo = COMBO_PAIRS
        self.log = setup_logging(BOT_NAME)
        self.tg  = TelegramNotifier(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID,
                                    BOT_NAME, self.log)
        # §119 port: the SAME bot body speaks Match-Trader through the
        # TL-surface adapter (mt_adapter.MTAdapter). §120 TACTICS MODE: the
        # credentials are env-only (mt_credentials ships empty), so resolve them
        # ENV-FIRST via _mt_credential_args() — MTAdapter validates arguments,
        # not the environment, and raises before authenticating.
        from mt_adapter import MTAdapter
        self.client = MTAdapter(**_mt_credential_args(), logger=self.log)
        self.guard = GoatRiskGuard(self.log, self.tg)

        # Broker-fetched contract specs: pipValuePerLot, min/max lot, lotStep,
        # measured margin per 1.0 lot. All REAL, read from the broker at startup.
        self.specs: Dict[str, Dict] = {p: {} for p in self.combo}

        self._running = True
        # Per-pair trade state
        self.levels: Dict[str, Optional[Dict]] = {p: None for p in self.combo}
        self.day_levels_computed: Optional[date] = None
        self.pending_orders: Dict[str, Dict[str, str]] = {
            p: {"long": "", "short": ""} for p in self.combo}   # direction -> order id
        self.filled_directions: Dict[str, set] = {p: set() for p in self.combo}
        self.trades: Dict[str, Dict] = {}   # pair -> active trade state (see below)
        self.last_bar_time: Dict[str, Optional[str]] = {p: None for p in self.combo}
        # ── ORB leg (second slot on ORB_PAIRS, Mask31) ──
        self.orb_levels: Dict[str, Optional[Dict]] = {p: None for p in ORB_PAIRS}
        # Per-PAIR UTC day for which this pair's ORB slot was configured. A
        # single shared flag was the 2026-09-15 live defect: adopting XAUUSD's
        # ORB position latched the flag for BOTH pairs, so USDJPY never got its
        # ORB stops that day — they only appeared after a manual redeploy wiped
        # the state. Per-pair latching stops one pair's evidence from
        # suppressing the other pair's setup.
        self.orb_day_computed: Dict[str, Optional[date]] = {p: None for p in ORB_PAIRS}
        # Sides whose opening-range edge has ALREADY been traded through today.
        # Recomputed from candles on every pass, never persisted, and never used
        # to suppress fill handling (only to decide what may be newly placed).
        self._orb_consumed: Dict[str, set] = {p: set() for p in ORB_PAIRS}
        self.orb_pending_orders: Dict[str, Dict[str, str]] = {
            p: {"long": "", "short": ""} for p in ORB_PAIRS}   # direction -> order id
        self.orb_filled_directions: Dict[str, set] = {p: set() for p in ORB_PAIRS}
        self.orb_trades: Dict[str, Dict] = {}   # pair -> active ORB trade state
        # Per-pair consecutive-loss streak for the skip-after-2-losses filter
        # (a pair that loses 2 in a row stands down for its next signal).
        self.loss_streak: Dict[str, int] = {p: 0 for p in self.combo}
        self._error_count = 0
        self._last_heartbeat: Optional[datetime] = None
        self._broker_reconciled = False
        self._goat_guard_block = False   # funded-only new-entry safety latch
        # Failed rollover setup must not hammer the broker every loop. The
        # current day remains unconfigured until cancellation is verified.
        self._rollover_retry_day: Optional[date] = None
        self._rollover_next_retry_at: float = 0.0
        self._rollover_failure_notified_day: Optional[date] = None
        # Pairs the day rollover deliberately stood down today (skip-2,
        # disabled slot, open position, twins) — a restart-adopted partial day
        # must not "repair" those back into trading.
        self._day_setup_skipped: Dict[str, date] = {}
        # Mask31 Winner 2%: the setups admitted TODAY, per broker day, in
        # admission order (keys "PAIR|slot"). Capped by DAY_SETUP_CAP. Persisted
        # so a restart mid-day cannot re-admit a pair and blow the cap.
        self._admitted_day: Optional[date] = None
        self._admitted_setups: List[str] = []
        # Per-pair backoff for completing a day whose setup a restart adopted
        # only partially (bounded by the entry cutoff).
        self._repair_next_at: Dict[str, float] = {}
        # Per pair/slot backoff + alert throttle for the VERIFIED stop attach
        # (see _attach_sl_verified / _ensure_open_trades_protected).
        self._sl_repair_next_at: Dict[str, float] = {}
        self._sl_alert_last: Dict[str, float] = {}
        # Separate throttle for the optional take-profit backstop, so a missing
        # target cannot consume the stop's alert budget (and vice versa).
        self._tp_alert_last: Dict[str, float] = {}

    # ── Broker specs (all REAL, fetched live) ──
    def _fetch_specs(self):
        """Pull every contract fact from the broker and store it. Fills the
        sizing tables with real pip values, lot limits, and measured margin."""
        for p in self.combo:
            spec = self.client.get_instrument_spec(p)
            if spec:
                self.specs[p] = spec
                PIP_VALUE_PER_LOT[p] = spec["pipValuePerLot"]
                MIN_VOLUME[p] = spec["minLot"]
                MAX_VOLUME[p] = spec["maxLot"]
                VOLUME_STEP[p] = spec["lotStep"]
                self.log.info(
                    f"[{p}] broker spec: lot={spec['lotSize']} pipVal=${spec['pipValuePerLot']:.2f}/lot "
                    f"min={spec['minLot']} max={spec['maxLot']} step={spec['lotStep']} "
                    f"leverage={spec['leverage']}")
            # Measure the margin the broker ACTUALLY charges (its engine, not
            # the spec's number): open 0.01 lot, read initialMarginReq, close.
            margin_per_lot = self.client.measure_margin_per_lot(p, max_lots=0.01)
            if margin_per_lot:
                self.specs[p]["marginPerLot"] = margin_per_lot
                self.log.info(f"[{p}] measured margin: ${margin_per_lot:.2f} per 1.0 lot")
            self._save_state()

    def _margin_for_lots(self, pair: str, lots: float) -> Optional[float]:
        """Margin the broker holds for `lots` of `pair`, or None when that
        pair's per-lot margin was never measured."""
        spec = self.specs.get(pair) or {}
        per_lot = spec.get("marginPerLot")
        if not per_lot:
            return None
        try:
            return float(per_lot) * float(lots or 0.0)
        except (TypeError, ValueError):
            return None

    def _committed_margin(self, exclude_pair: str = "",
                          exclude_slot: str = "") -> Tuple[float, List[str], bool]:
        """Margin the account must hold if EVERY leg that can be open at once
        were open. Returns (total, breakdown, complete).

        `exclude_pair`/`exclude_slot` skip ONE (pair, slot) leg — the candidate
        the caller is about to place. Without that, a pair that still has its
        own resting entry committed gets counted TWICE (once as committed, once
        as the candidate) and is wrongly refused. Caught live 2026-09-28:
        `NAS100=2,121 + committed[USDJPY/xjn=390, NAS100/xjn=2,121] = 4,633 ...
        BLOCKED` — that block was spurious. A FALSE block is as damaging as a
        missed one, because the pair just silently stops trading.

        Grouped per (pair, slot) and taking the LARGER of the slot's open
        position and its resting entry, because:
          * MT charges margin only on OPEN positions, so a resting STOP costs
            nothing TODAY — but it can fill at any moment, and every leg comes
            off the same prior-day levels, so it must be reserved for;
          * the fill handler cancels the opposite resting order, so at most ONE
            position per pair per slot can exist (hence max, not sum);
          * the X-J-N and ORB slots CAN both hold the same symbol, so the two
            books ARE summed.
        Summing every resting order instead would over-reserve (a long+short
        pair of stops can never both fill) and starve the book.
        """
        complete = True
        try:
            pos_rows = self.client.get_open_positions() or []
        except Exception:
            pos_rows = []
        try:
            ord_rows = self.client.get_open_orders() or []
        except Exception:
            ord_rows = []
        by_pos_id: Dict[str, Dict] = {}
        for p in pos_rows:
            pid = str(self._row_value(p, "id", "positionId") or "")
            if pid:
                by_pos_id[pid] = p
        by_ord_id: Dict[str, Dict] = {}
        for o in ord_rows:
            oid = str(self._row_value(o, "id", "orderId") or "")
            if oid:
                by_ord_id[oid] = o

        def _qty(row) -> float:
            try:
                return float(self._row_value(row, "qty", "volume") or 0.0)
            except (TypeError, ValueError):
                return 0.0

        total = 0.0
        parts: List[str] = []
        books = ((getattr(self, "trades", None) or {},
                  getattr(self, "pending_orders", None) or {}, "xjn"),
                 (getattr(self, "orb_trades", None) or {},
                  getattr(self, "orb_pending_orders", None) or {}, "orb"))
        for trades, pend, slot in books:
            for pair in (self.combo if slot == "xjn" else ORB_PAIRS):
                if pair == exclude_pair and slot == exclude_slot:
                    continue          # the candidate's own leg — not "committed"
                levels: List[float] = []
                t = trades.get(pair) or {}
                pid = str(t.get("position_id") or "")
                if t.get("open") and pid and pid in by_pos_id:
                    m = self._margin_for_lots(pair, _qty(by_pos_id[pid]))
                    if m is None:
                        complete = False
                    else:
                        levels.append(m)
                for direction in ("long", "short"):
                    oid = str((pend.get(pair) or {}).get(direction) or "")
                    if not oid or oid not in by_ord_id:
                        continue
                    m = self._margin_for_lots(pair, _qty(by_ord_id[oid]))
                    if m is None:
                        complete = False
                    else:
                        levels.append(m)
                if levels:
                    slot_m = max(levels)
                    total += slot_m
                    parts.append(f"{pair}/{slot}={slot_m:,.0f}")
        return total, parts, complete

    def _margin_ok(self, symbol: str, lots: float, balance: float,
                   slot: str = "xjn") -> bool:
        """AGGREGATE margin guard: this leg PLUS everything already committed
        must fit the budget TOGETHER — not merely this leg on its own.

        Live 2026-09-28, once the per-instrument margins were corrected: XAUUSD
        $13,822/lot, USDJPY $1,000/lot, NAS100 $30,340/lot against a $3,766
        budget. At the book's own sizing gold + NAS100 alone is $4,416 = 117%,
        while each leg passes a per-position test comfortably — which is exactly
        how the over-commitment stayed invisible.

        `slot` names the book this candidate belongs to so its OWN leg can be
        excluded from the committed total (see `_committed_margin`).
        """
        mine = self._margin_for_lots(symbol, lots)
        if mine is None:
            return True   # no measurement → let the broker reject if it wants
        cap = max(balance, CHALLENGE_INITIAL_BALANCE) * MARGIN_BUDGET_FRAC
        committed, parts, complete = self._committed_margin(
            exclude_pair=symbol, exclude_slot=slot)
        total = committed + mine
        if total <= cap:
            return True
        self.log.warning(
            f"[{symbol}] aggregate margin guard: {symbol}={mine:,.0f} + "
            f"committed[{', '.join(parts) or '-'}] = {total:,.0f} exceeds the "
            f"{MARGIN_BUDGET_FRAC:.0%} budget {cap:,.0f}"
            + ("" if complete else " (some legs UNMEASURED — this is a LOWER bound)"))
        return False

    # ── Mask31 Winner 2%: the setups-per-day cap ──
    def _ensure_setup_bookkeeping(self):
        """Guarantee the admitted-setup structures exist (old state files and
        hand-built bots predate the Mask31 Winner 2% cap)."""
        if not isinstance(getattr(self, "_admitted_setups", None), list):
            self._admitted_setups = []
        if not hasattr(self, "_admitted_day"):
            self._admitted_day = None

    def _day_setup_cap_ok(self, pair: str, slot: str, balance: float) -> bool:
        """True when admitting one more (pair, slot) setup keeps the broker day
        inside DAY_SETUP_CAP — the validated book's cap (nyrange_fp.ORDER).

        Counts SETUPS ADMITTED today, not positions open right now: a setup once
        admitted stays spent for the day even after its trade closes (the
        strategy's own admission rule). A (pair, slot) already admitted today is
        never re-counted, so a restart or a repair pass cannot burn a second
        slot. DAY_SETUP_CAP=0 disables the cap."""
        if DAY_SETUP_CAP <= 0:
            return True
        self._ensure_setup_bookkeeping()
        day = self._broker_day()
        if self._admitted_day != day:
            self._admitted_day = day
            self._admitted_setups = []
        key = f"{pair}|{str(slot).lower()}"
        if key in self._admitted_setups:
            return True
        if len(self._admitted_setups) >= DAY_SETUP_CAP:
            self.log.warning(
                f"[{pair}] {slot} day-setup cap: {len(self._admitted_setups)} "
                f"admitted >= limit {DAY_SETUP_CAP} today "
                f"({', '.join(self._admitted_setups)}) — skipping entry "
                f"(Mask31 Winner 2%)")
            self.tg.send(
                f"⛔ {pair}: {slot} entry skipped — {len(self._admitted_setups)}"
                f"/{DAY_SETUP_CAP} setups already admitted today")
            return False
        return True

    def _mark_setup_admitted(self, pair: str, slot: str) -> None:
        """Record that (pair, slot) went live today, consuming one day slot."""
        self._ensure_setup_bookkeeping()
        day = self._broker_day()
        if self._admitted_day != day:
            self._admitted_day = day
            self._admitted_setups = []
        key = f"{pair}|{str(slot).lower()}"
        if key not in self._admitted_setups:
            self._admitted_setups.append(key)

    def _day_setup_budget_spent(self) -> bool:
        """True when today's setups/day budget is already used up — the pairs
        the rollover has not touched are then stood down BY DESIGN, not missing
        (so restart reconciliation must not call the day 'incomplete')."""
        if DAY_SETUP_CAP <= 0:
            return False
        self._ensure_setup_bookkeeping()
        return (self._admitted_day == self._broker_day()
                and len(self._admitted_setups) >= DAY_SETUP_CAP)

    # ── §118 concurrent-open-trade cap (restored 2026-09-29 at 3) ──
    def _open_trade_count(self) -> int:
        """How many of OUR positions are OPEN right now, across BOTH books
        (X-J-N + ORB). Counts BROKER state, not memory, so a restart or an
        adoption cannot hide a leg. Fail-closed: if the broker query fails,
        report the cap as reached (a false 'full' skips an entry — safe; a
        false 'empty' would double the book)."""
        try:
            positions = self.client.get_open_positions()
        except Exception:
            positions = None
        if positions is None:
            return MAX_OPEN_TRADES if MAX_OPEN_TRADES > 0 else 0
        ours = 0
        for row in positions or []:
            if self._match_pair(row):
                ours += 1
        return ours

    def _open_trade_cap_ok(self, pair: str, slot: str, balance: float) -> bool:
        """True when placing one more leg keeps the book inside
        MAX_OPEN_TRADES concurrent OPEN positions. MAX_OPEN_TRADES=0 disables."""
        if MAX_OPEN_TRADES <= 0:
            return True
        open_n = self._open_trade_count()
        if open_n >= MAX_OPEN_TRADES:
            self.log.warning(
                f"[{pair}] {slot} open-trade cap: {open_n} open >= limit "
                f"{MAX_OPEN_TRADES} (band {risk_multiplier(balance)}x, "
                f"MAX_OPEN_TRADES={MAX_OPEN_TRADES}) — skipping entry")
            self.tg.send(
                f"⛔ {pair}: {slot} entry skipped — {open_n} trade(s) already "
                f"open (cap {MAX_OPEN_TRADES} at the "
                f"{risk_multiplier(balance)}x band)")
            return False
        return True

    # ── Persistence ──
    @property
    def _state_file(self) -> Path:
        return STATE_DIR / f"state_{STATE_TAG}_{_state_account_key()}.json"

    def _save_state(self):
        payload = {
            "saved_at": utc_now().isoformat(),
            "account_id": MT_ACCOUNT_ID,
            "bot_mood": BOT_MOOD,
            "guard":    self.guard.to_dict(),
            "levels":   {p: (l if l is None else {k: (v.isoformat() if hasattr(v, "isoformat") else v)
                                                   for k, v in l.items()})
                         for p, l in self.levels.items()},
            "day_levels_computed": self.day_levels_computed.isoformat() if self.day_levels_computed else None,
            "pending_orders":      self.pending_orders,
            "filled_directions":   {p: sorted(s) for p, s in self.filled_directions.items()},
            "trades":              self.trades,
            "last_bar_time":       self.last_bar_time,
            "loss_streak":         self.loss_streak,
            "admitted_day":        self._admitted_day.isoformat() if getattr(self, "_admitted_day", None) else None,
            "admitted_setups":     list(getattr(self, "_admitted_setups", []) or []),
            "orb_levels":          {p: (l if l is None else {k: (v.isoformat() if hasattr(v, "isoformat") else v)
                                                             for k, v in l.items()})
                                     for p, l in self.orb_levels.items()},
            "orb_day_computed":    {p: (d.isoformat() if d else None)
                                    for p, d in self.orb_day_computed.items()},
            "orb_pending_orders":  self.orb_pending_orders,
            "orb_filled_directions": {p: sorted(s) for p, s in self.orb_filled_directions.items()},
            "orb_trades":          self.orb_trades,
        }
        try:
            tmp = tempfile.NamedTemporaryFile(mode="w", delete=False,
                                              dir=str(STATE_DIR), suffix=".tmp")
            with tmp:
                json.dump(payload, tmp, indent=2, default=str)
            os.replace(tmp.name, self._state_file)
        except Exception as e:
            self.log.warning(f"State save failed: {e}")

    def _load_state(self):
        if not self._state_file.exists():
            self.log.info("No prior state — fresh start")
            return
        try:
            with open(self._state_file) as f:
                payload = json.load(f)
            if str(payload.get("account_id") or "") != MT_ACCOUNT_ID:
                self.log.warning("State account mismatch — ignoring saved state")
                return
            if int(payload.get("bot_mood", BOT_MOOD)) != BOT_MOOD:
                self.log.warning("State stage mismatch — ignoring saved state")
                return
            self.guard.load_dict(payload.get("guard", {}))
            for p, l in (payload.get("levels") or {}).items():
                if p in self.levels and l is not None:
                    self.levels[p] = l
            dlc = payload.get("day_levels_computed")
            self.day_levels_computed = date.fromisoformat(dlc) if dlc else None
            for p, d in (payload.get("pending_orders") or {}).items():
                if p in self.pending_orders:
                    self.pending_orders[p] = d
            for p, dirs in (payload.get("filled_directions") or {}).items():
                if p in self.filled_directions:
                    self.filled_directions[p] = set(dirs)
            self.trades = payload.get("trades") or {}
            for p in self.combo:
                self.last_bar_time[p] = (payload.get("last_bar_time") or {}).get(p)
            for p, v in (payload.get("loss_streak") or {}).items():
                if p in self.loss_streak:
                    self.loss_streak[p] = int(v)
            _ad = payload.get("admitted_day")
            try:
                self._admitted_day = date.fromisoformat(_ad) if _ad else None
            except (TypeError, ValueError):
                self._admitted_day = None
            _aset = payload.get("admitted_setups")
            self._admitted_setups = [str(k) for k in _aset] if isinstance(_aset, list) else []
            for p, l in (payload.get("orb_levels") or {}).items():
                if p in self.orb_levels and l is not None:
                    self.orb_levels[p] = l
            odc = payload.get("orb_day_computed")
            if isinstance(odc, dict):
                for p, v in odc.items():
                    if p in self.orb_day_computed:
                        self.orb_day_computed[p] = date.fromisoformat(v) if v else None
            else:
                # Legacy single-flag state (written before 2026-09-15): the one
                # flag described both pairs.
                legacy = date.fromisoformat(odc) if odc else None
                for p in self.orb_day_computed:
                    self.orb_day_computed[p] = legacy
            for p, d in (payload.get("orb_pending_orders") or {}).items():
                if p in self.orb_pending_orders:
                    self.orb_pending_orders[p] = d
            for p, dirs in (payload.get("orb_filled_directions") or {}).items():
                if p in self.orb_filled_directions:
                    self.orb_filled_directions[p] = set(dirs)
            self.orb_trades = payload.get("orb_trades") or {}
            self.log.info(f"State restored | Phase {self.guard.phase} | "
                          f"daily_locked={self.guard.daily_locked}")
        except Exception as e:
            self.log.warning(f"State load failed (starting fresh): {e}")

    # ── Broker reconciliation (pull, don't assume) ──
    @staticmethod
    def _row_value(row: Dict, *keys):
        """Read a TradeLocker field across API/config naming variants."""
        for key in keys:
            if key in row and row[key] not in (None, ""):
                return row[key]
        lowered = {str(k).lower(): v for k, v in row.items()}
        for key in keys:
            value = lowered.get(key.lower())
            if value not in (None, ""):
                return value
        return None

    @classmethod
    def _position_direction(cls, position: Dict) -> Optional[str]:
        raw = cls._row_value(position, "side", "positionSide", "direction", "type")
        text = str(raw or "").strip().lower()
        if text in {"buy", "long", "1", "buy_position"}:
            return "long"
        if text in {"sell", "short", "-1", "sell_position"}:
            return "short"
        return None

    @classmethod
    def _position_entry(cls, position: Dict) -> Optional[float]:
        raw = cls._row_value(
            position, "avgPrice", "openPrice", "averagePrice", "entryPrice", "price"
        )
        try:
            value = float(raw)
            return value if math.isfinite(value) and value > 0 else None
        except (TypeError, ValueError):
            return None

    @classmethod
    def _position_qty(cls, position: Dict) -> Optional[float]:
        raw = cls._row_value(position, "qty", "quantity", "volume", "size")
        try:
            value = abs(float(raw))
            return value if math.isfinite(value) and value > 0 else None
        except (TypeError, ValueError):
            return None

    @classmethod
    def _position_id(cls, position: Dict) -> str:
        return str(cls._row_value(position, "id", "positionId") or "")

    def _match_pair(self, row: Dict) -> Optional[str]:
        return next((p for p in self.combo if self.client._row_matches_symbol(row, p)), None)

    # ── ORB bookkeeping ──
    def _ensure_orb_bookkeeping(self):
        """Guarantee the per-pair ORB structures exist (old state files and
        hand-built bots carried a single scalar `orb_day_computed`)."""
        if not isinstance(getattr(self, "orb_day_computed", None), dict):
            legacy = getattr(self, "orb_day_computed", None)
            self.orb_day_computed = {p: None for p in ORB_PAIRS}
            if isinstance(legacy, date):
                for p in self.orb_day_computed:
                    self.orb_day_computed[p] = legacy
        if not isinstance(getattr(self, "_orb_consumed", None), dict):
            self._orb_consumed = {p: set() for p in ORB_PAIRS}
        if not isinstance(getattr(self, "orb_filled_directions", None), dict):
            self.orb_filled_directions = {p: set() for p in ORB_PAIRS}
        if not isinstance(getattr(self, "_day_setup_skipped", None), dict):
            self._day_setup_skipped = {}
        if not isinstance(getattr(self, "_repair_next_at", None), dict):
            self._repair_next_at = {}
        if not isinstance(getattr(self, "_sl_repair_next_at", None), dict):
            self._sl_repair_next_at = {}
        if not isinstance(getattr(self, "_sl_alert_last", None), dict):
            self._sl_alert_last = {}
        if not isinstance(getattr(self, "_tp_alert_last", None), dict):
            self._tp_alert_last = {}
        self._ensure_setup_bookkeeping()

    # ── Broker-readable protective levels ───────────────────────────────
    # Field names that carry each level, first on the POSITION row itself and
    # then on a protective child order. Match-Trader keeps BOTH the stop and the
    # take-profit INLINE on the position row (`stopLoss` / `takeProfit`) and
    # creates no protective child order for them — verified live 2026-09-28. The
    # child-order scan is the TradeLocker-era fallback and is kept because it is
    # harmless and still correct where a child order does exist.
    LEVEL_KEYS = {
        "sl": (("stopLoss", "stopLossPrice", "sl"), ("stopPrice", "price")),
        "tp": (("takeProfit", "takeProfitPrice", "tp"),
               ("takeProfit", "takeProfitPrice", "price")),
    }

    def _protective_level_price(self, position_id, positions=None, orders=None,
                                pos_row=None, kind: str = "sl") -> Optional[float]:
        """The live price of one protective level on one broker position.

        Reads the position row first, then falls back to the protective child
        order that carries `positionId == this position`. Returns None when the
        level is absent — and also when it cannot be read, so callers must treat
        None as "not proven present" rather than as "known absent".
        """
        want = str(position_id or "")
        if not want:
            return None
        pos_keys, order_keys = self.LEVEL_KEYS.get(kind, self.LEVEL_KEYS["sl"])
        # 1) numeric level fields on the position row itself, when present.
        if pos_row is None:
            for p in (positions or []):
                if str(self._row_value(p, "id", "positionId") or "") == want:
                    pos_row = p
                    break
        for k in pos_keys:
            v = self._row_value(pos_row or {}, k)
            try:
                val = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(val) and val > 0:
                return val
        # 2) resolve the protective child order (positionId == this position).
        if orders is None:
            try:
                orders = self.client.get_open_orders() or []
            except Exception:
                orders = []
        for o in orders:
            if str(self._row_value(o, "positionId", "positionID") or "") != want:
                continue
            for k in order_keys:
                v = self._row_value(o, k)
                try:
                    val = float(v)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(val) and val > 0:
                    return val
        return None

    def _protective_stop_price(self, position_id, positions=None, orders=None,
                               pos_row=None) -> Optional[float]:
        """The live stop price of one broker position, or None.

        TradeLocker's POSITION row exposes only `stopLossId` — the PRICE lives on
        the protective child order (the same reason its order history has no
        P&L field). Reading only the position row is why a restart could not see
        that TP1 had already landed: it closed a second 25% slice and then
        re-issued an SL move the broker answered with "Nothing to change."
        (live 2026-09-15 USDJPY: 0.01 closed at 05:28 and again at 06:58, plus
        ~55 error lines per hour).
        """
        return self._protective_level_price(position_id, positions, orders,
                                            pos_row, kind="sl")

    def _protective_tp_price(self, position_id, positions=None, orders=None,
                             pos_row=None) -> Optional[float]:
        """The live take-profit price of one broker position, or None."""
        return self._protective_level_price(position_id, positions, orders,
                                            pos_row, kind="tp")

    # ── Verified protection (stop + take-profit backstop) ────────────────
    def _broker_position_row(self, position_id, symbol="") -> Tuple[str, Optional[Dict]]:
        """Locate ONE position row on the broker.

        ("ok", row)      -> found
        ("gone", None)   -> not open any more (nothing left to protect)
        ("unknown", None)-> the READ FAILED; callers must NOT read this as safe

        Fail-UNKNOWN on purpose: an unreadable broker is never reported as
        "protected", the same rule the verified flatten (§135) uses.
        """
        try:
            rows = self.client.get_open_positions()
        except Exception as e:
            self.log.warning(f"position check: open positions unreadable: {e}")
            return "unknown", None
        if rows is None:
            return "unknown", None
        want = str(position_id or "")
        row = None
        for p in (rows or []):
            if want and str(self._row_value(p, "id", "positionId") or "") == want:
                row = p
                break
        if row is None and symbol:
            for p in (rows or []):
                try:
                    if self.client._row_matches_symbol(p, symbol):
                        row = p
                        break
                except Exception:
                    continue
        if row is None:
            return "gone", None
        return "ok", row

    def _broker_level_state(self, position_id, symbol: str, kind: str,
                            ok_name: str) -> Tuple[str, Optional[float]]:
        """Read one protective level off the broker. `ok_name` is the state
        string meaning "present" ("stop" for SL, "tp" for TP)."""
        state, row = self._broker_position_row(position_id, symbol=symbol)
        if state != "ok":
            return state, None
        # Key the level read on the ROW's own id, not the caller's. When the
        # caller's id is stale and the row was matched by SYMBOL, keying on the
        # stale id finds no row inside _protective_level_price and reports
        # "none" even though a verified stop is sitting on the position — a
        # permanent false UNPROTECTED alarm (found live 2026-09-28).
        pid = str(self._row_value(row, "id", "positionId") or "") or str(position_id or "")
        px = self._protective_level_price(pid, positions=[row], kind=kind)
        return (ok_name, px) if px else ("none", None)

    def _broker_stop_state(self, position_id, symbol="") -> Tuple[str, Optional[float]]:
        """What the BROKER says about one position's stop.

        Returns (state, price):
          ("stop", px)    -> a positive broker-side stop exists (PROTECTED)
          ("none", None)  -> the position is open but carries NO stop
          ("gone", None)  -> that position is no longer open (nothing to protect)
          ("unknown", None) -> the read failed; callers must NOT read this as safe
        """
        return self._broker_level_state(position_id, symbol, "sl", "stop")

    def _broker_tp_state(self, position_id, symbol="") -> Tuple[str, Optional[float]]:
        """What the BROKER says about one position's take-profit backstop.

        Same four states as `_broker_stop_state`, with ("tp", px) meaning a
        positive broker-side take-profit exists. "none" is NOT an emergency —
        the take-profit is optional protection that only pays when the bot is
        not alive to close the runner itself.
        """
        return self._broker_level_state(position_id, symbol, "tp", "tp")

    def _broker_protection_state(self, position_id, symbol="") -> Tuple[
            str, Optional[float], str, Optional[float]]:
        """Stop AND take-profit state for one position from a SINGLE read.

        Returns (sl_state, sl_px, tp_state, tp_px) using the same state names as
        `_broker_stop_state` / `_broker_tp_state`. The every-loop net uses this
        so checking one open position costs one open-positions query, not three.
        """
        state, row = self._broker_position_row(position_id, symbol=symbol)
        if state != "ok":
            return state, None, state, None
        # Key the level read on the ROW's own id, not the caller's. When the
        # caller's id is stale and the row was matched by SYMBOL, keying on the
        # stale id finds no row inside _protective_level_price and reports
        # "none" even though a verified stop is sitting on the position — a
        # permanent false UNPROTECTED alarm (found live 2026-09-28).
        pid = str(self._row_value(row, "id", "positionId") or "") or str(position_id or "")
        sl = self._protective_level_price(pid, positions=[row], kind="sl")
        tp = self._protective_level_price(pid, positions=[row], kind="tp")
        sl_state, sl_px = ("stop", sl) if sl else ("none", None)
        tp_state, tp_px = ("tp", tp) if tp else ("none", None)
        return sl_state, sl_px, tp_state, tp_px

    def _attach_sl_verified(self, pair, position_id, sl, tag="", tp=None,
                            tp_tol=None) -> bool:
        """Write a broker-side stop and PROVE the broker took it.

        Returns True only when a stop is readable back from the broker (or the
        position is already closed, i.e. there is nothing left to protect).
        A stop that cannot be verified after MAX_SL_ATTACH_ATTEMPTS is
        escalated (CRITICAL log + throttled Telegram) instead of being logged
        and forgotten, and the caller's trade stays tracked so the per-loop
        safety net keeps retrying.

        `tp` optionally adds the broker-side take-profit BACKSTOP. It is
        attempted only once the stop above is already verified, and its own
        result cannot change this method's — the stop is the safety-critical
        level, the take-profit is upside insurance for a dead bot.
        """
        label = f"[{pair}{('/' + tag) if tag else ''}]"
        if not sl:
            self.log.critical(
                f"🚨 {label} refusing to attach a stop for position "
                f"{position_id}: no stop price was computed")
            self._alert_sl_failure(pair, tag, position_id, sl)
            return False
        for attempt in range(1, self.MAX_SL_ATTACH_ATTEMPTS + 1):
            try:
                # tp=None on purpose, even when a backstop was requested: this
                # payload must carry a stop and NOTHING ELSE, so a broker that
                # dislikes the target can never reject the write that protects
                # the position. The target gets its own, later, fail-soft write.
                ok, msg = self.client.modify_position(
                    position_id, sl=sl, tp=None, symbol=pair)
            except Exception as e:
                ok, msg = False, f"{type(e).__name__}: {e}"
            state, px = self._broker_stop_state(position_id, symbol=pair)
            if state == "stop":
                if attempt > 1 or not ok:
                    self.log.warning(
                        f"{label} stop verified on attempt {attempt}/"
                        f"{self.MAX_SL_ATTACH_ATTEMPTS} "
                        f"(modify ok={ok} {msg}) — broker stop={px}")
                # Stop is PROVEN in place; now the optional upside backstop.
                self._attach_tp_verified(pair, position_id, tp, tag=tag, tol=tp_tol)
                return True
            if state == "gone":
                # Filled and already gone again (SL hit, TP, EOD flatten).
                self.log.warning(
                    f"{label} position {position_id} is already closed — "
                    f"stop attach skipped (modify ok={ok} {msg})")
                return True
            self.log.warning(
                f"{label} stop NOT visible after attempt {attempt}/"
                f"{self.MAX_SL_ATTACH_ATTEMPTS} (broker state={state}, "
                f"modify ok={ok} {msg}, wanted {sl}) — retrying")
            if attempt < self.MAX_SL_ATTACH_ATTEMPTS:
                time.sleep(self.SL_ATTACH_RETRY_SEC)
        self.log.critical(
            f"🚨 {label} POSITION {position_id} IS UNPROTECTED — stop {sl} could "
            f"not be verified after {self.MAX_SL_ATTACH_ATTEMPTS} attempts. "
            f"The bot keeps retrying; SET THE STOP MANUALLY NOW.")
        self._alert_sl_failure(pair, tag, position_id, sl)
        return False

    def _attach_tp_verified(self, pair, position_id, tp, tag="", tol=None) -> bool:
        """Attach a broker-side TAKE-PROFIT and prove the broker took it.

        This is a BACKSTOP, not the primary exit. The bot still banks TP1 (25%
        partial + stop to +1R) and closes the runner to TP2 itself, so while the
        bot is alive a live take-profit changes nothing. What it buys is that a
        runner whose bot has died still pays at target instead of riding all the
        way back to the stop.

        Fail-SOFT by design: a take-profit is optional protection, so a failure
        here is logged and alerted but NEVER allowed to invalidate the stop that
        was just verified. It also re-passes the LIVE stop on every write, so
        this can never clear the stop while adding the target.
        """
        if not tp:
            return True
        label = f"[{pair}{('/' + tag) if tag else ''}]"
        # Never edit a stop away while adding a target: re-read it and pass it
        # back explicitly rather than relying on the adapter to preserve it.
        sl_state, sl_px = self._broker_stop_state(position_id, symbol=pair)
        if sl_state == "gone":
            return True
        if sl_state != "stop":
            self.log.warning(
                f"{label} skipping take-profit backstop {tp} for position "
                f"{position_id}: the stop is not verified (state={sl_state}) — "
                f"protection first, target second")
            return False
        state, px = self._broker_tp_state(position_id, symbol=pair)
        if state == "gone":
            return True
        if state == "tp" and px is not None and (
                tol is None or abs(float(px) - float(tp)) <= tol):
            return True   # already there — never needlessly touch a live target
        for attempt in range(1, self.MAX_SL_ATTACH_ATTEMPTS + 1):
            try:
                ok, msg = self.client.modify_position(
                    position_id, sl=sl_px, tp=tp, symbol=pair)
            except Exception as e:
                ok, msg = False, f"{type(e).__name__}: {e}"
            state, px = self._broker_tp_state(position_id, symbol=pair)
            if state in ("tp", "gone"):
                if attempt > 1 or not ok:
                    self.log.warning(
                        f"{label} take-profit verified on attempt {attempt}/"
                        f"{self.MAX_SL_ATTACH_ATTEMPTS} "
                        f"(modify ok={ok} {msg}) — broker TP={px}")
                return True
            self.log.warning(
                f"{label} take-profit NOT visible after attempt {attempt}/"
                f"{self.MAX_SL_ATTACH_ATTEMPTS} (broker state={state}, "
                f"modify ok={ok} {msg}, wanted {tp}) — retrying")
            if attempt < self.MAX_SL_ATTACH_ATTEMPTS:
                time.sleep(self.SL_ATTACH_RETRY_SEC)
        self.log.error(
            f"{label} could not verify a broker take-profit {tp} after "
            f"{self.MAX_SL_ATTACH_ATTEMPTS} attempts. The STOP is in place, so "
            f"the position stays protected; the runner will only pay while this "
            f"bot is alive. The every-loop net keeps retrying.")
        self._alert_tp_failure(pair, tag, position_id, tp)
        return False

    def _alert_tp_failure(self, pair, tag, position_id, tp):
        """Telegram ⚠️ for an unverified take-profit backstop.

        Deliberately a WARNING, not the stop's 🚨: the stop is verified, so the
        loss side is already capped — this only means the runner would not be
        banked at target if the bot stopped running. Same throttle as the stop
        alert so the 3-second loop cannot flood the channel.
        """
        if not isinstance(getattr(self, "_tp_alert_last", None), dict):
            self._tp_alert_last = {}
        key = f"tp|{tag or 'sl'}|{pair}"
        now_t = time.time()
        if now_t - self._tp_alert_last.get(key, 0.0) < self.SL_ALERT_COOLDOWN_SEC:
            return
        self._tp_alert_last[key] = now_t
        self.tg.send(
            f"⚠️ {pair} take-profit backstop NOT verified\n"
            f"Slot: {tag or 'n/a'} | position {position_id} | target {tp}\n"
            f"The STOP is verified, so the position is protected — but the "
            f"runner would only pay while the bot is alive. The bot keeps "
            f"retrying every loop.")

    @staticmethod
    def _tp_target(t) -> Optional[float]:
        """The broker-side take-profit BACKSTOP price for a tracked trade.

        TP2 for the X-J-N slot (the runner's real target — the pre-TP1 book
        aims at TP2 as well, and a same-bar TP1+TP2 gap is already closed at
        TP2 by `_manage_trades`). The ORB slot has a single `tp`. Returns None
        for state written by an older bot that has neither.
        """
        for k in ("tp2", "tp"):
            try:
                v = float(t.get(k))
            except (TypeError, ValueError):
                continue
            if math.isfinite(v) and v > 0:
                return v
        return None

    @staticmethod
    def _tp_tol(t) -> Optional[float]:
        """Match tolerance for an existing broker take-profit: a tenth of the
        stop distance, the same slack the adoption paths use, so a
        broker-rounded price still counts as the target we asked for."""
        try:
            sd = float(t.get("stop_dist"))
        except (TypeError, ValueError):
            return None
        return 0.10 * sd if math.isfinite(sd) and sd > 0 else None

    def _alert_sl_failure(self, pair, tag, position_id, sl):
        """Telegram 🚨 for an unverified stop — at most once per pair/slot per
        SL_ALERT_COOLDOWN_SEC, so a broken attach is loud without letting the
        3-second loop turn the channel into a flood."""
        if not isinstance(getattr(self, "_sl_alert_last", None), dict):
            self._sl_alert_last = {}
        if not isinstance(getattr(self, "_tp_alert_last", None), dict):
            self._tp_alert_last = {}
        key = f"{tag or 'sl'}|{pair}"
        now_t = time.time()
        if now_t - self._sl_alert_last.get(key, 0.0) < self.SL_ALERT_COOLDOWN_SEC:
            return
        self._sl_alert_last[key] = now_t
        self.tg.send(
            f"🚨 {pair} POSITION IS UNPROTECTED\n"
            f"Slot: {tag or 'n/a'} | position {position_id} | stop {sl}\n"
            f"No broker-side stop could be verified after "
            f"{self.MAX_SL_ATTACH_ATTEMPTS} attempts. The bot keeps retrying — "
            f"SET THE STOP MANUALLY NOW.")

    def _ensure_open_trades_protected(self):
        """Every-loop safety net: no tracked OPEN trade may sit without a
        broker-side stop, and every live runner keeps its TP2 backstop.

        The fill-time attach can fail (rejected edit, transient API error) and
        nothing else revisits it — the reconcile/adoption path runs ONCE per
        process, so a long-lived container would never come back to the
        position. Throttled per pair/slot so an unreachable broker cannot turn
        the 3-second loop into a request storm.

        The take-profit half is the OPTIONAL backstop: the bot is still the
        primary exit, so a missing target is repaired quietly (WARNING, not the
        stop's CRITICAL) and never blocks the stop check above it. It is
        re-checked here because a partial close can drop the inline level.
        """
        if not isinstance(getattr(self, "_sl_repair_next_at", None), dict):
            self._sl_repair_next_at = {}
        now_t = time.time()
        books = ((getattr(self, "trades", None) or {}, "xjn"),
                 (getattr(self, "orb_trades", None) or {}, "orb"))
        for book, slot in books:
            for pair, t in list(book.items()):
                if not t or not t.get("open"):
                    continue
                target = t.get("sl")
                if not target:
                    continue
                key = f"{slot}|{pair}"
                if now_t < self._sl_repair_next_at.get(key, 0.0):
                    continue
                # One read answers both levels (request economy: this runs every
                # loop, for every tracked trade, on both books).
                state, px, tp_state, tp_px = self._broker_protection_state(
                    t.get("position_id"), symbol=pair)
                if state == "gone":
                    continue
                if state == "unknown":
                    self._sl_repair_next_at[key] = now_t + self.SL_REPAIR_INTERVAL_SEC
                    self.log.warning(
                        f"[{pair}/{slot}] stop state unreadable — not assuming it "
                        f"is protected; re-checking in "
                        f"{self.SL_REPAIR_INTERVAL_SEC:.0f}s")
                    continue
                if state == "none":
                    self._sl_repair_next_at[key] = now_t + self.SL_REPAIR_INTERVAL_SEC
                    self.log.warning(
                        f"[{pair}/{slot}] open position {t.get('position_id')} has NO "
                        f"broker-side stop — re-attaching {target}")
                    self._attach_sl_verified(pair, t.get("position_id"), target,
                                             tag=f"{slot}-repair",
                                             tp=self._tp_target(t),
                                             tp_tol=self._tp_tol(t))
                    continue
                # Stop is verified. Keep the optional upside backstop alive too.
                tp_target = self._tp_target(t)
                if not tp_target:
                    continue
                tol = self._tp_tol(t)
                if tp_state == "tp" and tp_px is not None and (
                        tol is None or abs(tp_px - tp_target) <= tol):
                    continue
                if tp_state == "unknown":
                    self._sl_repair_next_at[key] = now_t + self.SL_REPAIR_INTERVAL_SEC
                    self.log.warning(
                        f"[{pair}/{slot}] take-profit state unreadable — the stop "
                        f"is verified, so the position is protected; re-checking "
                        f"in {self.SL_REPAIR_INTERVAL_SEC:.0f}s")
                    continue
                self._sl_repair_next_at[key] = now_t + self.SL_REPAIR_INTERVAL_SEC
                self.log.warning(
                    f"[{pair}/{slot}] open position {t.get('position_id')} has no "
                    f"broker-side take-profit — re-attaching backstop {tp_target}")
                self._attach_tp_verified(pair, t.get("position_id"), tp_target,
                                         tag=f"{slot}-tp-repair", tol=tol)

    def _levels_for_recovery(self, pair: str) -> Optional[Dict]:
        df = self.client.get_candles_ml(pair, 5, 2000)
        return prior_day_levels(df, BROKER_TZ, utc_now())

    def _orb_levels_for_adoption(self, pair) -> Optional[Dict]:
        """Today's locked opening range for ORB-slot classification (None
        until the range locks, e.g. before ~02:00 UTC on a fresh day)."""
        if pair not in ORB_PAIRS:
            return None
        lv = self.orb_levels.get(pair)
        if lv and lv.get("range", 0) > 0:
            return lv
        try:
            return self._compute_orb_levels(pair)
        except Exception:
            return None

    def _slot_for(self, pair, direction, price) -> str:
        """Classify an adopted position/order into its slot: 'orb' if the
        entry/stop sits AT the current opening-range edge (a filled/broken
        ORB range breakout), else 'xjn' (prior-day Donchian levels). An
        X-J-N + ORB position on the SAME symbol is normal in Mask31."""
        if pair not in ORB_PAIRS:
            return "xjn"
        if price is None:
            return "xjn"
        orb_lv = self._orb_levels_for_adoption(pair)
        if not orb_lv or orb_lv.get("range", 0) <= 0:
            return "xjn"
        tol = 0.35 * orb_lv["range"]
        ref = orb_lv["high"] if direction == "long" else orb_lv["low"]
        return "orb" if abs(price - ref) <= tol else "xjn"

    def _audit_broker_protection(self, positions, orders) -> None:
        """Boot-time, READ-ONLY census of what the broker is actually holding.

        §138.4: roughly HALF of the recent closed positions carried
        `stopLoss = 0` at close, so the §136 naked position was not a one-off.
        This reports the TRUE starting state BEFORE reconciliation adopts or
        attaches anything, so the operator can see how widespread it is. It
        changes no position and no order — reconciliation does the repairing.
        """
        rows = list(positions or [])
        if not rows:
            self.log.info("protection audit: no open positions at boot")
            return
        # Positions the loaded state believed it was managing. Any of those with
        # no broker stop is the §136 signature: tracked, and unprotected.
        tracked_ids = set()
        for book in (getattr(self, "trades", None) or {},
                     getattr(self, "orb_trades", None) or {}):
            for t in book.values():
                if t and t.get("open") and t.get("position_id"):
                    tracked_ids.add(str(t["position_id"]))
        naked, tpless, tracked_naked = [], [], []
        try:
            for pos in rows:
                pid = str(self._row_value(pos, "id", "positionId") or "")
                try:
                    pair = self._match_pair(pos)
                except Exception:
                    pair = None
                pair = pair or str(self._row_value(pos, "symbol") or "?")
                sl = self._protective_stop_price(pid, positions=[pos], orders=orders)
                tp = self._protective_tp_price(pid, positions=[pos], orders=orders)
                if not sl:
                    naked.append(f"{pair}#{pid}")
                    if pid in tracked_ids:
                        tracked_naked.append(f"{pair}#{pid}")
                if not tp:
                    tpless.append(f"{pair}#{pid}")
        except Exception as e:
            self.log.warning(f"protection audit could not complete: {e}")
            return
        self.log.info(
            f"protection audit: {len(rows)} open position(s) | "
            f"{len(naked)} WITHOUT a broker stop | "
            f"{len(tpless)} without a take-profit backstop | "
            f"{len(tracked_naked)} of those were already tracked")
        if not naked:
            return
        self.log.warning(
            f"🚨 protection audit: NO BROKER STOP on {', '.join(naked)} "
            f"— reconciliation attaches one now")
        shown = ", ".join(naked[:8])
        self.tg.send(
            f"🔎 Protection audit at boot\n"
            f"{len(rows)} open position(s); {len(naked)} carried NO broker stop:\n"
            f"{shown}"
            + (f"\n(+{len(naked) - 8} more)" if len(naked) > 8 else "")
            + (f"\n{len(tracked_naked)} were positions the bot thought it was "
               f"managing." if tracked_naked else "")
            + "\nStops are being attached now.")

    def _reconcile_broker_state(self) -> bool:
        """Make local trade/order state match the broker on startup.

        Adopt any X-J-N position or resting entry order the broker currently
        has, so a restart never orphans risk. Non-broker state (phase, valid
        days, daily lock, loss streak) is preserved.
        """
        self._ensure_orb_bookkeeping()
        positions = self.client.get_open_positions()
        orders = self.client.get_open_orders()
        if positions is None or orders is None:
            self.log.error("Broker reconciliation skipped: positions/orders query failed")
            return False
        # §138.4 — read-only census BEFORE anything is adopted or attached, so the
        # reported state is the broker's own and not one we just repaired.
        self._audit_broker_protection(positions, orders)
        # A filled stop can gap materially away from its requested entry price.
        # Keep its originating order available so slot classification below uses
        # the stop price, not the slipped fill price.
        history = self.client.get_orders_history(limit=80) or []

        previously_tracked = {
            p: ((self.trades.get(p) or {}).get("position_id"))
            for p in self.combo
        }
        previously_tracked_orb = {
            p: ((self.orb_trades.get(p) or {}).get("position_id"))
            for p in ORB_PAIRS
        }

        # Rebuild broker-derived state from scratch (the broker is the truth).
        self.trades = {}
        self.pending_orders = {p: {"long": "", "short": ""} for p in self.combo}
        self.filled_directions = {p: set() for p in self.combo}
        # ORB slot (Mask31 second slot) rebuilt alongside the X-J-N slot.
        self.orb_trades = {}
        self.orb_pending_orders = {p: {"long": "", "short": ""} for p in ORB_PAIRS}
        self.orb_filled_directions = {p: set() for p in ORB_PAIRS}

        adopted = set()
        for pos in positions:
            pair = self._match_pair(pos)
            if pair is None:
                continue
            direction = self._position_direction(pos)
            entry = self._position_entry(pos)
            position_id = self._position_id(pos)
            qty = self._position_qty(pos)
            if not direction or not position_id:
                self.log.error(f"[{pair}] broker position missing side/ID — cannot adopt safely")
                self.tg.send(f"🛑 {pair}: broker position could not be adopted (missing side/ID)")
                return False
            slot = self._slot_for(pair, direction, entry)
            # Prefer the same-direction originating entry stop from history.
            # Protective exits have the opposite side, so they are excluded.
            for row in history:
                if str(self._row_value(row, "positionId", "positionID") or "") != str(position_id):
                    continue
                if self._match_pair(row) != pair:
                    continue
                row_side = str(self._row_value(row, "side", "direction") or "").lower()
                row_direction = ("long" if row_side in {"buy", "long"}
                                 else "short" if row_side in {"sell", "short"} else None)
                if row_direction != direction:
                    continue
                # The originating stop's LEVEL can sit in either field: the
                # broker's history rows carry stopPrice='0' for a stop order
                # and the real order price in `price` (live 2026-09-15: the
                # USDJPY ORB fill, stopPrice='0' / price=154.768). Accepting a
                # '0' stopPrice rejected the row, so classification fell back
                # to the SLIPPED fill price and adopted the ORB position into
                # the X-J-N slot — wrong exit plan, and the occupied X-J-N slot
                # could later be overwritten by a genuine X-J-N fill, leaving
                # the ORB position unmanaged. Take the first POSITIVE value.
                level = None
                for _k in ("stopPrice", "price"):
                    _v = self._row_value(row, _k)
                    if _v in (None, ""):
                        continue
                    try:
                        _f = float(_v)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(_f) and _f > 0:
                        level = _f
                        break
                if level is not None:
                    slot = self._slot_for(pair, direction, level)
                    break
            if slot == "orb":
                # ── ORB slot adoption (Mask31 second slot) ──
                orb_lv = self._orb_levels_for_adoption(pair)
                if not orb_lv or orb_lv.get("range", 0) <= 0:
                    self.log.error(f"[{pair}] cannot adopt ORB position: opening range unavailable")
                    self.tg.send(f"🛑 {pair}: ORB adoption failed — opening range unavailable")
                    return False
                stop_dist = compute_orb_stop_dist(orb_lv)
                sign = 1.0 if direction == "long" else -1.0
                if entry is None:
                    entry = orb_lv["high"] if direction == "long" else orb_lv["low"]
                sl0 = entry - sign * stop_dist
                tp = entry + sign * ORB_TP_R * stop_dist
                existing = self.orb_trades.get(pair)
                if existing and existing.get("open") \
                        and str(existing.get("position_id")) != str(position_id):
                    # Twin ORB positions on one symbol (racing instances).
                    ids_old = str(existing.get("position_id"))
                    self.log.critical(
                        f"🚨 [{pair}] TWIN ORB positions: tracked {ids_old} + newly seen "
                        f"{position_id} — keeping ORIGINAL; extra keeps broker SL")
                    self.tg.send(
                        f"🚨 {pair}: TWO ORB positions after restart\n"
                        f"Managing {ids_old} only. Extra ({position_id}) keeps its "
                        f"broker SL. Do not redeploy mid-session.")
                    self._orb_twins_symbols = set(
                        list(getattr(self, "_orb_twins_symbols", set())) + [pair])
                    continue
                self.orb_trades[pair] = {
                    "direction":   direction,
                    "entry":       entry,
                    "position_id": position_id,
                    "stop_dist":   stop_dist,
                    "sl":          sl0,
                    "tp":          tp,
                    "full_qty":    qty,
                    "open":        True,
                }
                self.orb_filled_directions[pair].add(direction)
                # Attach the ORB SL only if the broker has none (TP is
                # bot-managed at 2R, matching _arm_orb_position).
                has_sl = False
                for k in ("stopLossId", "stopLoss", "stopLossPrice", "sl"):
                    v = self._row_value(pos, k)
                    if v in (None, ""):
                        continue
                    if k == "stopLossId":
                        has_sl = True
                        break
                    try:
                        if float(v) > 0:
                            has_sl = True
                            break
                    except (TypeError, ValueError):
                        pass
                if not has_sl:
                    if not self._attach_sl_verified(pair, position_id, sl0,
                                                    tag="orb-adopt", tp=tp,
                                                    tp_tol=0.10 * stop_dist):
                        self.log.error(
                            f"[{pair}] ORB SL attach NOT verified during adoption "
                            f"(retried {self.MAX_SL_ATTACH_ATTEMPTS}x) — position "
                            f"{position_id} is UNPROTECTED")
                        self.tg.send(
                            f"🛑 {pair}: ORB SL attach failed during adoption — "
                            f"retrying until a stop is verified")
                        return False
                if previously_tracked_orb.get(pair) != position_id:
                    self.log.warning(
                        f"[{pair}] adopted ORB broker position {position_id} ({direction}) "
                        f"entry={entry:.4f} SL={sl0:.4f} TP={tp:.4f}")
                    self.tg.send(
                        f"♻️ {pair} ORB position adopted after restart\n"
                        f"{direction.upper()} @ {entry:.4f} | SL {sl0:.4f} | TP {tp:.4f}")
                continue

            # ── X-J-N slot adoption (the original single slot) ──
            lv = self.levels.get(pair) or self._levels_for_recovery(pair)
            if not lv or lv.get("range", 0) <= 0:
                self.log.error(f"[{pair}] cannot adopt position: prior-day levels unavailable")
                self.tg.send(f"🛑 {pair}: adoption failed — prior-day levels unavailable")
                return False
            stop_dist = compute_stop_dist(lv)
            sign = 1.0 if direction == "long" else -1.0
            if entry is None:
                entry = lv["high"] if direction == "long" else lv["low"]
            sl = entry - sign * stop_dist
            tp1 = entry + sign * TP1_FRAC * stop_dist
            tp2 = entry + sign * TP2_FRAC * stop_dist

            # If the broker stop already sits at TP1 the position has passed
            # TP1 (partial close + SL moved to +1R) — adopt the runner stage.
            # The stop PRICE lives on the protective child order, not on the
            # position row (`stopLossId` only), so resolve it from open orders.
            broker_sl = self._protective_stop_price(position_id, positions=positions,
                                                    orders=orders, pos_row=pos)
            tp1_done = broker_sl is not None and abs(broker_sl - tp1) <= 0.15 * stop_dist
            # TP1 also banks a 25% partial close BEFORE the SL move. If the
            # process died in between, the local flags are gone: compare the
            # position's live size with its entry leg's filled size instead of
            # closing ANOTHER 25% after every restart.
            entry_qty = None
            for row in history:
                if str(self._row_value(row, "positionId", "positionID") or "") != str(position_id):
                    continue
                row_side = str(self._row_value(row, "side", "direction") or "").lower()
                row_dir = ("long" if row_side in {"buy", "long"}
                           else "short" if row_side in {"sell", "short"} else None)
                if row_dir != direction:
                    continue          # a close/SL leg, not the entry
                if str(self._row_value(row, "status") or "").lower() != "filled":
                    continue
                try:
                    q = float(self._row_value(row, "filledQty", "qty") or 0.0)
                except (TypeError, ValueError):
                    continue
                if q > 0:
                    entry_qty = max(entry_qty or 0.0, q)
            partial_done = (entry_qty is not None and qty is not None
                            and float(qty) < entry_qty - 1e-9)

            self.levels[pair] = lv
            existing = self.trades.get(pair)
            if existing and existing.get("open") \
                    and str(existing.get("position_id")) != str(position_id):
                # TWIN POSITIONS on one symbol (overlapping bot instances
                # during a restart raced their day orders; two filled).
                # NEVER overwrite the tracked position (single-slot dict would
                # silently hide one of them). Keep the OLDEST — it is the
                # original strategy trade — leave extras to their server-side
                # SL + EOD flatten, and stand down new entries on this symbol.
                ids_old = str(existing.get("position_id"))
                try:
                    ts_new = float(self._row_value(pos, "openDate", "openTime",
                                                   "createdDate") or 0)
                except (TypeError, ValueError):
                    ts_new = 0.0
                self.log.critical(
                    f"🚨 [{pair}] TWIN positions: tracked {ids_old} + newly seen "
                    f"{position_id} — keeping the ORIGINAL ({ids_old}) managed; "
                    f"extra keeps its broker SL till EOD flatten")
                self.tg.send(
                    f"🚨 {pair}: TWO open positions detected after restart\n"
                    f"Managing the original only ({ids_old}). The extra "
                    f"({position_id}) is NOT ours to manage — it keeps its "
                    f"broker SL. Do not redeploy mid-session.")
                self._twins_symbols = set(
                    list(getattr(self, "_twins_symbols", set())) + [pair])
                continue
            self.trades[pair] = {
                "direction": direction,
                "entry": entry,
                "position_id": position_id,
                "stop_dist": stop_dist,
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
                "tp1_done": tp1_done,
                # Runner stage (broker SL already at TP1) OR a smaller live size
                # than the entry leg means the 25% partial close already
                # happened before the restart — mark tp1_closed so management
                # never tries to close another 25%.
                "tp1_closed": bool(tp1_done or partial_done),
                "full_qty": qty,
                "open": True,
            }
            self.filled_directions[pair].add(direction)
            adopted.add(pair)

            # Preserve an existing broker stop; attach one only if missing.
            has_sl = False
            for k in ("stopLossId", "stopLoss", "stopLossPrice", "sl"):
                v = self._row_value(pos, k)
                if v in (None, ""):
                    continue
                if k == "stopLossId":
                    has_sl = True
                    break
                try:
                    if float(v) > 0:
                        has_sl = True
                        break
                except (TypeError, ValueError):
                    pass
            if not has_sl:
                attach_sl = tp1 if tp1_done else sl
                if not self._attach_sl_verified(pair, position_id, attach_sl,
                                                tag="xjn-adopt", tp=tp2,
                                                tp_tol=0.10 * stop_dist):
                    self.log.error(
                        f"[{pair}] SL attach NOT verified during adoption "
                        f"(retried {self.MAX_SL_ATTACH_ATTEMPTS}x) — position "
                        f"{position_id} is UNPROTECTED")
                    self.tg.send(
                        f"🛑 {pair}: SL attach failed during adoption — retrying "
                        f"until a stop is verified")
                    return False

            if previously_tracked.get(pair) != position_id:
                self.log.warning(
                    f"[{pair}] adopted broker position {position_id} ({direction}) "
                    f"entry={entry:.4f} SL={sl:.4f} TP1={tp1:.4f} TP2={tp2:.4f} "
                    f"tp1_done={tp1_done}")
                self.tg.send(
                    f"♻️ {pair} position adopted after restart\n"
                    f"{direction.upper()} @ {entry:.4f} | SL {sl:.4f} | "
                    f"TP1 {tp1:.4f}{' (done)' if tp1_done else ''} | TP2 {tp2:.4f}")

        for order in orders:
            pair = self._match_pair(order)
            if pair is None:
                continue
            oid = str(self._row_value(order, "id", "orderId") or "")
            attached_position = str(self._row_value(order, "positionId", "positionID") or "")
            if attached_position:
                continue   # SL/TP order already attached to a live position
            side = str(self._row_value(order, "side", "direction", "type") or "").lower()
            direction = ("long" if side in {"buy", "long"}
                         else "short" if side in {"sell", "short"} else None)
            if not oid or not direction:
                self.log.error(f"[{pair}] cannot adopt broker order safely")
                return False
            # Classify the resting order into its slot: ORB stops rest AT the
            # opening-range edge; X-J-N stops rest at prior-day levels. In
            # Mask31 an X-J-N order on a pair with an open ORB position (or
            # vice-versa) is NORMAL, so the cancel-beside-open-position rule
            # applies only WITHIN the same slot.
            stop_price = None
            for k in ("stopPrice", "price"):
                v = self._row_value(order, k)
                if v in (None, ""):
                    continue
                try:
                    val = float(v)
                except (TypeError, ValueError):
                    continue
                if not (math.isfinite(val) and val > 0):
                    continue   # a '0' stopPrice must not mask the real price
                stop_price = val
                break
            if self._slot_for(pair, direction, stop_price) == "orb":
                self.orb_pending_orders[pair][direction] = oid
                if self.orb_levels.get(pair) is None:
                    self.orb_levels[pair] = self._orb_levels_for_adoption(pair)
                self.log.warning(f"[{pair}] adopted pending ORB {direction} order {oid}")
                continue
            if pair in adopted:
                # An open X-J-N position must not keep a resting X-J-N entry.
                if oid and not self.client.cancel_order(oid):
                    self.log.error(f"[{pair}] could not cancel entry beside open position {oid}")
                    return False
                continue
            self.pending_orders[pair][direction] = oid
            if self.levels.get(pair) is None:
                self.levels[pair] = self._levels_for_recovery(pair)
                if not self.levels[pair]:
                    self.log.error(f"[{pair}] cannot adopt order: prior-day levels unavailable")
                    return False
            self.log.warning(f"[{pair}] adopted pending {direction} order {oid}")

        # If the broker already has a coherent current-day setup, retain it and
        # mark the day configured.  This makes restart reconciliation idempotent:
        # startup must not cancel and recreate valid orders.  A pair with an open
        # position is never considered to have an entry order to preserve.
        #
        # PER-PAIR evidence (2026-09-15): one pair's resting order used to latch
        # the WHOLE day, so a restart that adopted a partial setup froze the
        # other pairs out for the rest of the day (nothing happened until the
        # next redeploy wiped the state). A pair counts as configured when it
        # has a resting entry order, an open position, or any entry order row in
        # today's broker history (placed, then filled/cancelled).
        today_start = broker_day_start_utc()

        def _row_created(row) -> Optional[datetime]:
            try:
                n = float(self._row_value(row, "createdDate", "lastModified") or 0)
            except (TypeError, ValueError):
                return None
            if n > 1e11:
                n /= 1000.0
            try:
                return datetime.fromtimestamp(n, timezone.utc).replace(tzinfo=None)
            except (OverflowError, OSError, ValueError):
                return None

        pairs_in_history = set()
        for row in history:
            pair = self._match_pair(row)
            if pair is None:
                continue
            ts = _row_created(row)
            if ts is not None and ts >= today_start:
                pairs_in_history.add(pair)
        covered = set()
        for p in self.combo:
            if (self.pending_orders[p]["long"] or self.pending_orders[p]["short"]
                    or (self.trades.get(p) or {}).get("open")
                    or p in pairs_in_history):
                covered.add(p)
        # Mask31 Winner 2%: once the day's setup budget is spent the pairs the
        # rollover never touched are stood down by design — do NOT report them
        # as an incomplete day (that would re-run the rollover every restart).
        cap_spent = self._day_setup_budget_spent()
        incomplete = [p for p in self.combo
                      if p not in covered and slot_enabled("xjn", p)
                      and not cap_spent]
        if (self._broker_day() == self.day_levels_computed
                or (covered and not incomplete)):
            self.day_levels_computed = self._broker_day()
        else:
            self.log.warning(
                f"Day setup incomplete after restart — missing X-J-N entry "
                f"orders/fills: {', '.join(incomplete) or 'none'} "
                f"(the day rollover completes them, bounded by the entry cutoff)")
        adopted_pending = sum(
            1 for p in self.combo for d in ("long", "short")
            if self.pending_orders[p][d]
        )
        adopted_pending_orb = sum(
            1 for p in ORB_PAIRS for d in ("long", "short")
            if self.orb_pending_orders[p][d]
        )
        # ORB has a separate UTC-day setup marker — PER PAIR.  Without setting
        # it, a Railway restart adopts resting ORB orders and then immediately
        # runs _orb_day_setup() as though none existed, creating a second set.
        # But latching BOTH pairs from ONE pair's evidence silently disabled the
        # other pair's ORB for the whole day (live 2026-09-15: XAUUSD's adopted
        # ORB position suppressed USDJPY's ORB stops until a redeploy wiped the
        # state). Latch only the pairs the broker actually proves configured.
        orb_latched = []
        for p in ORB_PAIRS:
            if (self.orb_pending_orders[p]["long"] or self.orb_pending_orders[p]["short"]
                    or (self.orb_trades.get(p) or {}).get("open")):
                self.orb_day_computed[p] = utc_now().date()
                orb_latched.append(p)
        if orb_latched:
            self.log.info(
                f"Restart adopted active ORB state ({', '.join(orb_latched)}) — "
                f"preserving today's ORB setup")
        self.log.info(
            f"Broker reconciliation complete | X-J-N positions={len(self.trades)} "
            f"ORB positions={len(self.orb_trades)} pending="
            f"{adopted_pending} orb_pending={adopted_pending_orb}")
        self._save_state()
        return True

    # ── Day cycle ──
    def _broker_day(self) -> date:
        return self.guard.get_server_date()

    def _day_rollover(self, balance) -> bool:
        """On a new broker day: compute prior-day levels, place stop orders.

        A failed cleanup is fail-closed: no entries are placed. Retry with a
        bounded backoff rather than issuing cancellation requests every loop.
        """
        setup_day = self._broker_day()
        if self.day_levels_computed == setup_day:
            return False
        now = time.time()
        if self._rollover_retry_day != setup_day:
            self._rollover_retry_day = setup_day
            self._rollover_next_retry_at = 0.0
            self._rollover_failure_notified_day = None
        if now < self._rollover_next_retry_at:
            return False
        self.log.info(f"── New trading day {setup_day} — setting up ──")
        # Clear yesterday's per-day state only after deciding this is a real
        # new day. Existing broker positions are protected and remain managed.
        self.filled_directions = {p: set() for p in self.combo}
        self._twins_symbols = set()   # audit re-marks same-symbol twins within the loop
        for p in self.combo:
            if not (self.trades.get(p) or {}).get("open"):
                self.trades.pop(p, None)
        # Cancel any stale orders from before.  If cancellation/query failed,
        # do not place a second set on top of broker orders.
        broker_orders = self.client.get_open_orders()
        def retry_later(message: str, telegram_message: str):
            # Retry at most every five minutes while retaining fail-closed
            # behavior. Notify Telegram once per broker day for this failure.
            self._rollover_next_retry_at = time.time() + 300.0
            self.log.error(message)
            if self._rollover_failure_notified_day != setup_day:
                self.tg.send(telegram_message)
                self._rollover_failure_notified_day = setup_day

        if broker_orders is None:
            retry_later("Cannot verify stale-order cancellation — skipping day setup",
                        "⚠️ Day setup skipped: broker orders unavailable")
            return False
        # ENTRIES ONLY. TradeLocker stores a position's stop-loss as a child
        # order carrying its `positionId`; the old blanket cancel_all_orders
        # here DELETED the live stop of every open position (live 2026-09-15
        # 05:28: the open USDJPY long's stop at 154.123 was cancelled by a
        # restart-triggered rollover). ORB entry orders are another slot's
        # orders — their own cutoff retires them.
        keep_orb = {oid for p in ORB_PAIRS for oid in self.orb_pending_orders[p].values()
                    if oid}
        if not self.client.cancel_entry_orders(self.combo, keep_ids=keep_orb):
            retry_later("One or more stale X-J-N entry orders could not be cancelled",
                        "⚠️ Day setup skipped: stale-order cancellation failed")
            return False
        remaining = self.client.get_open_orders()
        if remaining is None:
            retry_later("Cannot verify stale-order cancellation — skipping day setup",
                        "⚠️ Day setup skipped: order cancellation not verified")
            return False
        stale = [o for o in remaining
                 if self._match_pair(o) is not None
                 and not self._row_value(o, "positionId", "positionID")
                 and str(self._row_value(o, "id", "orderId") or "") not in keep_orb]
        if stale:
            retry_later("Stale X-J-N broker entry orders remain — skipping day setup",
                        "⚠️ Day setup skipped: stale broker orders remain")
            return False
        # Compute levels + place orders. Pairs deliberately stood down today are
        # recorded so a restart-adopted partial day never "repairs" them back
        # into trading (see _repair_missing_day_orders).
        self._day_setup_skipped = {p: d for p, d in self._day_setup_skipped.items()
                                  if d == setup_day}
        for p in self.combo:
            if not slot_enabled("xjn", p):
                # Do not delete/adopt existing risk here; disabled means no
                # *new* X-J-N entries. Reconciliation and management still
                # cover any position/order created before the toggle changed.
                self.pending_orders[p] = {"long": "", "short": ""}
                self._day_setup_skipped[p] = setup_day
                self.log.info(f"[{p}] X-J-N slot disabled — no new entries today")
                continue
            # skip-after-2-losses (per pair, HONEST): stand this pair down for
            # the day after 2 consecutive losing trades, then reset the streak.
            if self.loss_streak.get(p, 0) >= 2:
                self.loss_streak[p] = 0
                self._day_setup_skipped[p] = setup_day
                self.log.info(f"[{p}] skip-2: 2 consecutive losses — standing down today")
                self.tg.send(f"⏭️ {p} skip-2: stood down today after 2 losses")
                continue
            df = self.client.get_candles_ml(p, 5, 2000)   # ≥2 full broker days (API caps history length)
            lv = prior_day_levels(df, BROKER_TZ, utc_now())
            self.levels[p] = lv
            if lv is None:
                self.log.warning(f"[{p}] no prior-day levels — skipping day setup")
                self._day_setup_skipped[p] = setup_day
                continue
            # Never place a new entry while this pair has an open broker/local
            # position. Reconciliation adopts this position before rollover.
            if (self.trades.get(p) or {}).get("open"):
                self.pending_orders[p] = {"long": "", "short": ""}
                self._day_setup_skipped[p] = setup_day
                self.log.info(f"[{p}] open position exists — no new entry orders")
                continue
            if p in getattr(self, "_twins_symbols", set()):
                self.pending_orders[p] = {"long": "", "short": ""}
                self._day_setup_skipped[p] = setup_day
                self.log.warning(f"[{p}] twin-position stand-down — no new entries today")
                continue
            self._place_day_orders(p, lv, balance)
        self.day_levels_computed = setup_day
        self._rollover_next_retry_at = 0.0
        self._rollover_failure_notified_day = None
        self._save_state()
        return True

    def _repair_missing_day_orders(self, balance) -> bool:
        """Complete a day whose setup a restart adopted only PARTIALLY.

        Reconcile latches the day only when every enabled pair shows broker
        evidence (resting entry, open position, or an entry row in today's
        history). A restart in the middle of a rollover used to leave the pairs
        that never got orders frozen for the rest of the day — nothing happened
        until the next redeploy wiped the state, which is exactly the "it only
        trades after a redeploy" report (live 2026-09-15: the XAUUSD/NAS100
        stops appeared at 05:28, hours after the 21:00 rollover, only because a
        redeploy re-ran the whole setup).

        Bounded and fail-safe: only pairs with NO entry order, NO open trade and
        NO fill today; never after the 16:30-ET entry cutoff; at most one
        attempt per pair per 5 minutes; never a pair the rollover deliberately
        stood down. `_place_day_orders` itself refuses to add stops beside
        untracked orders and never re-arms a side whose level already broke.
        """
        self._ensure_orb_bookkeeping()
        setup_day = self._broker_day()
        if self.day_levels_computed != setup_day:
            return False
        if utc_now() >= entry_cutoff_deadline():
            return False
        if getattr(self, "_goat_guard_block", False):
            return False
        repaired = []
        now_t = time.time()
        for p in self.combo:
            if not slot_enabled("xjn", p):
                continue
            if self._day_setup_skipped.get(p) == setup_day:
                continue
            if now_t < self._repair_next_at.get(p, 0.0):
                continue
            if p in getattr(self, "_twins_symbols", set()):
                continue
            if (self.trades.get(p) or {}).get("open") or self.filled_directions.get(p):
                continue
            if any(self.pending_orders[p].values()):
                continue
            lv = self.levels.get(p) or self._levels_for_recovery(p)
            self.levels[p] = lv
            self._repair_next_at[p] = now_t + 300.0
            if not lv or lv.get("range", 0) <= 0:
                self.log.warning(f"[{p}] day-setup repair skipped: prior-day levels unavailable")
                continue
            self.log.warning(f"[{p}] no entry orders for today after a restart — repairing setup")
            self._place_day_orders(p, lv, balance)
            repaired.append(p)
        if repaired:
            self.tg.send(f"🛠 Day-setup repair after restart: {', '.join(repaired)}")
            self._save_state()
        return bool(repaired)

    def _place_day_orders(self, pair, lv, balance):
        if getattr(self, "_goat_guard_block", False):
            self.log.warning(f"[{pair}] Goat Guard block — no new X-J-N entries")
            return
        stop_dist = compute_stop_dist(lv)
        if stop_dist <= 0:
            return
        # Twin-defense pre-check: refuse to add OUR entry stops if untracked
        # X-J-N entry orders already rest on this symbol (an overlapping bot
        # instance placed them). Two resting sets ⇒ two fills ⇒ twins.
        #
        # The ORB slot's resting entries are OURS as well: Mask31 deliberately
        # runs BOTH slots on XAUUSD/USDJPY. Live 2026-09-15 15:03 — a restart's
        # X-J-N repair pass treated the adopted USDJPY ORB short stop
        # (…9159344 @154.399) as a foreign X-J-N entry and SWEPT it, cancelling
        # a valid, unspent ORB side. Count the ORB slot's own orders as owned,
        # exactly as _place_orb_orders already counts the X-J-N ones.
        owned = {oid for p in self.combo for oid in self.pending_orders[p].values()
                 if oid}
        owned |= {oid for p in ORB_PAIRS
                  for oid in self.orb_pending_orders[p].values() if oid}
        broker_orders = self.client.get_open_orders()
        if broker_orders:
            foreign = [
                o for o in broker_orders
                if self._match_pair(o) == pair
                and not self._row_value(o, "positionId", "positionID")
                and str(self._row_value(o, "id", "orderId") or "") not in owned
            ]
            if foreign:
                self.log.error(
                    f"[{pair}] day setup ABORTED: {len(foreign)} untracked entry "
                    f"order(s) already on this symbol — refusing to add more "
                    f"(twin defense). Sweeping them first.")
                self.tg.send(f"🧹 {pair}: skipped day setup — untracked entry "
                             f"orders present; cancelling them instead")
                for o in foreign:
                    oid = str(self._row_value(o, "id", "orderId") or "")
                    if oid:
                        ok2 = self.client.cancel_order(oid)
                        if not ok2:
                            self.log.warning(f"[{pair}] sweep cancel {oid} "
                                             "failed")
                return
        lots = compute_lot_size(pair, stop_dist, balance)
        if lots <= 0:
            self.log.warning(f"[{pair}] lot size 0 — skipping orders")
            return
        if not self._margin_ok(pair, lots, balance):
            self.log.warning(f"[{pair}] aggregate margin guard: {lots} lots ALONGSIDE "
                             f"the legs already committed would exceed the "
                             f"{MARGIN_BUDGET_FRAC:.0%} margin budget — skipping orders")
            self.tg.send(f"⚠️ {pair} margin guard blocked {lots} lots "
                         f"(would over-commit the book)")
            return
        # 25%-TP1 representability guard (§79): the exit closes 25% at TP1 and
        # runs 75% to TP2. If the broker volume step cannot represent that 25%
        # slice (quarter < 1 step, e.g. lots < 0.04 on a 0.01 step), SKIP the
        # entry rather than open a position whose exit structure would silently
        # differ from the validated strategy (never over-close at TP1).
        _q_step = VOLUME_STEP.get(pair, 0.01)
        _q_slice = math.floor(lots * TP1_CLOSE_FRAC / _q_step + 1e-9) * _q_step
        if _q_slice < MIN_VOLUME.get(pair, 0.01) - 1e-9 or lots - _q_slice < MIN_VOLUME.get(pair, 0.01) - 1e-9:
            self.log.warning(
                f"[{pair}] 25%-TP1 guard: {lots} lots cannot represent the 25% "
                f"TP1 slice at step {_q_step} — skipping entry (fail-closed)")
            self.tg.send(f"⚠️ {pair}: X-J-N entry skipped — 25% TP1 slice "
                         f"unrepresentable at {lots} lots")
            # 2026-09-29: this guard is DETERMINISTIC for the day whenever even
            # the risk-on band cannot fit the leg (lots depend only on the stop
            # distance and the balance band, and the risk table is capped at
            # 1.0x). Without latching, the 300 s `_repair_missing_day_orders`
            # pass retried XAUUSD all day and spammed the log/Telegram with an
            # "X-J-N entry skipped" + "Day-setup repair after restart" loop
            # (live 2026-09-29: ~360 messages and ~540 broker calls a day for a
            # decision that was final at the rollover). Every OTHER stand-down
            # reason in this file already latches `_day_setup_skipped` (slot
            # disabled, skip-2, no prior-day levels, open position, twins, day
            # cap) — this was the one case left out. Stand the pair down when NO
            # band could ever represent it; leave it UNLATCHED when a recovering
            # balance could, so the repair pass can still pick the leg up.
            _lots_best = compute_lot_size(
                pair, stop_dist, max(balance, CHALLENGE_INITIAL_BALANCE))
            _slice_best = math.floor(
                _lots_best * TP1_CLOSE_FRAC / _q_step + 1e-9) * _q_step
            if (_slice_best < MIN_VOLUME.get(pair, 0.01) - 1e-9
                    or _lots_best - _slice_best
                    < MIN_VOLUME.get(pair, 0.01) - 1e-9):
                self._day_setup_skipped[pair] = self._broker_day()
                self.log.warning(
                    f"[{pair}] 25%-TP1 guard: {_lots_best} lots is the most ANY "
                    f"band can size — stood down for the day (no retry)")
            return
        # ONE fill per side per day (the backtest's MAX_TRADES_PER_DAY=1). A
        # side whose level has already been traded through since the broker-day
        # start is SPENT: placing its stop now parks it behind the market, so
        # the broker fills it instantly at a price the strategy never validated
        # (live 2026-09-14 18:19: new-day stops placed mid-session filled at
        # 154.377 / 4294.21 instead of 153.871 / 4326.09). Never re-arm a spent
        # side; report it instead.
        try:
            _df = self.client.get_candles_ml(pair, 5, 2000)
        except Exception:
            _df = None
        breaks = session_level_breaks(_df, lv)
        sides = [d for d in ("long", "short") if not breaks.get(d)]
        if breaks.get("long") or breaks.get("short"):
            self.log.warning(
                f"[{pair}] level(s) already traded through this session "
                f"(long={bool(breaks.get('long'))} short={bool(breaks.get('short'))}) "
                f"— spent side(s) not re-armed; placing {sides or 'nothing'}")
            if not sides:
                self.tg.send(f"⏭️ {pair}: today's levels already broken — no "
                             f"late entry placed")
                return
        # Mask31 Winner 2%: admit at most DAY_SETUP_CAP setups per broker day,
        # in the funding engine's admission order. Once the day is full this
        # pair is stood down (matching the strategy, which simply never admits
        # it) — record it so a restart's repair pass does not try again.
        if not self._day_setup_cap_ok(pair, "xjn", balance):
            self._day_setup_skipped[pair] = self._broker_day()
            return
        # §118 concurrent-open cap (restored 2026-09-29). A blocked pair is
        # stood down for the day exactly like a day-cap block, so the 5-minute
        # repair pass neither retries it nor re-alerts.
        if not self._open_trade_cap_ok(pair, "xjn", balance):
            self._day_setup_skipped[pair] = self._broker_day()
            return
        # BUY STOP at prior high, SELL STOP at prior low. SL/TP are attached
        # AFTER the fill (fill price unknown until then) — see _arm_position.
        ok_l = ok_s = None
        id_l = id_s = ""
        if "long" in sides:
            ok_l, id_l = self.client.place_stop_order(pair, "buy", lots, lv["high"])
            self.pending_orders[pair]["long"]  = id_l if ok_l else ""
        if "short" in sides:
            ok_s, id_s = self.client.place_stop_order(pair, "sell", lots, lv["low"])
            self.pending_orders[pair]["short"] = id_s if ok_s else ""
        if ok_l or ok_s:
            self._mark_setup_admitted(pair, "xjn")
        parts = []
        if "long" in sides:
            parts.append(f"BUY STOP @ {lv['high']:.2f} "
                         f"{'ok' if ok_l else 'FAILED: ' + str(id_l)}")
        if "short" in sides:
            parts.append(f"SELL STOP @ {lv['low']:.2f} "
                         f"{'ok' if ok_s else 'FAILED: ' + str(id_s)}")
        placed_txt = " | ".join(parts)
        self.log.info(
            f"[{pair}] prior day {lv['day']}: H={lv['high']:.2f} L={lv['low']:.2f} "
            f"range={lv['range']:.2f} stop_dist={stop_dist:.2f} lots={lots} "
            f"| {placed_txt}")
        self.tg.send(
            f"🛎 {pair} orders placed\n"
            f"Prior day H {lv['high']:.2f} / L {lv['low']:.2f} | range {lv['range']:.2f}\n"
            f"{placed_txt} | lots {lots}")

    # ────────────────────────────── ORB leg (Mask31) ──────────────────────
    # The opening-range breakout runs on a DIFFERENT clock than the X-J-N
    # prior-day Donchian: the range locks only after the UTC day's first 24
    # M5 bars (~02:00 UTC), so ORB orders are placed LATER in the day, once
    # the range is known — NOT at broker-day rollover. Same causal rules as
    # the validated backtest (orb_xjn.py gen_daily_orb + B.gen_trade): range
    # = first 24 M5 bars of the UTC day, stop = 1.0×range, single TP at 2R,
    # stop-first exits, max ORB_MAX_TRADES fills/day/pair, entries only after
    # the range locks and before the 16:30-ET cutoff, EOD flatten. The ORB
    # slot is INDEPENDENT of the X-J-N slot (both can be open on one pair),
    # so management, fills and the twin audit treat them separately.

    def _compute_orb_levels(self, pair) -> Optional[Dict]:
        """Current UTC day's opening range (None until the range is locked)."""
        if pair not in ORB_PAIRS:
            return None
        df = self.client.get_candles_ml(pair, 5, 2000)
        return orb_range_today(df, utc_now())

    def _place_orb_orders(self, pair, lv, balance, sides=("long", "short")):
        """Place the ORB BUY/SELL stops once the opening range is locked.

        Mirrors _place_day_orders but for the ORB slot: twin-defense pre-check
        scoped to ORB entry orders only (never touches X-J-N orders), margin
        guard, and ORB-sized lots (risk × ORB_RISK_MULT).

        `sides` restricts placement to the range edges that have NOT already
        been traded through today (one entry per side per day, exactly like the
        validated generator's `used` dict) — a restarted bot must not re-arm a
        side that already fired."""
        if getattr(self, "_goat_guard_block", False):
            self.log.warning(f"[{pair}] Goat Guard block — no new ORB entries")
            return
        sides = tuple(s for s in sides if s in ("long", "short"))
        if not sides:
            return
        if utc_now() >= entry_cutoff_deadline():
            self.log.info(f"[{pair}] ORB entry cutoff (16:30 ET) passed — no ORB orders")
            return
        stop_dist = compute_orb_stop_dist(lv)
        if stop_dist <= 0:
            return
        # Twin-defense pre-check scoped to ORB orders: refuse to add our ORB
        # stops if untracked ORB entry orders already rest on this symbol
        # (overlapping instance raced us). X-J-N orders are foreign-but-fine.
        owned = {oid for p in ORB_PAIRS for oid in self.orb_pending_orders[p].values()
                 if oid}
        # X-J-N and ORB deliberately coexist on XAUUSD/USDJPY.  The X-J-N
        # entries placed earlier in this same rollover are therefore owned
        # orders too, not ORB twins or sweep targets.
        owned |= {oid for p in self.combo for oid in self.pending_orders[p].values()
                  if oid}
        broker_orders = self.client.get_open_orders()
        if broker_orders:
            foreign = [
                o for o in broker_orders
                if self._match_pair(o) == pair
                and not self._row_value(o, "positionId", "positionID")
                and str(self._row_value(o, "id", "orderId") or "") not in owned
            ]
            if foreign:
                self.log.error(
                    f"[{pair}] ORB setup ABORTED: {len(foreign)} untracked entry "
                    f"order(s) on this symbol — refusing to add more (twin "
                    f"defense). Sweeping them first.")
                for o in foreign:
                    oid = str(self._row_value(o, "id", "orderId") or "")
                    if oid:
                        ok2 = self.client.cancel_order(oid)
                        if not ok2:
                            self.log.warning(f"[{pair}] ORB sweep cancel {oid} "
                                             "failed")
                return
        lots = compute_orb_lot_size(pair, stop_dist, balance)
        if lots <= 0:
            self.log.warning(f"[{pair}] ORB lot size 0 — skipping orders")
            return
        if not self._day_setup_cap_ok(pair, "orb", balance):
            return "cap"
        # §118 concurrent-open cap (restored 2026-09-29) — same treatment as the
        # day cap: the ORB setup is dropped for the day rather than retried
        # (and re-alerted) on every 3-s loop.
        if not self._open_trade_cap_ok(pair, "orb", balance):
            return "open_cap"
        if not self._margin_ok(pair, lots, balance, slot="orb"):
            self.log.warning(f"[{pair}] ORB aggregate margin guard: {lots} lots "
                             f"ALONGSIDE the legs already committed would exceed "
                             f"the {MARGIN_BUDGET_FRAC:.0%} margin budget — skipping")
            self.tg.send(f"⚠️ {pair} ORB margin guard blocked {lots} lots "
                         f"(would over-commit the book)")
            return
        ok_l = ok_s = None
        id_l = id_s = ""
        if "long" in sides:
            ok_l, id_l = self.client.place_stop_order(pair, "buy", lots, lv["high"])
            self.orb_pending_orders[pair]["long"]  = id_l if ok_l else ""
        if "short" in sides:
            ok_s, id_s = self.client.place_stop_order(pair, "sell", lots, lv["low"])
            self.orb_pending_orders[pair]["short"] = id_s if ok_s else ""
        if ok_l or ok_s:
            self._mark_setup_admitted(pair, "orb")
        parts = []
        if "long" in sides:
            parts.append(f"BUY STOP @ {lv['high']:.2f} "
                         f"{'ok' if ok_l else 'FAILED: ' + str(id_l)}")
        if "short" in sides:
            parts.append(f"SELL STOP @ {lv['low']:.2f} "
                         f"{'ok' if ok_s else 'FAILED: ' + str(id_s)}")
        placed_txt = " | ".join(parts)
        self.log.info(
            f"[{pair}] ORB range {lv['day']}: H={lv['high']:.2f} L={lv['low']:.2f} "
            f"range={lv['range']:.2f} stop_dist={stop_dist:.2f} lots={lots} "
            f"| {placed_txt}")
        self.tg.send(
            f"🛎 {pair} ORB orders placed\n"
            f"Range H {lv['high']:.2f} / L {lv['low']:.2f} | width {lv['range']:.2f}\n"
            f"{placed_txt} | lots {lots}")
        return "placed"

    def _orb_day_setup(self, balance) -> bool:
        """Per PAIR and per SIDE: once the opening range locks (~02:00 UTC),
        place only the range edges that have not already been traded through
        today. Returns True when a pair was newly configured.

        The latch is per pair. It used to be ONE shared UTC-day flag, so a
        restart that adopted one pair's ORB position froze the OTHER pair's ORB
        for the rest of the day (live 2026-09-15: USDJPY never received its ORB
        stops until a redeploy wiped the state — that redeploy then re-armed the
        XAUUSD side that had already fired and lost).
        """
        today_utc = utc_now().date()
        self._ensure_orb_bookkeeping()
        ran = False
        cutoff_passed = utc_now() >= entry_cutoff_deadline()
        for p in ORB_PAIRS:
            # A new UTC day clears THIS pair's ORB bookkeeping; each pair keeps
            # its own latch so one pair's evidence never suppresses another's.
            if self.orb_day_computed.get(p) not in (None, today_utc):
                self.orb_day_computed[p] = None
                self.orb_filled_directions[p] = set()
                self._orb_consumed[p] = set()
                if not (self.orb_trades.get(p) or {}).get("open"):
                    self.orb_trades.pop(p, None)
            if self.orb_day_computed.get(p) == today_utc:
                continue
            if not slot_enabled("orb", p):
                self.log.info(f"[{p}] ORB slot disabled — no new entries today")
                self.orb_day_computed[p] = today_utc
                continue
            if self.loss_streak.get(p, 0) >= 2:
                self.log.info(f"[{p}] ORB skip-2: 2 consecutive losses — no ORB today")
                self.orb_day_computed[p] = today_utc
                continue
            if (self.orb_trades.get(p) or {}).get("open"):
                self.log.info(f"[{p}] ORB position open — no new ORB orders today")
                self.orb_day_computed[p] = today_utc
                continue
            if p in getattr(self, "_orb_twins_symbols", set()):
                self.log.warning(f"[{p}] ORB twin stand-down — no ORB entries today")
                self.orb_day_computed[p] = today_utc
                continue
            lv = self._compute_orb_levels(p)
            self.orb_levels[p] = lv
            if lv is None:
                # Do NOT latch before the range exists: the old eager latch
                # silently disabled ORB for a whole day whenever Railway started
                # (or restarted) before the opening range was ready.
                self.log.debug(f"[{p}] ORB range not locked yet — will retry next loop")
                continue
            # ONE entry per SIDE per day: orb_xjn.gen_daily_orb marks a side
            # `used` at its first break and never re-arms it. A side that has
            # already traded through its edge consumes its signal — placing the
            # stop now would sit behind the market and fill instantly at a price
            # the strategy never validated.
            self._orb_consumed[p] |= {d for d in ("long", "short") if lv.get("broke_" + d)}
            resting = [d for d in ("long", "short") if self.orb_pending_orders[p][d]]
            sides = [d for d in ("long", "short")
                     if not self.orb_pending_orders[p][d]
                     and d not in self.orb_filled_directions[p]
                     and d not in self._orb_consumed[p]]
            if not sides:
                self.log.info(
                    f"[{p}] ORB nothing left to place today | resting={resting} "
                    f"filled={sorted(self.orb_filled_directions[p])} "
                    f"already-broken={sorted(self._orb_consumed[p])}")
                self.orb_day_computed[p] = today_utc
                continue
            if cutoff_passed:
                self.log.info(f"[{p}] ORB entry cutoff (16:30 ET) passed — no ORB orders")
                continue
            ran = True
            result = self._place_orb_orders(p, lv, balance, sides=tuple(sides))
            if result in ("cap", "open_cap"):
                # The day's setup budget is spent ("cap") or MAX_OPEN_TRADES is
                # already reached ("open_cap") — latch the pair so it does not
                # retry (and re-alert) every loop.
                self.orb_day_computed[p] = today_utc
            elif all(self.orb_pending_orders[p][d] for d in sides):
                self.orb_day_computed[p] = today_utc
            else:
                self.log.warning(f"[{p}] ORB placement incomplete — will retry next loop")
        self._save_state()
        return ran

    def _sync_orb_fills_and_arm(self, balance):
        """Detect ORB stop fills → arm the single-TP-2R trade (stop-first)."""
        orders = self.client.get_orders_history(limit=30) or []
        for p in ORB_PAIRS:
            if self.orb_pending_orders[p]["long"] == "" and self.orb_pending_orders[p]["short"] == "":
                continue
            for o in orders:
                oid = str(o.get("id") or o.get("orderId") or "")
                side = str(o.get("side", "")).lower()
                status = str(o.get("status", "")).lower()
                if side not in ("buy", "sell"):
                    continue
                want = "long" if side == "buy" else "short"
                if oid != self.orb_pending_orders[p].get(want):
                    continue
                if status == "filled":
                    self.orb_pending_orders[p][want] = ""   # consumed
                    if want in self.orb_filled_directions[p]:
                        continue
                    self.orb_filled_directions[p].add(want)
                    position_id = str(o.get("positionId") or o.get("positionid") or "")
                    avg = o.get("avgPrice")
                    try:
                        entry = float(avg)
                    except (TypeError, ValueError):
                        entry = None
                    self._close_opposite_slot_position(p, want, incoming_slot="orb")
                    self._arm_orb_position(p, want, entry, position_id, balance)
                    # max ORB fills/day/pair: cancel the opposite resting ORB
                    # stop if we've hit the cap (the backtest's mx3 — for the
                    # single-fill day the opposite side is cancelled like X-J-N).
                    opp = "short" if want == "long" else "long"
                    opp_oid = self.orb_pending_orders[p].get(opp)
                    if opp_oid and len(self.orb_filled_directions[p]) >= ORB_MAX_TRADES:
                        self.client.cancel_order(opp_oid)
                        self.orb_pending_orders[p][opp] = ""
                elif status in ("cancelled", "expired", "rejected"):
                    self.orb_pending_orders[p][want] = ""
            self._save_state()

    def _arm_orb_position(self, pair, direction, entry, position_id, balance):
        """An ORB stop filled → attach SL at 1R (entry ∓ 1×range), single TP."""
        cur = self.orb_trades.get(pair) or {}
        if cur.get("open") and str(cur.get("position_id")) == str(position_id or ""):
            return
        lv = self.orb_levels.get(pair)
        if lv is None:
            return
        if entry is None:
            entry = lv["high"] if direction == "long" else lv["low"]
        stop_dist = compute_orb_stop_dist(lv)
        s = 1.0 if direction == "long" else -1.0
        sl0 = entry - s * stop_dist
        tp = entry + s * ORB_TP_R * stop_dist
        self.orb_trades[pair] = {
            "direction":   direction,
            "entry":       entry,
            "position_id": position_id,
            "stop_dist":   stop_dist,
            "sl":          sl0,
            "tp":          tp,
            "full_qty":    None,
            "open":        True,
        }
        armed = self._attach_sl_verified(pair, position_id, sl0, tag="orb",
                                         tp=tp, tp_tol=0.10 * stop_dist)
        self.log.info(
            f"✅ ORB FILLED {direction.upper()} {pair} | entry={entry:.4f} "
            f"SL={sl0:.4f} TP={tp:.4f} | sl_verified={armed}")
        self.tg.send(
            f"✅ {pair} ORB {direction.upper()} filled @ {entry:.4f}\n"
            f"SL {sl0:.4f} | TP {tp:.4f} (single 2R)"
            + ("" if armed else "\n🚨 STOP NOT VERIFIED — retrying every loop"))

    def _manage_orb_trades(self, balance):
        """Per-bar ORB management: single TP at 2R, EOD flatten, external close."""
        now = utc_now()
        for p in ORB_PAIRS:
            t = self.orb_trades.get(p)
            if not t or not t.get("open"):
                continue
            positions = self.client.get_open_positions()
            if positions is None:
                self.log.warning(f"[{p}] ORB open-positions query failed — keeping open")
                continue
            pos = None
            if t.get("position_id"):
                for _pos in positions:
                    if str(_pos.get("id") or _pos.get("positionId") or "") == str(t["position_id"]):
                        pos = _pos
                        break
            if pos is None:
                won = self._classify_external_close(p, t)
                if won is None:
                    won = False
                    self.log.warning(f"[{p}] ORB position closed by broker — close reason "
                                     f"unreadable, assumed SL (LOSS)")
                t["open"] = False
                self._record_orb_close(p, won)
                self._save_state()
                expl = "take-profit" if won else "stop-loss"
                self.tg.send(f"{'🏁' if won else '❌'} {p} ORB closed by broker\n"
                             f"Reason: {expl} | ORB streak={self.loss_streak.get(p, 0)}")
                continue
            qty = t.get("full_qty")
            if qty is None:
                try:
                    qty = float(pos.get("qty"))
                except (TypeError, ValueError):
                    qty = 0.0
                t["full_qty"] = qty
            bid, ask = self.client.get_quote(p) or (None, None)
            if bid is None or ask is None:
                continue
            price = ask if t["direction"] == "long" else bid
            s = 1.0 if t["direction"] == "long" else -1.0
            tp = t.get("tp")
            if tp is None:
                continue
            # Single TP at 2R (stop-first exits are server-side SL + bot TP)
            if (s > 0 and price >= tp) or (s < 0 and price <= tp):
                ok, msg = self.client.close_position(t["position_id"])
                if ok:
                    self.log.info(f"🏁 {p} ORB TP @ {tp:.4f} — closed")
                    self.tg.send(f"🏁 {p} ORB TP @ {tp:.4f} — closed")
                    t["open"] = False
                    self._record_orb_close(p, True)
                    self._save_state()
                continue
            # EOD flatten (last bar of the broker day)
            if now.hour == 20 and now.minute >= 55:
                ok, msg = self.client.close_position(t["position_id"])
                if ok:
                    won = (price - t["entry"]) * s > 0
                    self.log.info(f"🌙 {p} ORB EOD flatten — closed at {price:.4f} "
                                  f"({'WIN' if won else 'LOSS'})")
                    self.tg.send(f"🌙 {p} ORB EOD flatten")
                    t["open"] = False
                    self._record_orb_close(p, won)
                    self._save_state()
                continue

    def _record_orb_close(self, pair, won):
        """ORB closes feed the SAME per-pair loss streak as X-J-N (per-pair
        skip-2 spans both slots on a pair, matching skip_after_2_per_pair on
        the merged stream)."""
        if won:
            self.loss_streak[pair] = 0
        else:
            self.loss_streak[pair] = self.loss_streak.get(pair, 0) + 1
        self.log.info(f"[{pair}] ORB trade closed — {'WIN' if won else 'LOSS'} | "
                      f"loss streak={self.loss_streak[pair]}")

    def _enforce_orb_cutoff(self):
        """Delete UNFILLED ORB entry stops past the 16:30-ET cutoff (same
        deadline as the X-J-N entry cutoff — the backtest's eligible window
        ends at 16:30 ET for BOTH strategies)."""
        if utc_now() < entry_cutoff_deadline():
            return
        cancelled = []
        for p in ORB_PAIRS:
            for d in ("long", "short"):
                oid = self.orb_pending_orders[p][d]
                if not oid:
                    continue
                ok = self.client.cancel_order(oid)
                if ok:
                    self.orb_pending_orders[p][d] = ""
                    cancelled.append(f"{p} ORB {d}")
        if cancelled:
            self.log.info(f"⏰ ORB entry cutoff (≈ 16:30 ET) — removed: {', '.join(cancelled)}")
            self.tg.send(f"⏰ ORB 16:30 ET cutoff\nUnfilled ORB stops removed: "
                         f"{', '.join(cancelled)}")

    # ── Trade state machine ──
    def _close_opposite_slot_position(self, pair, incoming_direction, incoming_slot):
        """Resolve a same-pair, opposite-direction X-J-N/ORB collision.

        The two slots historically could coexist by design.  A prop-account
        reversal must not leave two bot-owned positions exposed in opposite
        directions, so the earlier tracked slot is closed as soon as the newer
        fill is observed.  We never infer ownership of or close a manual/
        untracked broker position.
        """
        if incoming_slot not in ("xjn", "orb"):
            return False
        prior_slot = "orb" if incoming_slot == "xjn" else "xjn"
        prior = (self.orb_trades if prior_slot == "orb" else self.trades).get(pair) or {}
        if not prior.get("open") or prior.get("direction") == incoming_direction:
            return False
        pid = str(prior.get("position_id") or "")
        if not pid:
            self.log.error(f"[{pair}] reversal guard cannot close unidentifiable {prior_slot} position")
            return False
        ok, msg = self.client.close_position(pid)
        if not ok:
            self.log.error(f"[{pair}] reversal guard failed to close {prior_slot} {pid}: {msg}")
            self.tg.send(f"🚨 {pair} reversal guard: failed to close prior {prior_slot.upper()} position; new trade remains SL-protected")
            return False
        # A successful close request is preserved as open locally until the
        # broker confirms it disappeared; that keeps reconciliation honest.
        prior["reversal_close_requested"] = True
        self.log.warning(f"🔁 {pair} reversal guard: closing {prior_slot} {prior.get('direction')} {pid} before managing {incoming_slot} {incoming_direction}")
        self.tg.send(f"🔁 {pair} reversal guard\nClosed prior {prior_slot.upper()} {prior.get('direction', '').upper()} position before {incoming_slot.upper()} {incoming_direction.upper()} management.")
        return True

    def _sync_fills_and_arm(self, balance):
        """Detect stop orders that filled; arm SL/TP + state machine for them."""
        orders = self.client.get_orders_history(limit=30) or []
        # map: order id -> row (fresh fills only)
        for p in self.combo:
            if self.pending_orders[p]["long"] == "" and self.pending_orders[p]["short"] == "":
                continue
            for o in orders:
                oid = str(o.get("id") or o.get("orderId") or "")
                side = str(o.get("side", "")).lower()
                status = str(o.get("status", "")).lower()
                if side not in ("buy", "sell"):
                    continue
                want = "long" if side == "buy" else "short"
                if oid != self.pending_orders[p].get(want):
                    continue
                if status == "filled":
                    self.pending_orders[p][want] = ""   # consumed
                    if want in self.filled_directions[p]:
                        continue
                    self.filled_directions[p].add(want)
                    position_id = str(o.get("positionId") or o.get("positionid") or "")
                    avg = o.get("avgPrice")
                    try:
                        entry = float(avg)
                    except (TypeError, ValueError):
                        entry = None
                    self._close_opposite_slot_position(p, want, incoming_slot="xjn")
                    self._arm_position(p, want, entry, position_id, balance)
                    # ONE fill per instrument per day (backtest max_trades=1):
                    # cancel the opposite resting order so it can't also fill.
                    opp = "short" if want == "long" else "long"
                    opp_oid = self.pending_orders[p].get(opp)
                    if opp_oid:
                        self.client.cancel_order(opp_oid)
                        self.pending_orders[p][opp] = ""
                elif status in ("cancelled", "expired", "rejected"):
                    self.pending_orders[p][want] = ""
            self._save_state()

    def _arm_position(self, pair, direction, entry, position_id, balance):
        """A stop order filled → attach SL + store the single-TP trade state."""
        # Arm-once idempotency: never re-arm a position we already track.
        # (Redundant with pending-id clearing + filled_directions, but guards
        # future refactors and any duplicate fill rows for the same position.)
        cur = self.trades.get(pair) or {}
        if cur.get("open") and str(cur.get("position_id")) == str(position_id or ""):
            return
        lv = self.levels.get(pair)
        if lv is None:
            # NEVER silent. A fill with no prior-day levels used to return here
            # with no log, no alert and NO STOP at all, leaving an untracked,
            # naked position on the account — the §136 failure mode, entered
            # straight from _sync_fills_and_arm. Try to recover the levels from
            # candles first; if that fails, say so loudly so a human can act.
            self.log.critical(
                f"🚨 [{pair}] a position FILLED but no prior-day levels are "
                f"available — no stop can be computed for {position_id}. "
                f"Attempting to recover the levels.")
            try:
                lv = self._levels_for_recovery(pair)
            except Exception as e:
                self.log.warning(f"[{pair}] level recovery failed: {e}")
                lv = None
            if lv is not None:
                self.levels[pair] = lv
                self.log.warning(f"[{pair}] prior-day levels RECOVERED from candles")
            else:
                self.log.critical(
                    f"🚨 [{pair}] POSITION {position_id} IS UNPROTECTED — a fill "
                    f"with no levels could not be recovered. SET THE STOP MANUALLY.")
                self.tg.send(
                    f"🚨 {pair} FILLED with no levels — NO STOP ATTACHED\n"
                    f"position {position_id} | entry {entry} | {direction}\n"
                    f"Levels could not be recovered. SET THE STOP MANUALLY NOW.")
                return
        if entry is None:
            # fall back to the stop price (gap fill at open)
            entry = lv["high"] if direction == "long" else lv["low"]
        stop_dist = compute_stop_dist(lv)
        s = 1.0 if direction == "long" else -1.0
        sl0 = entry - s * stop_dist
        tp1 = entry + s * TP1_FRAC * stop_dist
        tp2 = entry + s * TP2_FRAC * stop_dist
        self.trades[pair] = {
            "direction":   direction,
            "entry":       entry,
            "position_id": position_id,
            "stop_dist":   stop_dist,
            "sl":          sl0,
            "tp1":         tp1,
            "tp2":         tp2,
            "tp1_done":    False,
            "tp1_closed":  False,    # §78 two-step TP1: 25% banked ONCE, then SL→TP1
            "full_qty":    None,      # resolved from the live position
            "open":        True,
        }
        # Arm the SL through the VERIFIED attach (works without positionId too —
        # the client looks the position up by symbol if the id is empty). The
        # trade is already stored above, so even a stop the broker refuses still
        # leaves the position under management (TP1/TP2/EOD in _manage_trades)
        # and visible to _ensure_open_trades_protected()'s every-loop repair.
        armed = self._attach_sl_verified(pair, position_id, sl0, tag="xjn",
                                         tp=tp2, tp_tol=0.10 * stop_dist)
        self.log.info(
            f"✅ FILLED {direction.upper()} {pair} | entry={entry:.4f} "
            f"SL={sl0:.4f} TP1={tp1:.4f} TP2={tp2:.4f} | sl_verified={armed}")
        self.tg.send(
            f"✅ {pair} {direction.upper()} filled @ {entry:.4f}\n"
            f"SL {sl0:.4f} | TP1 {tp1:.4f} (close 25%) → SL→TP1 → TP2 {tp2:.4f}"
            + ("" if armed else "\n🚨 STOP NOT VERIFIED — retrying every loop"))

    def _record_close(self, pair, won):
        """Update the per-pair loss streak when a trade closes (skip-2 filter)."""
        if won:
            self.loss_streak[pair] = 0
        else:
            self.loss_streak[pair] = self.loss_streak.get(pair, 0) + 1
        self.log.info(f"[{pair}] trade closed — {'WIN' if won else 'LOSS'} | "
                      f"loss streak={self.loss_streak[pair]}")

    def _classify_external_close(self, pair, t) -> Optional[bool]:
        """Determine, from the broker's order history, whether a position that
        vanished on its own was a WIN (TP hit) or a LOSS (SL hit).

        This replaces the old guess ("tp1_done => WIN else LOSS"). We inspect
        the filled close order on the broker and compare its executed price to
        the entry: an exit past entry for our side is a WIN, an exit past the
        stop is a LOSS. Returns True (WIN) / False (LOSS), or None when the
        history is unavailable/ambiguous (caller keeps local heuristic).
        """
        entry = t.get("entry")
        side = t.get("direction")
        if entry is None or side not in ("long", "short"):
            return None
        try:
            history = self.client.get_orders_history(limit=80) or []
        except Exception:
            return None
        if not history:
            return None
        pos_id = str(t.get("position_id") or "")
        s = 1.0 if side == "long" else -1.0
        matches = []
        for h in history:
            hpos = str(self._row_value(h, "positionId", "positionID", "position_id") or "")
            if not hpos:
                continue
            if pos_id and hpos != pos_id:
                continue
            if not self.client._row_matches_symbol(h, pair):
                continue
            hside = str(self._row_value(h, "side", "positionSide", "direction", "type") or "").lower()
            # Keep order rows that look like a close for our side (sell for a
            # long, buy for a short), or unknown-side protective fills.
            is_close = ((side == "long" and hside in {"sell", "short", "close"})
                        or (side == "short" and hside in {"buy", "long", "close"})
                        or hside in {"stop", "take-profit", "close", ""})
            if not is_close:
                continue
            px = self._row_value(h, "filledPrice", "fillPrice", "price", "execPrice", "avgPrice")
            try:
                fpx = float(px)
            except (TypeError, ValueError):
                fpx = None
            if fpx is None or not (math.isfinite(fpx) and fpx > 0):
                continue
            matches.append(fpx)
        if not matches:
            return None
        # Use the last / most profitable-relevant close fill; for a long a close
        # above entry is a WIN, for a short a close below entry is a WIN.
        fpx = matches[-1]
        return bool((fpx - entry) * s > 0)

    def _manage_trades(self, balance):
        """Per-bar trade management: TP1 (close 25%, SL→TP1), TP2 (runner), EOD."""
        now = utc_now()
        for p in self.combo:
            t = self.trades.get(p)
            if not t or not t.get("open"):
                continue
            positions = self.client.get_open_positions()
            if positions is None:
                # Broker query failed (network/API) — this is NOT proof the
                # trade closed. Refusing to kill a live position on a flaky
                # call beats mis-closing it as a loss; retry next poll.
                self.log.warning(f"[{p}] open-positions query failed — keeping trade open")
                continue
            pos = None
            if t.get("position_id"):
                for _pos in positions:
                    if str(_pos.get("id") or _pos.get("positionId") or "") == str(t["position_id"]):
                        pos = _pos
                        break
            if pos is None:
                # Position genuinely absent from the broker's open list. Find
                # the real reason (TP vs SL) from order history instead of
                # guessing from tp1_done.
                won = self._classify_external_close(p, t)
                if won is None:
                    won = bool(t.get("tp1_done") or False)
                    self.log.warning(f"[{p}] position closed by broker — could not read close "
                                     f"reason from history, fell back to "
                                     f"{'runner stopped at +1R (WIN)' if won else 'original SL (LOSS)'}")
                else:
                    self.log.info(f"[{p}] position closed by broker — "
                                  f"{'WIN (take-profit)' if won else 'LOSS (stop-loss)'} (from history) — trade done")
                t["open"] = False
                self._record_close(p, won)
                self._save_state()
                # Notify: broker-side SL executes WITHOUT this bot (e.g. the
                # TP1-stop on the runner) — previously silent, looked broken.
                stage = " (runner)" if t.get("tp1_done") else ""
                expl = ("stopped at SL→TP1 ⇒ full trade ≈ +1R" if won and t.get("tp1_done")
                        else "take-profit side" if won else "stop-loss")
                self.tg.send(
                    f"{'🏁' if won else '❌'} {p} closed by broker{stage}\n"
                    f"Reason: {expl} | day result booked, streak="
                    f"{self.loss_streak.get(p, 0)}")
                continue
            qty = t.get("full_qty")
            if qty is None:
                try:
                    qty = float(pos.get("qty"))
                except (TypeError, ValueError):
                    qty = 0.0
                t["full_qty"] = qty
            bid, ask = self.client.get_quote(p) or (None, None)
            if bid is None or ask is None:
                continue
            price = ask if t["direction"] == "long" else bid   # exec side for closes
            s = 1.0 if t["direction"] == "long" else -1.0
            tp1 = t.get("tp1"); tp2 = t.get("tp2")
            if tp1 is None or tp2 is None:
                continue   # defensive: state written by an older bot version

            if not t.get("tp1_done"):
                # Price is already at/beyond TP2 (same-bar TP1+TP2 or a gap):
                # take the FULL position at ≥ TP2 — matches the backtest, which
                # books both legs at their targets when TP1+TP2 share a bar.
                if (s > 0 and price >= tp2) or (s < 0 and price <= tp2):
                    ok, msg = self.client.close_position(t["position_id"])
                    if ok:
                        self.log.info(f"🏁 {p} TP2 direct @ {price:.4f} — full close")
                        self.tg.send(f"🏁 {p} TP2 @ {price:.4f} — closed")
                        t["open"] = False
                        self._record_close(p, True)
                        self._save_state()
                    continue
                # 1) TP1 → close 25%, move SL to TP1 (75% runner at +1R breakeven)
                if (s > 0 and price >= tp1) or (s < 0 and price <= tp1):
                    step = VOLUME_STEP.get(p, 0.01)
                    # The TP1 slice is floored to the broker volume step so the
                    # partial close NEVER exceeds the intended 25% (rounding
                    # can only reduce the closed amount, never increase it).
                    quarter = math.floor(qty * TP1_CLOSE_FRAC / step + 1e-9) * step
                    if quarter < MIN_VOLUME.get(p, 0.01) - 1e-9:
                        # The broker cannot represent a 25% partial close at
                        # this lot size (e.g. 0.01-0.03 lots on a 0.01 step).
                        # Never over-close (>25%) and never silently switch to
                        # a different exit — the entry guard in _place_day_orders
                        # prevents these from opening; if one exists anyway
                        # (adopted position), protect it at TP1 and let it run
                        # as a full-size runner to TP2/EOD (fail-closed).
                        self.log.critical(
                            f"[{p}] TP1 25% slice {quarter} not representable at "
                            f"step {step} (qty {qty}) — SL→TP1 only, full-runner "
                            f"fallback, no partial close (fail-closed)")
                        self.tg.send(f"🛑 {p}: TP1 25% slice unrepresentable at "
                                     f"lot {qty} — full-runner fallback, no partial")
                        t["tp1_closed"] = True   # nothing will ever be closed at TP1
                    if not t.get("tp1_closed"):
                        ok1, msg1 = self.client.close_position(t["position_id"], qty=quarter)
                        if not ok1:
                            # The 25% slice did not land (transient API error).
                            # Do NOT walk away from the runner: price is already
                            # at +1R, so move the stop to +1R NOW and keep
                            # retrying the slice next poll — tp1_closed stays
                            # False, so nothing is marked as banked. Worst case
                            # the WHOLE position exits at +1R, which is exactly
                            # what 25% banked at +1R plus 75% stopped at +1R
                            # yields; the validated R profile is unchanged.
                            self.log.error(
                                f"[{p}] TP1 quarter close failed: {msg1} — moving "
                                f"the stop to +1R anyway and retrying the slice")
                            ok_s, msg_s = self.client.modify_position(
                                t["position_id"], sl=tp1, tp=None, symbol=p)
                            if ok_s:
                                t["sl"] = tp1
                                self._save_state()
                                self.log.warning(
                                    f"[{p}] runner stop moved to +1R {tp1:.4f} "
                                    f"WITHOUT the 25% slice (slice retried next "
                                    f"poll; tp1_done still False)")
                                self.tg.send(
                                    f"⚠️ {p} TP1 slice failed — stop moved to "
                                    f"+1R {tp1:.4f} anyway; slice still retried")
                            else:
                                self.log.error(
                                    f"[{p}] TP1 slice AND the +1R stop move both "
                                    f"failed ({msg_s}) — the ORIGINAL stop is "
                                    f"still attached, so the loss stays capped; "
                                    f"retrying next poll")
                            continue
                        t["tp1_closed"] = True
                        self.log.info(f"🔸 {p} TP1 — closed {quarter} of {qty} (25% banked)")
                        self._save_state()
                    ok2, msg2 = self.client.modify_position(t["position_id"], sl=tp1, tp=None, symbol=p)
                    if not ok2:
                        # The broker answers an unchanged stop with "Nothing to
                        # change." That is not a failure: it means the stop is
                        # ALREADY at TP1 (e.g. a restart re-ran this branch
                        # after the move had landed). Treating it as an error
                        # spammed ~55 ERROR lines/hour and left the runner
                        # status stuck (live 2026-09-15 USDJPY). Verify against
                        # the broker's protective order, then accept.
                        live_stop = self._protective_stop_price(t["position_id"])
                        already = (live_stop is not None and
                                   (live_stop >= tp1 - 1e-9 if s > 0
                                    else live_stop <= tp1 + 1e-9))
                        if already or "nothing to change" in str(msg2).lower():
                            ok2 = True
                            self.log.info(
                                f"[{p}] TP1 SL already at/beyond {tp1:.4f} "
                                f"(broker: {msg2}; live stop={live_stop}) — accepted")
                    if not ok2:
                        self.log.error(f"[{p}] TP1 SL→TP1 move failed: {msg2} — quarter "
                                       f"already banked, retrying the move next poll")
                        continue
                    t["tp1_done"] = True
                    t["sl"] = tp1
                    self.log.info(f"🔸 {p} TP1 @ {tp1:.4f} — SL→TP1 {tp1:.4f} "
                                  f"(runner → TP2 {tp2:.4f})")
                    self.tg.send(f"🔸 {p} TP1 — closed 25%, SL moved to TP1")
                    self._save_state()
                    continue
            else:
                # 2) TP2 → close the runner (the remaining 75%)
                if (s > 0 and price >= tp2) or (s < 0 and price <= tp2):
                    ok, msg = self.client.close_position(t["position_id"])
                    if ok:
                        self.log.info(f"🏁 {p} TP2 @ {tp2:.4f} — runner closed")
                        self.tg.send(f"🏁 {p} TP2 — runner closed")
                        t["open"] = False
                        self._record_close(p, True)
                        self._save_state()
                    continue

            # 3) EOD flatten (last bar of the broker day)
            #    broker day ends 00:00 UTC+3; last M5 bar ≈ 23:55 broker time
            if now.hour == 20 and now.minute >= 55:   # 20:55–21:00 UTC ≈ last bar
                ok, msg = self.client.close_position(t["position_id"])
                if ok:
                    won = (price - t["entry"]) * s > 0
                    stage = " (runner)" if t.get("tp1_done") else ""
                    self.log.info(f"🌙 {p} EOD flatten{stage} — closed at {price:.4f} "
                                  f"({'WIN' if won else 'LOSS'})")
                    self.tg.send(f"🌙 {p} EOD flatten{stage}")
                    t["open"] = False
                    self._record_close(p, won)
                    self._save_state()
                continue

    def _daily_cap_check(self, balance, equity):
        """DISABLED (2026-08-19): the daily-DD lock in GoatRiskGuard now handles
        daily protection; the old −$100 realized cap hurt pass rate (52%→44%).
        Non-positive DAILY_CAP_DOLLARS means disabled — a 0.0 sentinel must NOT
        cancel orders when the day's P&L is flat (day_pnl <= 0)."""
        if DAILY_CAP_DOLLARS <= 0:
            return
        day_pnl = self.guard.daily_pnl(equity)
        if day_pnl <= -DAILY_CAP_DOLLARS:
            for p in self.combo:
                for d in ("long", "short"):
                    oid = self.pending_orders[p][d]
                    if oid:
                        self.client.cancel_order(oid)
                        self.pending_orders[p][d] = ""
            self._save_state()

    def _enforce_disabled_slots(self):
        """Cancel known pending entries for slots switched off at runtime.

        This never touches an open position or a broker order the bot does not
        own. Fill synchronisation runs immediately before it, so a just-filled
        entry is adopted and managed rather than mistaken for a cancellation.
        """
        for strategy, pairs, pending in (
                ("xjn", self.combo, self.pending_orders),
                ("orb", ORB_PAIRS, self.orb_pending_orders)):
            for pair in pairs:
                if slot_enabled(strategy, pair):
                    continue
                for direction, oid in list(pending[pair].items()):
                    if not oid:
                        continue
                    if self.client.cancel_order(oid):
                        pending[pair][direction] = ""
                        self.log.info(f"[{pair}] {strategy.upper()} disabled — cancelled pending {direction} entry")
                    else:
                        self.log.warning(f"[{pair}] {strategy.upper()} disabled — pending {direction} cancel failed; retrying")

    def _enforce_entry_cutoff(self):
        """Delete UNFILLED entry stop orders once past the validated window
        (RESULTS.md §60): broker-day start + 23h30m ≈ 16:30 America/New_York.
        Open positions are NEVER touched here — their SL/TP/TP2/EOD-flatten
        management continues exactly as before.

        Failure semantics matter: a FAILED cancel does NOT clear the order id.
        If the order actually filled between polls, that id is the only handle
        _sync_fills_and_arm has to adopt the position into managed state; we
        keep it and retry (log-warnings throttled to once per 5 min).
        Successful cancels fire their notification exactly once (the local id
        is cleared, so later iterations become silent no-ops)."""
        if utc_now() < entry_cutoff_deadline():
            return
        now_t = time.time()
        quiet = now_t < getattr(self, "_cutoff_retry_after", 0.0)
        cancelled = []
        warned = False
        for p in self.combo:
            for d in ("long", "short"):
                oid = self.pending_orders[p][d]
                if not oid:
                    continue
                ok = self.client.cancel_order(oid)
                if ok:
                    self.pending_orders[p][d] = ""
                    cancelled.append(f"{p} {d}")
                elif not quiet:
                    self.log.warning(f"[{p}] cutoff cancel {d} {oid} failed "
                                     "— keeping id, retrying")
                    warned = True
        if warned:
            self._cutoff_retry_after = now_t + 300.0
        elif hasattr(self, "_cutoff_retry_after"):
            del self._cutoff_retry_after
        if not cancelled:
            return          # nothing cleanly cancelled this pass
        self.log.info(f"⏰ Entry cutoff (≈ 16:30 ET) — unfilled stops removed: "
                      f"{', '.join(cancelled)}")
        self.tg.send("⏰ 16:30 ET entry cutoff\nUnfilled stops removed: "
                     f"{', '.join(cancelled)}")

    # ── Restart-race defenses (twin-position prevention, §60-audit follow-up)
    def _sweep_orphan_entry_orders(self):
        """Cancel UNTRACKED X-J-N entry-stop orders left by an overlapping /
        dead bot instance. The startup race that produced same-symbol twin
        positions: while Railway restarts us, BOTH instances rest day entry
        orders; two fills = two positions on one symbol. Curing it AFTER the
        fill is luck; this closes the window to ≤1 loop (~60s).

        An orphan = open order (no positionId → not an SL/TP child) on an
        X-J-N symbol whose id is not in our pending_orders map for today.
        We never touch SL/TP children, and we never cancel ids WE placed this
        day (those may be racing their own create response)."""
        owned = {oid for p in self.combo for oid in self.pending_orders[p].values()
                 if oid}
        # ORB entry orders are legitimate second-slot orders on the same
        # symbols — never sweep them as orphans.
        owned |= {oid for p in ORB_PAIRS for oid in self.orb_pending_orders[p].values()
                  if oid}
        orders = self.client.get_open_orders()
        if not orders:
            return
        now_t = time.time()
        quiet = now_t < getattr(self, "_sweep_warn_after", 0.0)
        orphan_ids = []
        for o in orders:
            if self._match_pair(o) is None:
                continue          # not ours by symbol — hands off entirely
            if self._row_value(o, "positionId", "positionID"):
                continue          # protective SL/TP child of a live position
            oid = str(self._row_value(o, "id", "orderId") or "")
            if not oid or oid in owned:
                continue          # ours (this instance) — managed elsewhere
            ok = self.client.cancel_order(oid)
            if ok:
                orphan_ids.append(oid)
            elif not quiet:
                self.log.warning(f"orphan-order sweep: cancel {oid} failed")
                self._sweep_warn_after = now_t + 300.0
        if orphan_ids:
            self.log.warning(
                f"🧹 swept {len(orphan_ids)} untracked X-J-N entry order(s): "
                f"{', '.join(orphan_ids)}")
            self.tg.send(f"🧹 Twin-defense: cancelled {len(orphan_ids)} untracked "
                         f"entry order(s) from an overlapping instance")

    def _audit_twin_positions(self):
        """Alert (once per broker day) if any symbol has duplicate positions
        WITHIN one slot (≥2 X-J-N positions, or ≥2 ORB positions). In the
        Mask31 bot a symbol legitimately holds ONE X-J-N position AND ONE ORB
        position — that is 2 positions but NOT twins, so it is not flagged.
        Stand down NEW entries on flagged symbols and pin the tracked slot to
        the OLDEST duplicate (the original strategy trade)."""
        positions = self.client.get_open_positions()
        if positions is None:
            return False
        per_symbol = {}
        for pos in positions:
            p = self._match_pair(pos)
            if p is None:
                continue
            ts = str(self._row_value(pos, "openDate", "openTime",
                                     "createdDate") or "0")
            try:
                key = float(ts)
            except ValueError:
                key = 0.0
            per_symbol.setdefault(p, []).append((key, pos))
        xjn_tracked = {p: str((self.trades.get(p) or {}).get("position_id") or "")
                        for p in self.combo}
        orb_tracked = {p: str((self.orb_trades.get(p) or {}).get("position_id") or "")
                        for p in ORB_PAIRS}
        twins = {}
        for p, lst in per_symbol.items():
            lst.sort(key=lambda t: t[0])
            ids = [str(self._position_id(pos)) for _, pos in lst]
            # Partition by slot: a position is X-J-N if it is the tracked X-J-N
            # id, ORB if it is the tracked ORB id; anything else is untracked.
            xjn_ids = [i for i in ids if i == xjn_tracked.get(p)]
            orb_ids = [i for i in ids if i == orb_tracked.get(p)]
            untracked = [i for i in ids if i not in xjn_ids and i not in orb_ids]
            # Legit Mask31 layout: ≤1 tracked X-J-N + ≤1 tracked ORB + no extras.
            if len(xjn_ids) > 1 or len(orb_ids) > 1 or untracked:
                twins[p] = ids
                keep_id = str(self._position_id(lst[0][1]))
                cur = self.trades.get(p) or {}
                if len(lst) == 2 and cur.get("position_id") in ids \
                        and cur.get("position_id") != keep_id:
                    # Re-pin X-J-N management onto the oldest twin.
                    for _, pos in lst:
                        if str(self._position_id(pos)) == keep_id:
                            direction = self._position_direction(pos)
                            entry = self._position_entry(pos)
                            lv = self.levels.get(p)
                            if direction and entry is not None and lv:
                                sd = compute_stop_dist(lv)
                                sgn = 1.0 if direction == "long" else -1.0
                                cur.update({
                                    "direction": direction,
                                    "entry": entry,
                                    "position_id": keep_id,
                                    "stop_dist": sd,
                                    "sl": entry - sgn * sd,
                                    "tp1": entry + sgn * TP1_FRAC * sd,
                                    "tp2": entry + sgn * TP2_FRAC * sd,
                                })
                            break
                    self.log.warning(f"[{p}] re-pinned management to oldest "
                                     f"twin position {keep_id}")
        notified_day = getattr(self, "_twins_notified_day", None)
        if twins:
            if notified_day != self._broker_day():
                detail = ", ".join(f"{p}: {'+'.join(ids[-2:])}" for p, ids in twins.items())
                self.log.critical(f"🚨 TWIN POSITIONS detected — {detail}")
                self.tg.send(
                    "🚨 TWIN-POSITION alert\n"
                    f"{detail}\n"
                    "Managing the oldest only; extras keep broker SL till EOD "
                    "flatten. DO NOT redeploy mid-session.")
                self._twins_notified_day = self._broker_day()
            self._twins_symbols = set(twins)
            self._orb_twins_symbols = set(twins) & set(ORB_PAIRS)
            return True
        self._twins_symbols = set()
        self._orb_twins_symbols = set()
        return False

    def _goat_guard_check(self) -> bool:
        """Funded-only Goat Guard safety net (GOAT FAQ 10742107).

        Goat Guard triggers on the COMBINED FLOATING LOSS of all open
        positions reaching a fixed 2% of the INITIAL account size. The first
        trigger only cuts the profit split to 50%; a SECOND trigger breaches
        the account permanently. GOAT's internal position snapshots are not
        observable, so rather than counting triggers the bot stays clear of
        the threshold: warn once at WARN_FRAC, and refuse NEW entries at
        BLOCK_FRAC. Returns True when new entries must be blocked.

        Inert (and makes no broker call) outside the funded stage.
        """
        if BOT_MOOD != 3:
            return False
        positions = self.client.get_open_positions()
        if positions is None:
            self.log.warning("Goat Guard: positions unavailable — blocking new entries")
            return True
        floating = 0.0
        for pos in positions:
            try:
                floating += float(self._row_value(
                    pos, "unrealizedPl", "unrealisedPl", "unrealizedPL",
                    "unrealisedPL", "unrealizedPnl") or 0.0)
            except (TypeError, ValueError):
                continue
        loss = -floating if floating < 0 else 0.0
        warn_at  = GOAT_GUARD_THRESHOLD * GOAT_GUARD_WARN_FRAC
        block_at = GOAT_GUARD_THRESHOLD * GOAT_GUARD_BLOCK_FRAC
        if loss >= warn_at and not self.guard.goat_guard_warned:
            self.guard.goat_guard_warned = True
            self.log.warning(
                f"Goat Guard warning: combined floating loss ${loss:.2f} of the "
                f"${GOAT_GUARD_THRESHOLD:.2f} limit")
            self.tg.send(
                f"⚠️ Goat Guard warning: combined floating loss ${loss:.2f} / "
                f"${GOAT_GUARD_THRESHOLD:.2f} (2% of initial size)\n"
                f"A 1st trigger cuts the profit split to 50%; a 2nd trigger "
                f"breaches the account permanently. New entries stop at "
                f"${block_at:.2f}.")
        elif loss < warn_at * 0.5:
            self.guard.goat_guard_warned = False   # re-arm once the book recovers
        return loss >= block_at

    def _stand_down_entries(self):
        """Cancel this bot's known entry orders and report open bot positions.

        Only orders the bot owns are cancelled; protective SL/TP children and
        untracked/manual orders are never touched. Returns
        (cancelled_labels, our_open); our_open is None when the broker position
        query failed, which callers must treat as fail-safe (stay awake).
        """
        cancelled = []
        for slots, label in ((self.pending_orders, "X-J-N"),
                             (self.orb_pending_orders, "ORB")):
            for pair, directions in slots.items():
                for direction, oid in list(directions.items()):
                    if oid and self.client.cancel_order(oid):
                        directions[direction] = ""
                        cancelled.append(f"{pair} {label} {direction}")
        positions = self.client.get_open_positions()
        if positions is None:
            return cancelled, None
        return cancelled, any(self._match_pair(pos) is not None for pos in positions)

    def _holiday_stand_down(self) -> bool:
        """Cancel new entries and skip market-data work on a full US holiday.

        Open broker positions are an exception: they remain managed until
        closed, because sleeping through an existing risk would be unsafe.
        """
        if not is_us_market_holiday():
            return False
        today = utc_now().date()
        cancelled, our_open = self._stand_down_entries()
        if our_open is None:
            self.log.warning("Holiday stand-down: positions query unavailable; staying awake fail-safe")
            return False
        if getattr(self, "_holiday_notified_day", None) != today:
            self.log.info(f"Holiday stand-down {today}: cancelled {len(cancelled)} entry order(s), open={our_open}")
            self.tg.send(
                f"🏖️ Holiday stand-down ({today})\n"
                f"Cancelled {len(cancelled)} bot entry order(s). "
                + ("Existing position remains actively protected/managed." if our_open else "No open bot positions; market scanning paused."),
                silent=True)
            self._holiday_notified_day = today
        self._save_state()
        return not our_open

    def _session_stand_down(self) -> bool:
        """Skip new entries while the weekly session is closed.

        The week closes Friday 21:00 UTC and reopens Sunday 21:00 UTC — the
        broker grid's own day boundary. New order requests in that window are
        rejected by the broker (and there are no fresh bars), so the bot stands
        down instead of retrying day setup. An already-open broker position is
        the only exception: it stays actively managed until closed.
        """
        if is_market_session_open():
            return False
        today = utc_now().date()
        cancelled, our_open = self._stand_down_entries()
        if our_open is None:
            self.log.warning("Weekend stand-down: positions query unavailable; staying awake fail-safe")
            return False
        if getattr(self, "_session_notified_day", None) != today:
            self.log.info(f"Weekend/closed-session stand-down {today}: cancelled {len(cancelled)} entry order(s), open={our_open}")
            self.tg.send(
                f"🌙 Weekend stand-down ({today})\n"
                f"Market closed — no new entries. "
                + ("Existing position remains actively protected/managed." if our_open else "No open bot positions; scanning paused."),
                silent=True)
            self._session_notified_day = today
        self._save_state()
        return not our_open

    def _session_sleep_seconds(self) -> float:
        """Bounded closed-session wait that still wakes at the reopen.

        Long closures sleep in bounded chunks; the final chunk lands (with a
        small buffer) exactly on the weekly reopen so day setup is not delayed.
        """
        reopen_in = seconds_until_session_open()
        return min(900.0, reopen_in + 5.0) if reopen_in > 0 else 900.0

    # ── Cycle one pair (bar-boundary signal check) ──
    def _cycle_pair(self, pair):
        """Watch for fills + bar boundaries (logging only; all actions happen
        in _sync_fills_and_arm / _manage_trades)."""
        df = self.client.get_candles_ml(pair, 5, 60)
        if df is None or len(df) == 0:
            return
        bt = str(df["time"].iloc[-1])
        if bt != self.last_bar_time[pair]:
            self.last_bar_time[pair] = bt
            self.log.debug(f"[{pair}] new M5 bar {bt}")

    # ── Heartbeat ──
    def _heartbeat(self, balance, equity):
        self._ensure_orb_bookkeeping()
        now = utc_now()
        if self._last_heartbeat and (now - self._last_heartbeat).total_seconds() < 900:
            return
        self._last_heartbeat = now
        phase_pnl, target = self.guard.get_phase_pnl(balance)
        t_str = f"/${target:.0f}" if target else ""
        n_open = sum(1 for p in self.combo if self.trades.get(p, {}).get("open"))
        pend = sum(1 for p in self.combo for d in ("long", "short") if self.pending_orders[p][d])
        # Broker truth — never report local guesses when the broker knows better.
        broker_positions = self.client.get_open_positions()
        broker_orders = self.client.get_open_orders()
        broker_open = "unavailable" if broker_positions is None else str(len(broker_positions))
        # TradeLocker may include protective SL/TP child orders in its open
        # order list. Report both the raw broker count and entry-only count so
        # the heartbeat cannot make a normal 3-pair setup look like five entries.
        broker_entry_pending = "unavailable" if broker_orders is None else str(sum(
            1 for o in broker_orders
            if self._match_pair(o) is not None
            and not self._row_value(o, "positionId", "positionID")
        ))
        broker_pending = "unavailable" if broker_orders is None else str(len(broker_orders))
        self.tg.send(
            f"❤️ Heartbeat | {BOT_NAME}\n"
            f"Balance ${balance:.2f} | Equity ${equity:.2f} (floating ${equity - balance:+.2f})\n"
            f"Phase {self.guard.phase} P&L ${phase_pnl:+.2f}{t_str} | Valid days {self.guard.valid_days}/{GoatRiskGuard.MIN_VALID_DAYS}\n"
            f"Tracked open {n_open} | Tracked pending {pend}\n"
            f"Broker open {broker_open} | Broker pending {broker_pending} "
            f"(X-J-N entries {broker_entry_pending})\n"
            f"Daily locked: {self.guard.daily_locked}",
            silent=True)
        # Mirror to the Railway log: Telegram-only heartbeats made an idle-but-
        # healthy loop indistinguishable from a dead container.
        self.log.info(
            f"❤️ heartbeat | balance ${balance:.2f} | equity ${equity:.2f} | "
            f"phase {self.guard.phase} ${phase_pnl:+.2f}{t_str} | "
            f"valid days {self.guard.valid_days}/{GoatRiskGuard.MIN_VALID_DAYS} | "
            f"tracked open {n_open} pending {pend} | broker open {broker_open} "
            f"pending {broker_pending} (entries {broker_entry_pending}) | "
            f"daily locked {self.guard.daily_locked}")

    def _record_loop_success(self):
        """Reset the *consecutive* exception budget after a full good cycle."""
        if self._error_count:
            self.log.info(f"Main loop recovered after {self._error_count} error(s)")
            self._error_count = 0

    def _authenticate_with_backoff(self) -> bool:
        """Startup handshake with bounded backoff (§111 / TradeLocker e7c09f1).

        `client.authenticate()` is a SINGLE attempt (MTAdapter calls the client's
        one-shot login), so a transient edge answer — Cloudflare challenge, 5xx,
        network — returned False at once and `run()` exited 1. Railway then
        restarted the container about once a second and the SAME refusal kept
        coming back (the §111 failure mode). Retry with the AUTH_* knobs instead.

        Missing credentials never reach here: MTAdapter raises at construction,
        which is the §120 fail-closed guarantee, unchanged. A genuine credential
        rejection simply exhausts the budget — after which the caller exits once,
        not once per second.
        """
        attempts = max(1, AUTH_MAX_ATTEMPTS)
        for attempt in range(1, attempts + 1):
            if self.client.authenticate():
                return True
            if attempt >= attempts:
                break
            delay = min(AUTH_BASE_DELAY * (2 ** (attempt - 1)), AUTH_MAX_DELAY) \
                + random.uniform(0.0, max(0.0, AUTH_JITTER))
            self.log.warning(
                "Startup authentication attempt %d/%d failed — retrying in %.1fs",
                attempt, attempts, delay)
            time.sleep(delay)
        return False

    # ── Main loop ──
    def run(self):
        global ACCOUNT_BALANCE
        self._load_state()

        # Persistence visibility: Railway containers have an ephemeral
        # filesystem, so phase/valid-day/day bookkeeping only survives a restart
        # when BOT_STATE_DIR points at a mounted volume. Every 2026-09-15
        # deployment logged "No prior state — fresh start", which is exactly
        # what re-ran (and re-armed) a full day of setups after each redeploy,
        # so print the resolved paths instead of leaving it to guesswork.
        state_env = os.environ.get("BOT_STATE_DIR")
        self.log.info(
            f"State dir: {STATE_DIR} | BOT_STATE_DIR={state_env or '<unset>'} | "
            f"log dir: {LOG_DIR} | state file present: {self._state_file.exists()}")
        # §126: only warn when we are genuinely on the ephemeral filesystem —
        # an unset BOT_STATE_DIR with a mounted /data volume now resolves to
        # /data/state (absolute), so the documented volume-only deploy is safe.
        if not state_env and not STATE_DIR.is_absolute():
            self.log.warning(
                "BOT_STATE_DIR is unset and no /data volume is mounted — state "
                "lives in the ephemeral container filesystem and will NOT survive "
                "a restart (mount a volume at /data, or set BOT_STATE_DIR)")

        if not self._authenticate_with_backoff():
            self.log.error(
                "Authentication failed after %d attempt(s) — exiting",
                max(1, AUTH_MAX_ATTEMPTS))
            self.tg.send(
                f"🚨 {BOT_NAME} could not authenticate after "
                f"{max(1, AUTH_MAX_ATTEMPTS)} attempt(s). Check the Cloudflare "
                f"wall (is curl_cffi installed?) and the credentials. "
                f"The container will restart.")
            sys.exit(1)

        startup_state = _sync_balance_from_broker(self.client, self.log, self.guard)
        if startup_state:
            history_from = int((utc_now() - timedelta(days=GoatRiskGuard.HISTORY_LOOKBACK_DAYS)).replace(tzinfo=timezone.utc).timestamp() * 1000)
            history = self.client.get_orders_history(limit=1000, from_ms=history_from)
            if history is None:
                self.log.warning("Valid-day history recovery skipped: broker history unavailable")
            else:
                self.guard.recover_from_realized_history(history, startup_state["balance"])
        self.guard.reset_day_if_needed(ACCOUNT_BALANCE)

        # A completed evaluation must remain inert across a Railway restart.
        # Do this before the real 0.01-lot margin probe, which is an actual
        # broker order and would be unacceptable on a passed account.
        if self.guard.phase_complete:
            self.log.info("Persisted evaluation completion — no margin probe or trading")
            self.tg.send("🛑 Persisted evaluation completion — bot remains STOPPED.")
            self._save_state()
            return

        # Do not run the real 0.01-lot margin probe when a restored Phase-2
        # account has already reached its equity exit threshold.
        if startup_state:
            self.guard.check_phase_transition(startup_state["balance"])
            if self.guard.check_evaluation_exit(startup_state["equity"], self.client):
                self._save_state()
                self.log.info("Evaluation target already locked at startup — no margin probe or trading")
                return

        # Pull real contract specs + measure real margin straight from the broker
        self._fetch_specs()

        enabled_slots = ", ".join(
            [f"XJN-{pair}={'on' if slot_enabled('xjn', pair) else 'off'}" for pair in self.combo]
            + [f"ORB-{pair}={'on' if slot_enabled('orb', pair) else 'off'}" for pair in ORB_PAIRS])
        self.log.info(
            f"{BOT_NAME} Bot STARTED — Phase {self.guard.phase} | "
            f"account size=${CHALLENGE_INITIAL_BALANCE:.2f} | {enabled_slots}")
        self.tg.send(
            f"🚀 {BOT_NAME} Bot STARTED\n"
            f"Account {MT_ACCOUNT_ID} | size ${CHALLENGE_INITIAL_BALANCE:.2f} | balance ${ACCOUNT_BALANCE:.2f}\n"
            f"Phase {self.guard.phase} | Mood: {_MOOD_LABEL.get(BOT_MOOD, '?')}\n"
            f"Step1 +${GOAT_STEP1_TARGET:.0f} | Step2 +${GOAT_STEP2_TARGET:.0f} | "
            f"Floor ${GOAT_HARD_FLOOR:.0f}")

        while self._running:
            try:
                if not self.client.ensure_connected():
                    time.sleep(30)
                    continue

                state = self.client.get_account_state()
                balance, equity = state["balance"], state["equity"]
                ACCOUNT_BALANCE = balance

                # Adopt broker state (pull, don't assume) before placing anything.
                if not self._broker_reconciled:
                    if not self._reconcile_broker_state():
                        time.sleep(LOOP_INTERVAL_SEC)
                        continue
                    self._broker_reconciled = True

                # Reset the broker day before evaluating phase/holiday state.
                # No new order may be placed before those safety gates pass.
                self.guard.reset_day_if_needed(balance)

                # Hard-floor / daily-DD breach
                breach = self.guard.check_breach(balance, equity, self.client)
                if breach:
                    if breach == "hard-floor-breach":
                        self._save_state()
                        self.tg.send(f"🛑 Bot stopping due to {breach}")
                        self._running = False
                        break
                    self._record_loop_success()
                    time.sleep(LOOP_INTERVAL_SEC)
                    continue

                # Phase transition
                self.guard.check_phase_transition(balance)
                if self.guard.check_evaluation_exit(equity, self.client):
                    self.log.info("Evaluation target locked — bot stopping (KYC required)")
                    self._save_state()
                    self._running = False
                    break

                # Funded stage: notify once when the payout cycle's days are met.
                if self.guard.is_funded():
                    if self.guard.check_payout_eligibility(balance):
                        self._save_state()

                if self.guard.daily_locked:
                    self.log.info("Daily locked — skipping trade cycle")
                    self._record_loop_success()
                    time.sleep(LOOP_INTERVAL_SEC)
                    self._heartbeat(balance, equity)
                    continue

                # Funded-only daily profit cap: lock in, then rest for the day.
                self.guard.check_daily_profit_cap(equity, self.client)
                if self.guard.daily_profit_capped:
                    self.log.info("Daily profit cap reached — no new trades until the next day")
                    self._record_loop_success()
                    self._heartbeat(balance, equity)
                    time.sleep(LOOP_INTERVAL_SEC)
                    continue

                # Pass-secure: target already reached, valid days still missing —
                # bank the day and rest instead of riding a full TP2/EOD cycle.
                self.guard.check_secure_day(equity, self.client)
                if self.guard.secure_engaged:
                    self.log.info("Valid day secured — no new trades until the next day")
                    self._record_loop_success()
                    self._heartbeat(balance, equity)
                    time.sleep(LOOP_INTERVAL_SEC)
                    continue

                # A full US holiday has no new signals or quote/candle scans.
                # Existing positions are the only exception and continue through
                # normal management until flat.
                if self._holiday_stand_down():
                    self._record_loop_success()
                    self._heartbeat(balance, equity)
                    time.sleep(900)
                    continue

                # Weekly close (Fri 21:00 UTC → Sun 21:00 UTC): the broker
                # rejects new orders and no fresh bars exist, so stand down
                # instead of retrying day setup. Open risk still managed.
                if self._session_stand_down():
                    self._record_loop_success()
                    self._heartbeat(balance, equity)
                    time.sleep(self._session_sleep_seconds())
                    continue

                # Funded-only Goat Guard safety net (no-op in evaluations).
                self._goat_guard_block = self._goat_guard_check()

                # Day boundary → compute levels + place day orders only after
                # all safety/phase/holiday gates above. A restart can adopt a
                # PARTIALLY placed day (reconcile then deliberately does not
                # latch it), so the rollover completes the missing pairs — and
                # `_repair_missing_day_orders` covers the mirror case of a day
                # that WAS latched while a pair never got its orders.
                self._day_rollover(balance)
                self._repair_missing_day_orders(balance)
                # ORB leg: once the UTC opening range locks (~02:00 UTC), place
                # the ORB stops (separate clock from the X-J-N rollover).
                self._orb_day_setup(balance)

                # Daily loss cap (disabled) — the daily-DD lock handles protection
                self._daily_cap_check(balance, equity)

                # Fills → arm SL/TP; manage open trades (TP1/TP2/EOD).
                # Fill detection runs FIRST so an order that filled seconds
                # ago is consumed as a trade, not confused with a cancellation.
                self._sync_fills_and_arm(balance)
                self._sync_orb_fills_and_arm(balance)
                # Verified-protection net: a fill-time stop attach can fail (or
                # never be revisited once the process has reconciled), so every
                # tracked open trade is re-checked against the broker and
                # re-armed while the broker shows no stop on it.
                self._ensure_open_trades_protected()
                self._enforce_disabled_slots()
                self._enforce_entry_cutoff()   # §60: kill late unfilled stops
                self._enforce_orb_cutoff()
                self._sweep_orphan_entry_orders()   # twin-defense: kill OTHER instances' leftovers
                self._audit_twin_positions()        # twin-defense: same-symbol twins → alert + stand down
                self._manage_trades(balance)
                # ORB leg (Mask31): fills → arm single-TP-2R; manage TP/EOD;
                # kill unfilled ORB stops at the 16:30-ET cutoff.
                self._manage_orb_trades(balance)

                # Bar-boundary logging (keeps the candle cache warm)
                for p in self.combo:
                    self._cycle_pair(p)

                self._save_state()
                self._heartbeat(balance, equity)
                self._record_loop_success()

            except KeyboardInterrupt:
                self.log.info("KeyboardInterrupt — stopping")
                self._running = False
                break
            except Exception as e:
                self._error_count += 1
                self.log.error(f"Main loop error: {e}", exc_info=True)
                if self._error_count >= 10:
                    self.log.critical("Too many consecutive errors — stopping")
                    self.tg.send(f"🛑 Bot stopping — {self._error_count} consecutive errors")
                    # Railway's configured "On Failure" policy only restarts
                    # a non-zero process exit.  This is an unrecoverable
                    # connectivity/runtime failure, not an intentional
                    # evaluation-complete stop, so preserve state then signal
                    # failure to the platform for its bounded restart policy.
                    self._save_state()
                    raise SystemExit(1)
                time.sleep(60)

            time.sleep(LOOP_INTERVAL_SEC)

        self.log.info("Bot stopped.")
        self._save_state()


# ===========================================================================
# SECTION G: TEST & UTILITY
# ===========================================================================

def print_stats():
    sf = STATE_DIR / f"state_{STATE_TAG}_{_state_account_key()}.json"
    if not sf.exists():
        print("No state file found.")
        return
    with open(sf) as f:
        d = json.load(f)
    print(f"=== {BOT_NAME} Bot State ({MT_ACCOUNT_ID}, stage {BOT_MOOD}) ===")
    print(f"Saved at: {d.get('saved_at', '?')}")
    guard = d.get("guard", {})
    print(f"Phase: {guard.get('phase', '?')}")
    print(f"Phase complete: {guard.get('phase_complete', '?')}")
    print(f"Daily locked: {guard.get('daily_locked', '?')}")
    print(f"Valid days: {guard.get('valid_days', 0)}/{GoatRiskGuard.MIN_VALID_DAYS}")
    print(f"Payouts completed: {guard.get('payouts_completed', 0)}")
    print(f"Failed: {guard.get('failed', '?')}")
    print(f"Day open balance: ${guard.get('day_open_balance', 0):.2f}")
    print(f"Loss streak (per pair): {d.get('loss_streak', {})}")
    for p in COMBO_PAIRS:
        lv = (d.get("levels") or {}).get(p) or {}
        tr = (d.get("trades") or {}).get(p) or {}
        pend = (d.get("pending_orders") or {}).get(p) or {}
        print(f"  {p}: levels={lv.get('day','?')} H={lv.get('high','?')} L={lv.get('low','?')} "
              f"| trade_open={tr.get('open','-')} | pending L={pend.get('long','')} S={pend.get('short','')}")


def reset_state():
    sf = STATE_DIR / f"state_{STATE_TAG}_{_state_account_key()}.json"
    if sf.exists():
        import shutil as _shutil
        bak = sf.with_suffix(".json.bak")
        _shutil.copy2(str(sf), str(bak))
        sf.unlink()
        print(f"State reset. Backup saved to {bak}")
    else:
        print("No state file to reset.")


def record_payout():
    """Mark a funded payout received: reset the payout cycle in saved state.

    Run this OFFLINE (stop the bot first) after a payout lands; it increments
    the payout counter and clears the valid-day count for the new cycle.
    """
    sf = STATE_DIR / f"state_{STATE_TAG}_{_state_account_key()}.json"
    if not sf.exists():
        print("No state file found.")
        return
    with open(sf) as f:
        d = json.load(f)
    guard = d.setdefault("guard", {})
    n = int(guard.get("payouts_completed", 0)) + 1
    guard["payouts_completed"] = n
    guard["valid_days"] = 0
    guard["payout_ready_notified"] = False
    with open(sf, "w") as f:
        json.dump(d, f, indent=2, default=str)
    print(f"Payout #{n} recorded — payout cycle reset (valid days 0).")
    print("Stop/restart the bot so it reloads the reset state.")


def run_test():
    """OFFLINE unit tests ONLY (per the mission and the LIVE-BOT TECHNICAL
    HANDBOOK testing pattern). Delegates to test_mask31_mt.py — never
    authenticates, never contacts the broker, never places orders, never
    sends Telegram messages. Run:  python3 tradelocker_mask31_025x.py --test"""
    here = Path(__file__).resolve().parent
    runner = here / "test_mask31_mt.py"
    if runner.exists():
        import subprocess
        return subprocess.call([sys.executable, str(runner)])
    print("test_mask31_mt.py not found — nothing to run")
    return 1


# ===========================================================================
# SECTION H: MAIN
# ===========================================================================

def main():
    args = [a.lower() for a in sys.argv[1:]]

    if "--stats" in args:
        print_stats()
    elif "--reset" in args:
        reset_state()
    elif "--payout" in args:
        record_payout()
    elif "--test" in args:
        sys.exit(run_test())
    else:
        bot = XJNBot()
        bot.run()


if __name__ == "__main__":
    main()
