#!/usr/bin/env python3
"""atr_gate.py — the ATR(10) volatility gate for the Match-Trader Mask31 bot.

The user's rule, in his own words: *"before entering, check the last 10 candles'
ATR — if it is above a threshold, trade; otherwise skip."*

Measured on the Mask31 book (RESULTS.md §122 part 2), the form that actually
works is the PERCENTILE one: a pair only trades when its ATR(10), read at the
**broker day's first bar** (what the bot can know at placement time), sits at or
above the **q-th percentile of that same pair's trailing 60 daily opening
readings**. Measured effect: OOS funded 52.9% -> 77.0-77.8% at E[days] 59.1 ->
44.8, TRAIN 29.9% -> 35.8-38.8%.

WHY PERCENTILE AND NOT AN ABSOLUTE LEVEL
----------------------------------------
ATR(10) drifts more than 2x across years (XAUUSD opening ATR10 0.68 -> 5.34,
NAS100 signal ATR10 13.8 -> 34.2), so any fixed number is period-specific and
would silently change meaning as the regime moves. The percentile form is
scale-free, so ONE setting covers gold, yen and the index.

WHY THE HISTORY MUST BE PERSISTED
---------------------------------
The broker's candle endpoint returns only ~2,000 M5 bars (~7 days), so a 60-day
percentile cannot be recomputed from candles alone. The bot therefore stores one
float per pair per broker day in its existing state file (see
``state_section``), about 200 numbers per pair at most.

DESIGN RULES (deliberate; keep them if you edit this file)
---------------------------------------------------------
* PURE LOGIC. No network, no broker, no clock, no file I/O, no globals. The bot
  owns the candles and the state file; this module only turns numbers into a
  yes/no decision, which is why it can be tested exhaustively offline.
* FAIL-CLOSED. A missing reading, or fewer than ``min_obs`` prior days, means
  **do not trade**. This mirrors the verified §122 harness, which drops such
  setups rather than assuming.
* CAUSAL. Today's own reading is never part of the history it is judged
  against, and the history is only ever read backwards.
* NO NEW DEPENDENCIES. The percentile is implemented here (linear
  interpolation, i.e. exactly ``numpy.percentile``'s default method), and
  ``test_atr_gate.py`` proves it matches numpy.

DECISION RULE (identical to the verified harness ``mask31_atr_filter.py``)
-------------------------------------------------------------------------
    keep  <=>  atr_today >= percentile(prior opening ATRs[-lookback:], pct)

ENV KNOBS (read once at start-up; all optional)
-----------------------------------------------
    ATR_GATE=1            0 disables the gate entirely (default: 1 = on)
    ATR_GATE_PCT=70       percentile; the measured winner is 70 (80 also works)
    ATR_GATE_N=10         ATR period, in M5 candles
    ATR_GATE_LOOKBACK=60  days of history feeding the percentile
    ATR_GATE_MIN_OBS=20   fewer prior days than this => fail closed

INTEGRATION (3 lines in the bot, at the daily placement step, PER PAIR)
----------------------------------------------------------------------
    cfg  = gate.config_from_env()
    hist = gate.state_section(self.state)
    keep, why = gate.gate_for_day(hist, pair, broker_day, opening_atr, cfg)
    # `keep` False => skip placing BOTH of that pair's slots today.

``gate_for_day`` decides BEFORE it records, which is load-bearing: today's
reading must not be part of the history that judges it.

CANDLES-ONLY (the recommended path — no state file, works on day 1)
------------------------------------------------------------------
    cfg    = gate.config_from_env()
    rows   = client.candles(pair, "M5", now - timedelta(days=100), now)   # ~64 days
    series = gate.opening_atr_series(rows, cfg["n"])     # {broker day: opening ATR10}
    keep, why = gate.decide_series(series, today, cfg)   # today excluded internally
    # `keep` False => skip placing BOTH of that pair's slots today.

Evaluate only AFTER the broker day's first M5 bar has closed (>= 21:05 UTC),
otherwise the reading is the previous day's — a different answer on 4.5-22.7%
of days (see ``opening_atr_series``). Gate that with ``day_is_readable``, or
reuse the bot's placement-retry path: at 21:00:00 the day has no closed bar yet
and a naive gate would skip EVERY day.
"""
from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "DEFAULTS",
    "STATE_KEY",
    "BROKER_TZ_OFFSET_H",
    "config_from_env",
    "describe",
    "true_range",
    "atr",
    "percentile",
    "prior_values",
    "observe",
    "decide",
    "decide_series",
    "day_key",
    "day_is_readable",
    "evaluate",
    "gate_for_day",
    "state_section",
    "broker_day",
    "opening_atr_series",
]

