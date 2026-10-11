"""Shared helpers for the Match-Trader bot ports (reconstruction 2026-09-18).

Behaviour mirrors the latest TradeLocker bots read-only:
  `GBP-NZD-JPY/tradelocker_goat_xjn.py`      (Bot 1, X-J-N 2-Step)
  `5k-instant/tradelocker_goat_instant_v1.py` (Bot 2, Instant V1)
  `azmamax7/Mask31` (Bot 3, documented only — source unavailable offline)

Key conventions carried over verbatim:
  * broker day = server timezone grid; the unfilled-entry cutoff is
    `broker-day-start + 23h30m` (≈16:30 America/New_York) and EOD flatten is
    ≈20:55 UTC (the last M5 bar before the 21:00 UTC rollover).
  * naive-UTC datetimes internally (`utc_now()` returns naive) — never mix
    tz-aware and naive comparisons.
  * prior-day levels skip thin days (<100 M5 bars) so weekend/holiday
    remnants cannot define a "range".
  * constant-notional sizing: risk$ / (stop_pips × pip_value_per_lot),
    floored to the instrument's volume step, clamped to min/max.

WARNING (parity rule): the functional-test demo account's spreads, leverages,
margins and instrument specs must NEVER feed the strategy configuration.
Sizing reads the instrument spec only for pip value / volume steps, exactly as
the TradeLocker bots read `get_instrument_spec`.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytz
import requests

import mt_credentials as _CRED

from matchtrader_client import as_float   # single numeric normalizer (no cycle:
#                                          the client never imports this module)

# ===========================================================================
# Strategy constants (LOCKED — identical to the TradeLocker bots)
# ===========================================================================
CHALLENGE_INITIAL_BALANCE = 5000.0
RISK_PCT = 0.0125             # Bot 1: 1.25% of the $5,000 challenge size
STOP_FRAC = 0.15              # stop distance = 0.15 × prior-day range
TP1_FRAC = 1.0                # TP1 at +1R
TP2_FRAC = 3.0                # runner target +3R
TP1_CLOSE_FRAC = 0.5          # Bot 1 closes 50% at TP1 (Bot 3 uses 0.25)
BE_BUF = 1.0                  # SL moves to TP1 (breakeven-plus) after TP1
MAX_TRADES_PER_DAY = 1        # one fill per symbol per day
ENTRY_CUTOFF_LAG_MIN = 23 * 60 + 30
DAILY_CAP_DOLLARS = 0.0       # disabled (sentinel)

# Instant V1 (Bot 2)
INSTANT_RISK_PCT = 0.0175
INSTANT_RR = 0.33
INSTANT_MAX_FILLS_PER_DAY = 2

# ORB supplement (Bot 3, documented values)
ORB_RISK_MULT = 0.25
ORB_BARS = 24                 # 24 × M5 = 2 hours from the UTC day start
ORB_STOP_FRAC = 1.0           # stop = 1.0 × opening-range width
ORB_TP_R = 2.0
ORB_MAX_TRADES = 3

GOAT_DAILY_DD_PCT = 0.04
GOAT_DAILY_DD_BUFFER = 5.0

# Legacy market-convention tables (used when the broker spec lacks a value).
PIP_SIZE: Dict[str, float] = {"XAUUSD": 0.1, "USDJPY": 0.01, "NAS100": 1.0}
PIP_VALUE_PER_LOT: Dict[str, float] = {"XAUUSD": 10.0, "USDJPY": 6.3, "NAS100": 10.0}
QUOTE_CCY: Dict[str, str] = {"XAUUSD": "USD", "USDJPY": "JPY", "NAS100": "USD"}
PRICE_DECIMALS: Dict[str, int] = {"XAUUSD": 2, "USDJPY": 3, "NAS100": 2}
MAX_SPREAD_PIPS: Dict[str, float] = {"XAUUSD": 12.0, "USDJPY": 4.0, "NAS100": 8.0,
                                     # §186: BTC measured live spread 2.00 price
                                     # units = 20 pips at pip 1.0; cap 20x that
                                     # (same convention as the bot-file copy).
                                     # Not yet ENFORCED anywhere (§182.4).
                                     "BTCUSD": 40.0}
MARGIN_BUDGET_FRAC = 0.75

# Match-Trader volume convention — MEASURED LIVE 2026-09-19 (FundingPips,
# mtr-platform.fundingpips.com): `volumeMin/Step = 0.01`, `volumePrecision = 2`
# and the contract value lives in the instrument's own fields, so the sizing math
# below already produces BROKER VOLUME UNITS (1 unit == what the API calls 1 lot).
# The env override only applies to the legacy TradeLocker-lot fallback path (used
# when a spec is missing entirely); do NOT set it to 100 for a spec-driven broker
# — that would multiply every order size by 100.
VOLUME_UNITS_PER_LOT = float(os.environ.get("MATCHTRADER_VOLUME_UNITS_PER_LOT", "1"))

# Strategy symbol → broker symbol candidates, in preference order. FundingPips'
# Match-Trader lists NAS100 as **NDX100** (verified live); TradeLocker used NAS100.
# The legacy tables above stay keyed on the STRATEGY symbol on purpose.
SYMBOL_ALIASES: Dict[str, List[str]] = {
    "NAS100": ["NDX100", "US100", "USTEC", "NAS100"],
    "XAUUSD": ["XAUUSD", "GOLD"],
    "USDJPY": ["USDJPY"],
}

COMBO_PAIRS: List[str] = ["XAUUSD", "USDJPY", "NAS100"]
INSTANT_PAIRS: List[str] = ["USDJPY"]
ORB_PAIRS: List[str] = ["XAUUSD", "USDJPY"]

# Server timezone: Match-Trader's trading day grid. TradeLocker's grid is
# Etc/GMT-3 (fixed UTC+3, day start 21:00 UTC) and the bots were validated
# against it; the MT server day is an open question (LIVE?) — override with
# MATCHTRADER_SERVER_TZ once the demo confirms it.
BROKER_TZ = pytz.timezone(os.environ.get("MATCHTRADER_SERVER_TZ", "Etc/GMT-3"))

STATE_DIR = Path(os.environ.get("BOT_STATE_DIR", os.environ.get("MT_STATE_DIR", "./state")))
LOG_DIR = Path(os.environ.get("BOT_LOG_DIR", os.environ.get("MT_LOG_DIR", "./logs")))


def ensure_dirs() -> None:
    for d in (STATE_DIR, LOG_DIR):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass


# ===========================================================================
# Time anchors
# ===========================================================================
def utc_now() -> datetime:
    """Naive UTC — the project-wide convention (never mix with tz-aware)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def broker_now(now: Optional[datetime] = None) -> datetime:
    """Naive datetime on the broker (server) clock."""
    now = now or utc_now()
    return now.replace(tzinfo=pytz.utc).astimezone(BROKER_TZ).replace(tzinfo=None)


def broker_day_start_utc(now: Optional[datetime] = None) -> datetime:
    """Most recent broker-clock midnight expressed in UTC (naive)."""
    now = now or utc_now()
    bnow = now.replace(tzinfo=pytz.utc).astimezone(BROKER_TZ)
    start_local = bnow.replace(hour=0, minute=0, second=0, microsecond=0)
    if start_local > bnow:
        start_local -= timedelta(days=1)
    return start_local.astimezone(pytz.utc).replace(tzinfo=None)


def entry_cutoff_deadline(now: Optional[datetime] = None) -> datetime:
    """Broker-day start + 23h30m ≈ 16:30 America/New_York (RESULTS §60)."""
    return broker_day_start_utc(now) + timedelta(minutes=ENTRY_CUTOFF_LAG_MIN)


def eod_flatten_due(now: Optional[datetime] = None) -> datetime:
    """Last M5 bar before the next broker-day rollover (≈20:55 UTC on the
    TradeLocker grid). Expressed as broker-day start + 1 day − 5 min."""
    return broker_day_start_utc(now) + timedelta(days=1) - timedelta(minutes=5)


def broker_day(now: Optional[datetime] = None) -> date:
    """The broker-clock date label ('' trading day '' of the bots)."""
    return (now or utc_now()).replace(tzinfo=pytz.utc).astimezone(BROKER_TZ).date()