#: Default gate settings. ``pct=70`` is the measured winner; see RESULTS.md §122.
DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "pct": 70.0,
    "n": 10,
    "lookback": 60,
    "min_obs": 20,
}

#: Key of the gate's slice inside the bot's state file.
STATE_KEY = "atr_gate"

#: Symbol key the candles-only path uses to hand a plain {day: atr} series to
#: ``decide`` (which is written against the {symbol: {day: atr}} shape).
_SERIES_KEY = "__series__"

#: Hard cap on stored days per symbol, so the state file stays tiny. Must stay
#: comfortably above ``lookback`` (pruning must never shrink the window).
KEEP_DAYS = 200

#: The bot's broker-day grid: a day starts at 21:00 UTC on the FundingPips
#: Match-Trader server (fixed UTC+3 midnight, no DST) — the same anchor the
#: Mask31 bot already derives its rollover from.
BROKER_TZ_OFFSET_H = 3


# ═══════════════════════════════════════════════════════════════════════════
# 1. config
# ═══════════════════════════════════════════════════════════════════════════

def _flag(env: Dict[str, str], name: str, default: bool) -> bool:
    raw = str(env.get(name, "")).strip().lower()
    if raw == "":
        return default
    return raw not in ("0", "false", "no", "off")


def _number(env: Dict[str, str], name: str, default: float, cast) -> float:
    raw = str(env.get(name, "")).strip()
    if raw == "":
        return default
    try:
        return cast(float(raw))
    except (TypeError, ValueError):
        return default  # a typo must not crash a live bot