def is_weekend_closed(now: Optional[datetime] = None) -> bool:
    """Weekly close: Fri 21:00 UTC → Sun 21:00 UTC (broker grid boundary).

    Mirrors the TradeLocker `is_market_session_open` weekly rule: the daily
    maintenance break and early closes keep the normal cutoff/EOD rules."""
    now = now or utc_now()
    bnow = now.replace(tzinfo=pytz.utc).astimezone(BROKER_TZ)
    wd, hour = bnow.weekday(), bnow.hour          # Mon=0 … Sun=6
    if wd == 4 and hour >= 21:                    # Friday after the close
        return True
    if wd == 5:                                   # all Saturday
        return True
    if wd == 6 and hour < 21:                     # Sunday before the reopen
        return True
    return False


def seconds_until_session_open(now: Optional[datetime] = None) -> float:
    """Seconds until the next Sunday 21:00-UTC-equivalent reopen (+5 s buffer)."""
    now = now or utc_now()
    step = timedelta(minutes=5)
    cur = now
    for _ in range(4 * 24 * 12 + 4):              # up to ~4 days of 5-min steps
        cur = cur + step
        if not is_weekend_closed(cur):
            return max(0.0, (cur - now).total_seconds())
    return 900.0

# US market full holidays (bot stands down: no new entries). Source: NYSE
# calendar; extend for the following year as it is published.
US_MARKET_HOLIDAYS = {
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
    date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
    date(2026, 11, 26), date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
    date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
    date(2027, 11, 25), date(2027, 12, 24),
}


def is_market_holiday(now: Optional[datetime] = None) -> bool:
    return broker_day(now) in US_MARKET_HOLIDAYS


# ===========================================================================
# Telegram (same message contract as the TradeLocker bots)
# ===========================================================================
class TelegramNotifier:
    def __init__(self, token: Optional[str], chat_id: Optional[str], bot_name: str,
                 logger: Optional[logging.Logger] = None) -> None:
        # Same precedence as the broker client: argument > env > baked default.
        # The notifier is DISABLED unless both are non-empty, so leaving the
        # chat id blank is harmless.
        self.token = (token or os.environ.get("TELEGRAM_BOT_TOKEN")
                      or _CRED.DEFAULTS.get("telegram_bot_token", ""))
        self.chat_id = (chat_id or os.environ.get("TELEGRAM_CHAT_ID")
                        or _CRED.DEFAULTS.get("telegram_chat_id", ""))
        self.bot_name = bot_name
        self.log = logger or logging.getLogger("mt.tg")
        self.enabled = bool(self.token and self.chat_id)
        self._queue: List[str] = []
        self._times: List[float] = []
        if self.enabled:
            t = threading.Thread(target=self._loop, daemon=True)
            t.start()

    def send(self, text: str, silent: bool = False) -> None:
        if not self.enabled:
            self.log.info("[tg-disabled] %s", text.replace("\n", " | "))
            return
        self._queue.append(("" if silent else "") + f"[{self.bot_name}] {text}")

    def _post(self, msg: str) -> bool:
        """POST one message; True only if Telegram ACCEPTED it.

        The response used to be discarded, so a rejected send (bad chat id, a
        revoked token, a bot the user never started) was invisible: the queue
        drained and the logs said nothing. For a 24/7 trading bot whose only
        out-of-band signal is this channel, a silently dead notifier is worse
        than no notifier — so every failure is now logged loudly.
        """
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        try:
            r = requests.post(url, json={"chat_id": self.chat_id, "text": msg,
                                         "disable_notification": False},
                              timeout=15)
        except Exception as e:                                 # noqa: BLE001
            self.log.warning("Telegram send failed: %s", type(e).__name__)
            return False
        if not r.ok:
            self.log.warning("Telegram send REJECTED: HTTP %s %s",
                             r.status_code, (r.text or "")[:200])
            return False
        try:
            body = r.json()
        except Exception:                                      # noqa: BLE001
            return True                                        # 2xx with no JSON: assume ok
        if isinstance(body, dict) and body.get("ok") is False:
            self.log.warning("Telegram send REJECTED: %s",
                             str(body.get("description"))[:200])
            return False
        return True

    def _loop(self) -> None:
        while True:
            if self._queue:
                msg = self._queue.pop(0)
                if self._rate_ok():
                    self._post(msg)
                else:
                    self._queue.insert(0, msg)
                    time.sleep(2)
            time.sleep(0.5)

    def _rate_ok(self) -> bool:
        now = time.time()
        self._times = [t for t in self._times if now - t < 60.0]
        if len(self._times) >= 18:
            return False
        self._times.append(now)
        return True


# ===========================================================================
# Instrument helpers (pip value, volume units, prices)
# ===========================================================================
def _first_positive(*values: Any) -> Optional[float]:
    """First finite POSITIVE number across candidates — never stop at 0/blank
    (the TradeLocker `stopPrice='0'` trap, §93.2)."""
    for v in values:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f) and f > 0:
            return f
    return None


def alias_candidates(symbol: str) -> List[str]:
    """Broker-symbol candidates for a strategy symbol (own name first)."""
    out = [symbol]
    for alias in SYMBOL_ALIASES.get(symbol, []):
        if alias not in out:
            out.append(alias)
    return out


def spec_for(client: Any, symbol: str) -> Optional[Dict[str, Any]]:
    """Instrument spec for a STRATEGY symbol, tolerating broker renames
    (verified live 2026-09-19: FundingPips lists NDX100, never NAS100).
    Returns None when no candidate exists, so the engine disables the pair
    instead of trading a wrong instrument."""
    for cand in alias_candidates(symbol):
        try:
            spec = client.instrument_spec(cand)
        except Exception:                                   # noqa: BLE001
            spec = None
        if spec:
            return spec
    return None


def pip_size_for(symbol: str, spec: Optional[Dict[str, Any]] = None) -> float:
    """Pip size (price units). Market convention first, broker precision as a
    sanity fallback so an index/commodity alias never silently uses FX maths."""
    if symbol in PIP_SIZE:
        return PIP_SIZE[symbol]
    if spec and spec.get("size_of_one_point"):
        return float(spec["size_of_one_point"]) * 10.0
    return 0.0001


def pip_value_per_lot_for(symbol: str, spec: Optional[Dict[str, Any]] = None,
                          usdjpy_rate: Optional[float] = None) -> float:
    """USD value of 1 pip for 1.00 **broker volume unit**.

    PIP_SIZE is a market convention (gold 0.1, JPY 0.01, index 1.0); the money
    value comes from the broker's own contract fields via
    `value_per_price_unit_for`."""
    return value_per_price_unit_for(symbol, spec, usdjpy_rate) * pip_size_for(symbol, spec)


def value_per_price_unit_for(symbol: str, spec: Optional[Dict[str, Any]] = None,
                             usdjpy_rate: Optional[float] = None) -> float:
    """USD P&L for a 1.00 price move on 1.00 volume unit.

    MEASURED LIVE 2026-09-19 on mtr-platform.fundingpips.com — Match-Trader splits
    the contract value across two fields:
      * `multiplier` (when > 0) = value in `multiplierCurrency` per 1.00 price move
        per 1.00 volume unit. Verified against standard contract sizes:
        XAUUSD 100 (=100 oz gold), XAGUSD 5000, SPX500 50, NDX100 20 (E-mini),
        DJI30 5, USOIL/UKOIL 1000, BTCUSD/ETHUSD/XRPUSD 1.
      * FOREX instruments carry `multiplier = 0` and use `contractSize`
        in the QUOTE currency instead (USDJPY 100000 = 100k USD per lot).
    A JPY-anything figure is converted with the live USDJPY rate, the same
    correction the TradeLocker bot applies."""
    spec = spec or {}
    mult = as_float(spec.get("multiplier"))
    cs = as_float(spec.get("contract_size"))
    if mult and mult > 0:
        per_unit = mult
        ccy = spec.get("multiplier_currency") or "USD"
    elif cs and cs > 0:
        per_unit = cs
        ccy = spec.get("quote_currency") or QUOTE_CCY.get(symbol, "USD")
    else:
        # no usable spec: legacy TradeLocker table (pip value per pip per lot)
        return PIP_VALUE_PER_LOT.get(symbol, 10.0) / (pip_size_for(symbol, spec) or 1.0)
    ccy = str(ccy or "USD").upper()
    if ccy == "JPY":
        rate = float(usdjpy_rate) if usdjpy_rate else 150.0
        return per_unit / rate if rate > 0 else per_unit
    return per_unit


def volume_units_per_lot(spec: Optional[Dict[str, Any]] = None) -> float:
    """Broker volume units per 1.00 lot.

    When the spec drives the pip value (multiplier/contractSize present) the sizing
    math already returns broker volume units, so the factor is 1.0. The env
    constant is only a fallback for the legacy TradeLocker-lot path."""
    s = spec or {}
    if as_float(s.get("multiplier")) or as_float(s.get("contract_size")):
        return 1.0
    return VOLUME_UNITS_PER_LOT