def config_from_env(env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Build the gate config from the environment, tolerating junk values."""
    env = os.environ if env is None else env
    return {
        "enabled": _flag(env, "ATR_GATE", DEFAULTS["enabled"]),
        "pct": _number(env, "ATR_GATE_PCT", DEFAULTS["pct"], float),
        "n": int(_number(env, "ATR_GATE_N", DEFAULTS["n"], int)),
        "lookback": int(_number(env, "ATR_GATE_LOOKBACK", DEFAULTS["lookback"], int)),
        "min_obs": int(_number(env, "ATR_GATE_MIN_OBS", DEFAULTS["min_obs"], int)),
    }


def describe(cfg: Dict[str, Any]) -> str:
    """One log line, so the boot log proves which gate is actually running."""
    if not cfg.get("enabled", True):
        return "ATR gate: OFF"
    return (f"ATR gate: p{cfg['pct']:.0f} of last {int(cfg['lookback'])} days "
            f"(ATR{int(cfg['n'])}, min {int(cfg['min_obs'])} obs)")


# ═══════════════════════════════════════════════════════════════════════════
# 2. ATR — the same convention the §122 harness uses
# ═══════════════════════════════════════════════════════════════════════════

def true_range(high: float, low: float, prev_close: float) -> float:
    """Wilder's true range for one bar."""
    return max(high - low, abs(high - prev_close), abs(low - prev_close))


def _hlc(bars: Sequence[Any]) -> Tuple[List[float], List[float], List[float]]:
    """Accept dicts (``h``/``l``/``c`` or ``high``/``low``/``close``) or 3-tuples."""
    hs: List[float] = []
    ls: List[float] = []
    cs: List[float] = []
    for b in bars:
        if isinstance(b, dict):
            if "h" in b or "high" in b:
                hi, lo, cl = (b["h"], b["l"], b["c"]) if "h" in b \
                    else (b["high"], b["low"], b["close"])
            else:  # MT client rows use open/high/low/close explicitly
                hi, lo, cl = b["high"], b["low"], b["close"]
        else:
            hi, lo, cl = b[0], b[1], b[2]
        hs.append(float(hi))
        ls.append(float(lo))
        cs.append(float(cl))
    return hs, ls, cs


def atr(bars: Sequence[Any], n: int = 10) -> Optional[float]:
    """ATR(n) at the LAST bar of ``bars`` (oldest first), or ``None``.

    The window is the last ``n`` bars, and the bar immediately BEFORE the window
    supplies the previous close for the window's first true range — exactly the
    convention the §122 harness uses, where days are concatenated into one
    continuous series and never reset. (When the window starts at the very first
    bar, and there is no earlier close, the harness falls back to an expanding
    mean; a live bot always has prior bars, so this needs ``n + 1`` bars and
    returns ``None`` otherwise. Both agree wherever both are defined.)

    For the gate, pass the bars ending at the **broker day's first closed M5
    bar**, so the reading is the placement-time one and never the fill bar.
    """
    n = int(n)
    if n <= 0 or len(bars) < n + 1:
        return None
    hs, ls, cs = _hlc(bars)
    total = 0.0
    for i in range(len(cs) - n, len(cs)):
        total += true_range(hs[i], ls[i], cs[i - 1])
    return total / float(n)


# ═══════════════════════════════════════════════════════════════════════════
# 3. the percentile gate
# ═══════════════════════════════════════════════════════════════════════════

def percentile(values: Sequence[float], q: float) -> Optional[float]:
    """Percentile with linear interpolation — ``numpy.percentile``'s default.

    Implemented here so the gate adds no dependency to the bot; the test suite
    checks it against numpy over random data and across q = 0..100.
    """
    vals = sorted(float(v) for v in values)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    q = min(100.0, max(0.0, float(q)))
    pos = (q / 100.0) * (len(vals) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


def _norm_day(day: Any) -> Any:
    """Normalise a date-like to the broker-day label it stands for.

    ``datetime`` is a subclass of ``date`` but ``str(datetime)`` carries a time
    ("2026-09-25 00:00:00"), which would sort AFTER "2026-09-25" and quietly
    let today count as its own prior day. All day handling goes through here so
    strings, ``date`` and ``datetime`` inputs behave identically.
    """
    return day.date() if isinstance(day, datetime) else day


def prior_values(history: Dict[str, Dict[str, float]], symbol: str,
                 day: Any, lookback: int) -> List[float]:
    """That symbol's opening ATRs on days STRICTLY BEFORE ``day``.

    Day keys are stored as sortable strings (ISO ``YYYY-MM-DD`` is what the
    broker-day label gives us), so lexicographic order is chronological order.
    Only the most recent ``lookback`` days feed the percentile — same as the
    verified harness (``[-PCT_W:]``).
    """
    days = history.get(symbol)
    if not isinstance(days, dict):
        return []
    keys = sorted(k for k in days if str(k) < str(day))
    if lookback and int(lookback) > 0:
        keys = keys[-int(lookback):]
    out: List[float] = []
    for k in keys:
        try:
            out.append(float(days[k]))
        except (TypeError, ValueError):
            continue
    return out


def observe(history: Dict[str, Dict[str, float]], symbol: str, day: Any,
            value: Optional[float]) -> Dict[str, Dict[str, float]]:
    """Record today's opening ATR. Idempotent per (symbol, day).

    Call this AFTER ``decide`` — see ``gate_for_day``, which gets the order
    right for you.
    """
    if value is None:
        return history
    days = history.get(symbol)
    if not isinstance(days, dict):
        days = history[symbol] = {}
    days[str(_norm_day(day))] = float(value)
    if len(days) > KEEP_DAYS:
        for k in sorted(days)[:len(days) - KEEP_DAYS]:
            del days[k]
    return history


def decide(history: Dict[str, Dict[str, float]], symbol: str, day: Any,
           value: Optional[float], cfg: Dict[str, Any]) -> Tuple[bool, str]:
    """``(keep, reason)`` — the whole decision, with a log/Telegram-friendly why."""
    if not cfg.get("enabled", True):
        return True, "gate off"
    min_obs = int(cfg.get("min_obs", DEFAULTS["min_obs"]))
    pct = float(cfg.get("pct", DEFAULTS["pct"]))
    if value is None:
        return False, "no ATR reading -> skip"
    prior = prior_values(history, symbol, _norm_day(day),
                         cfg.get("lookback", DEFAULTS["lookback"]))
    if len(prior) < min_obs:
        return False, f"only {len(prior)} prior days (<{min_obs}) -> skip"
    thr = percentile(prior, pct)
    if thr is None:
        return False, "no threshold -> skip"
    if float(value) >= thr:
        return True, f"atr {float(value):.6g} >= p{pct:.0f} {thr:.6g} (n={len(prior)})"
    return False, f"atr {float(value):.6g} < p{pct:.0f} {thr:.6g} (n={len(prior)}) -> skip"


def evaluate(history: Dict[str, Dict[str, float]], day: Any,
             readings: Dict[str, Optional[float]],
             cfg: Dict[str, Any]) -> Dict[str, Tuple[bool, str]]:
    """``{symbol: (keep, reason)}`` for one broker day. Read-only: records nothing."""
    return {s: decide(history, s, day, v, cfg) for s, v in readings.items()}


def gate_for_day(history: Dict[str, Dict[str, float]], symbol: str, day: Any,
                 value: Optional[float],
                 cfg: Dict[str, Any]) -> Tuple[bool, str]:
    """Decide, THEN record. Use this in the bot — the order is load-bearing:
    today's reading must not be part of the history that judges it.

    Safe to call repeatedly for the same day (a placement retry): ``observe`` is
    idempotent and ``prior_values`` excludes the day itself, so the answer
    cannot drift within the day.
    """
    keep, why = decide(history, symbol, day, value, cfg)
    observe(history, symbol, day, value)
    return keep, why


def broker_day(ts: Any, offset_hours: float = BROKER_TZ_OFFSET_H) -> str:
    """The broker-day label for a candle timestamp (ms epoch) or datetime.

    Sortable ``YYYY-MM-DD``, so lexicographic order is chronological order and
    it is safe to persist in JSON and compare with ``<``.
    """
    if isinstance(ts, datetime):
        dt = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
    else:
        dt = datetime.fromtimestamp(float(ts) / 1000.0, tz=timezone.utc)
    return (dt + timedelta(hours=float(offset_hours))).date().isoformat()


def _num(row: Any, key: str) -> Optional[float]:
    """Read one numeric field from a candle row, or None if absent/unusable."""
    v = row.get(key) if isinstance(row, dict) else None
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def opening_atr_series(rows: Sequence[Any], n: int = 10,
                       offset_hours: float = BROKER_TZ_OFFSET_H) -> Dict[str, float]:
    """``{broker_day: ATR(n) at that day's FIRST M5 bar}`` from candle rows.

    ``rows`` are the Match-Trader client's dicts — ``time`` (ms epoch),
    ``high``/``low``/``close`` — oldest first; rows with a missing field are
    skipped rather than fabricating a bar.

    This is the placement-time reading, and it INCLUDES the first bar's own
    true range, so the bot must only evaluate the gate once that bar has closed
    (>= 21:05 UTC). That is not cosmetic: measured on the live account, using
    the previous day's last bar instead flips 4.5-22.7% of daily decisions.

    MEASURED (2026-09-24, live FundingPips): the candle endpoint serves ~17.5k
    M5 bars capped at ~90 calendar days = **64-65 broker days**, so this series
    alone carries the full 60-day lookback and the gate needs NO persisted
    state — which also means it cannot spend its first 20 days failing closed.
    """
    bars: List[Tuple[float, float, float]] = []
    first_idx: Dict[str, int] = {}
    for r in rows:
        if not isinstance(r, dict) or r.get("time") is None:
            continue
        h, l, c = _num(r, "high"), _num(r, "low"), _num(r, "close")
        if h is None or l is None or c is None:
            continue
        first_idx.setdefault(broker_day(r["time"], offset_hours), len(bars))
        bars.append((h, l, c))
    out: Dict[str, float] = {}
    for day, i in first_idx.items():
        v = atr(bars[:i + 1], n)
        if v is not None:
            out[day] = v
    return out


def day_key(series: Dict[str, float], day: Any) -> Optional[str]:
    """The series key for ``day``, or None if that day has no reading.

    Tolerant on purpose: callers pass either an ISO string or a
    ``datetime.date`` (the live bot's `_broker_day()` returns a date), and a
    plain ``series.get(day)`` would silently return None for a date — which
    would make the gate fail closed on EVERY day instead of erroring.
    """
    key = str(_norm_day(day))
    if key in series:
        return key
    return None


def decide_series(series: Dict[str, float], day: Any,
                  cfg: Dict[str, Any]) -> Tuple[bool, str]:
    """Decide straight from ``opening_atr_series`` output — the candles-only,
    no-state-file path. Today is automatically excluded from its own history."""
    key = day_key(series, day)
    return decide({_SERIES_KEY: series}, _SERIES_KEY, _norm_day(day),
                  None if key is None else series[key], cfg)


def day_is_readable(series: Dict[str, float], day: Any) -> bool:
    """True once the broker day's FIRST M5 bar has closed.

    ⚠️ THE ROLLOVER TRAP. The bot places its day's orders right at the 21:00 UTC
    rollover, but at 21:00:00 the new broker day has no closed bar yet, so it is
    absent from ``series`` and ``decide_series`` returns "no ATR reading -> skip".
    A bot that evaluates too early therefore skips EVERY day — silently, and in
    the safe direction, which is exactly why it would go unnoticed.

    So: evaluate and place only once this returns True (>= 21:05 UTC), or reuse
    the bot's existing placement-retry path to re-attempt a few minutes later.
    """
    return day_key(series, day) is not None


def state_section(state: Dict[str, Any]) -> Dict[str, Dict[str, float]]:
    """The gate's slice of the bot's state file, created on demand.

    Shape: ``state["atr_gate"]["history"][symbol][day] = atr10`` — a small,
    human-readable, JSON-safe dict that survives restarts (and therefore the
    Railway volume).
    """
    sec = state.get(STATE_KEY)
    if not isinstance(sec, dict):
        sec = state[STATE_KEY] = {}
    hist = sec.get("history")
    if not isinstance(hist, dict):
        hist = sec["history"] = {}
    return hist