def effective_leverage_for(spec: Optional[Dict[str, Any]],
                           account_leverage: float = 100.0) -> float:
    """Broker margin leverage for an instrument.

    MEASURED + CROSS-CHECKED 2026-09-19: Match-Trader carries a per-instrument
    `leverage` RELATIVE to the account leverage (offer.leverage = 100 here).
    FundingPips publishes ForeX 1:100, Metals 1:30, Energies 1:10, Indices 1:20,
    Crypto 1:2 — and account_leverage × instrument_leverage reproduces ALL FIVE:
    100×1.0=100, 100×0.3=30, 100×0.1=10, 100×0.2=20, 100×0.02=2. (Reading the
    field as a percentage margin instead under-states gold margin ~11×, which
    would let the bot request positions the broker cannot margin.)"""
    s = spec or {}
    rel = as_float(s.get("leverage"))
    if not rel or rel <= 0:
        rel = 1.0
    acct = float(account_leverage or 100.0)
    return max(acct * rel, 1.0)


def margin_per_volume_for(symbol: str, spec: Optional[Dict[str, Any]], price: float,
                          usdjpy_rate: Optional[float] = None,
                          account_leverage: float = 100.0) -> float:
    """Estimated broker margin (USD) for 1.00 volume unit at `price`."""
    s = spec or {}
    notional = abs(float(price or 0.0)) * value_per_price_unit_for(symbol, s, usdjpy_rate)
    return notional / effective_leverage_for(s, account_leverage)


def dollar_risk_for(symbol: str, spec: Optional[Dict[str, Any]], volume: float,
                    stop_dist: float, usdjpy_rate: Optional[float] = None) -> float:
    """USD risk of `volume` units with a `stop_dist` price distance."""
    return abs(float(volume or 0.0) * float(stop_dist or 0.0)
               * value_per_price_unit_for(symbol, spec, usdjpy_rate))


def lots_to_volume(lots: float, spec: Optional[Dict[str, Any]] = None) -> float:
    """Convert lots → broker volume units, floored to volumeStep and clamped to
    volumeMin/Max."""
    units = lots * volume_units_per_lot(spec)
    step = float((spec or {}).get("volume_step") or 1.0) or 1.0
    units = math.floor(units / step + 1e-9) * step
    vmin = float((spec or {}).get("volume_min") or units)
    vmax = float((spec or {}).get("volume_max") or units)
    units = max(vmin, min(units, vmax))
    return round(units, 2)


def volume_to_lots(volume: float, spec: Optional[Dict[str, Any]] = None) -> float:
    """Inverse of `lots_to_volume` (broker volume units → lots)."""
    factor = volume_units_per_lot(spec)
    return float(volume) / factor if factor else float(volume)


def price_decimals_for(symbol: str, spec: Optional[Dict[str, Any]] = None) -> int:
    if spec and spec.get("price_precision") is not None:
        try:
            return int(spec["price_precision"])
        except (TypeError, ValueError):
            pass
    return PRICE_DECIMALS.get(symbol, 2)


def compute_stop_dist(levels: Dict[str, Any]) -> float:
    return STOP_FRAC * float(levels["range"])


def risk_multiplier(balance: float) -> float:
    """Locked dynamic-risk table (identical to the TradeLocker bot)."""
    if balance < 4700.0:
        return 0.25
    if balance < 4850.0:
        return 0.50
    if balance < 5000.0:
        return 0.75
    if balance >= 5250.0:
        return 1.50
    if balance >= 5100.0:
        return 1.25
    return 1.00


def compute_lots(symbol: str, stop_dist: float, balance: float,
                 spec: Optional[Dict[str, Any]] = None,
                 risk_pct: float = RISK_PCT,
                 dynamic: bool = True,
                 usdjpy_rate: Optional[float] = None,
                 initial_balance: float = CHALLENGE_INITIAL_BALANCE) -> float:
    """Constant-notional sizing: lots = risk$ / (stop_pips × pip_value_per_lot)."""
    risk_d = initial_balance * risk_pct * (risk_multiplier(balance) if dynamic else 1.0)
    pip = pip_size_for(symbol, spec)
    stop_pips = float(stop_dist) / pip if pip else 0.0
    if stop_pips <= 0:
        return 0.0
    pip_val = pip_value_per_lot_for(symbol, spec, usdjpy_rate)
    if pip_val <= 0:
        return 0.0
    lots = risk_d / (stop_pips * pip_val)
    return lots


# ===========================================================================
# Prior-day levels from M5 candles
# ===========================================================================
def prior_day_levels(candles: Sequence[Dict[str, Any]],
                     now: Optional[datetime] = None,
                     tz=None, min_bars: int = 100) -> Optional[Dict[str, Any]]:
    """Prior trading-day high/low from M5 candles (ms epoch timestamps).

    A day = broker-clock date of the bar; the PRIOR day is the most recent
    completed one with at least `min_bars` bars (skips weekend/holiday stubs,
    exactly like the TradeLocker bots)."""
    tz = tz or BROKER_TZ
    rows = []
    for c in candles or []:
        try:
            ms = int(c["time"])
            h, l = float(c["high"]), float(c["low"])
        except (KeyError, TypeError, ValueError):
            continue
        # safety: a missing/malformed bar (0/negative/inverted prices) must
        # never define a prior-day range (unexpected-broker-data rule).
        if not (math.isfinite(h) and math.isfinite(l)) or h <= 0 or l <= 0 or h < l:
            continue
        day = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone(tz).date()
        rows.append((day, h, l))
    if len(rows) < 50:
        return None
    today_label = broker_day(now) if now is not None else broker_day()
    days = sorted({r[0] for r in rows if r[0] < today_label})
    for candidate in reversed(days):
        sub = [r for r in rows if r[0] == candidate]
        if len(sub) < min_bars:
            continue
        hi = max(r[1] for r in sub)
        lo = min(r[2] for r in sub)
        return {"day": candidate.isoformat(), "high": hi, "low": lo,
                "range": hi - lo, "n_bars": len(sub)}
    return None


def today_range_levels(candles: Sequence[Dict[str, Any]],
                       now: Optional[datetime] = None,
                       bars: int = ORB_BARS, tz=None) -> Optional[Dict[str, Any]]:
    """Opening range = the first `bars` M5 candles of the current broker day
    (Bot 3's ORB slot: 24 × M5 from the UTC day start)."""
    tz = tz or BROKER_TZ
    label = broker_day(now) if now is not None else broker_day()
    rows = []
    for c in candles or []:
        try:
            ms = int(c["time"])
            h, l = float(c["high"]), float(c["low"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(h) and math.isfinite(l)) or h <= 0 or l <= 0 or h < l:
            continue
        day = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone(tz).date()
        if day == label:
            rows.append((ms, h, l))
    rows.sort(key=lambda r: r[0])
    sub = rows[:bars]
    if not sub:
        return None
    hi = max(r[1] for r in sub)
    lo = min(r[2] for r in sub)
    return {"day": label.isoformat(), "high": hi, "low": lo, "range": hi - lo,
            "n_bars": len(sub),
            "locked": len(rows) >= bars}


def asian_range_levels(candles: Sequence[Dict[str, Any]],
                       now: Optional[datetime] = None,
                       range_start_min: int = 0, bars: int = 60,
                       tz=None) -> Optional[Dict[str, Any]]:
    """Asian-session range — the COMBO E strategy (added 2026-09-21).

    Range = the `bars` consecutive M5 candles beginning at `range_start_min`
    minutes past **UTC** midnight of the current UTC date (spec: 00:00-04:55 UTC,
    i.e. 60 bars = 5 h for XAUUSD and 36 bars = 3 h for USDJPY). Every candle
    must be present and exactly 5 minutes apart, otherwise `locked` stays False
    and the caller retries — a partial range must never define an entry level.

    ⚠️ This is a UTC-clock window, unlike `today_range_levels`, which is anchored
    to the 21:00-UTC BROKER day. Do not swap them.
    """
    now = now or utc_now()
    day = now.date()
    step = 5
    end_min = int(range_start_min) + step * int(bars)
    rows: List[tuple] = []
    for c in candles or []:
        try:
            ms = int(c["time"])
            h, l = float(c["high"]), float(c["low"])
        except (KeyError, TypeError, ValueError):
            continue
        # safety: a malformed bar must never define a range (unexpected-data rule)
        if not (math.isfinite(h) and math.isfinite(l)) or h <= 0 or l <= 0 or h < l:
            continue
        ts = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
        if ts.date() != day:
            continue
        minute = ts.hour * 60 + ts.minute
        if int(range_start_min) <= minute < end_min:
            rows.append((minute, h, l))
    rows.sort(key=lambda r: r[0])
    base = {"day": day.isoformat(), "n_bars": len(rows), "locked": False,
            "start_min": int(range_start_min), "end_min": end_min}
    if not rows:
        return {**base, "high": None, "low": None, "range": None}
    complete = (len(rows) == int(bars) and
                all(rows[i + 1][0] - rows[i][0] == step for i in range(len(rows) - 1)))
    hi = max(r[1] for r in rows)
    lo = min(r[2] for r in rows)
    return {**base, "high": hi, "low": lo, "range": hi - lo, "locked": bool(complete)}


def closed_bars(candles: Sequence[Dict[str, Any]],
                now: Optional[datetime] = None, bar_minutes: int = 5,
                start_min: int = 0, end_min: Optional[int] = None,
                tz=None) -> List[Dict[str, Any]]:
    """Every M5 candle that has fully CLOSED at `now`, oldest first.

    A bar stamped `T` covers `T → T + bar_minutes`, so it is only actionable once
    `now >= T + bar_minutes` — entering on a bar that is still forming is the
    look-ahead the whole project forbids. `start_min`/`end_min` bound the bar's
    UTC minute-of-day (the COMBO E entry window).
    """
    now = now or utc_now()
    day = now.date()
    out: List[Dict[str, Any]] = []
    for c in candles or []:
        try:
            ms = int(c["time"])
            cl, h, l = float(c["close"]), float(c["high"]), float(c["low"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(cl) and cl > 0):
            continue
        # NAIVE UTC, the project-wide convention (never mix tz-aware here)
        ts = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).replace(tzinfo=None)
        if ts.date() != day:
            continue
        minute = ts.hour * 60 + ts.minute
        if minute < int(start_min):
            continue
        if end_min is not None and minute >= int(end_min):
            continue
        if ts + timedelta(minutes=int(bar_minutes)) > now:
            continue                                        # still forming
        out.append({"time": ms, "minute": minute, "close": cl, "high": h, "low": l})
    out.sort(key=lambda r: r["time"])
    return out


def last_closed_bar(candles: Sequence[Dict[str, Any]],
                    now: Optional[datetime] = None, bar_minutes: int = 5,
                    start_min: int = 0, end_min: Optional[int] = None,
                    tz=None) -> Optional[Dict[str, Any]]:
    """The most recent fully-CLOSED M5 candle (see `closed_bars`)."""
    rows = closed_bars(candles, now=now, bar_minutes=bar_minutes,
                       start_min=start_min, end_min=end_min, tz=tz)
    return rows[-1] if rows else None


# ===========================================================================
# Logging + atomic state
# ===========================================================================
def setup_logging(name: str, log_dir: Path = None) -> logging.Logger:
    ensure_dirs()
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    try:
        fh = logging.FileHandler(str((log_dir or LOG_DIR) / f"{name}.log"))
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except Exception:
        pass
    return logger


def atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    """Atomic state write (`os.replace`) — never leaves a half file behind."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile("w", delete=False, dir=str(path.parent), suffix=".tmp")
    try:
        with tmp:
            json.dump(payload, tmp, indent=2, default=str)
        os.replace(tmp.name, path)
    except Exception:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
        raise


def load_json(path: Path) -> Optional[Dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        return None
    try:
        with open(p) as f:
            return json.load(f)
    except Exception:
        return None


def demo_order_test_allowed() -> bool:
    """Hard gate for ANY order-placing test: must be explicitly enabled."""
    return os.environ.get("ALLOW_DEMO_ORDER_TEST", "").strip().upper() in ("YES", "TRUE", "1")


def state_file_for(bot_name: str, account_id: str = "", stage: str = "") -> Path:
    """State is scoped by bot name (and account/stage when supplied) so two
    deployments can never contaminate each other."""
    suffix = f"_{account_id}" if account_id else ""
    if stage:
        suffix += f"_{stage}"
    return STATE_DIR / f"state_{bot_name}{suffix}.json"
