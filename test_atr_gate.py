#!/usr/bin/env python3
"""Offline tests for atr_gate.py — no network, no broker, no state file.

The gate is the whole decision the Mask31 bot makes about WHETHER a pair trades
on a given broker day, so every branch is pinned here: the ATR convention, the
percentile vs numpy, fail-closed behaviour on missing/short history, the
causality rule (today never judges itself), the lookback window, the off switch,
and — the one that matters most — agreement with the §122 harness decisions that
produced the measured result.

Run:  python3 test_atr_gate.py     (no pytest needed; also runs under pytest)
"""
from __future__ import annotations

import json
import math
import random
from datetime import date, datetime, timedelta, timezone

import atr_gate as G

try:                      # numpy is present in the research env, not required live
    import numpy as np
except ImportError:       # pragma: no cover
    np = None


# ── runner: self-contained, no pytest (matches the repo's other suites) ────

PASS, FAIL = 0, 0


class _Approx:
    """A minimal ``pytest.approx`` stand-in — same defaults, no dependency."""

    def __init__(self, expected, rel=1e-6, abs_=1e-12):
        self.expected = float(expected)
        self.rel = rel
        self.abs_ = abs_

    def __eq__(self, other):
        if isinstance(other, _Approx):
            return abs(self.expected - other.expected) <= \
                max(self.abs_, self.rel * max(1.0, abs(self.expected)))
        try:
            o = float(other)
        except (TypeError, ValueError):
            return NotImplemented
        return abs(o - self.expected) <= \
            max(self.abs_, self.rel * max(1.0, abs(self.expected)))

    def __repr__(self):
        return f"approx({self.expected!r})"


def approx(expected, rel=1e-6, abs=1e-12):
    return _Approx(expected, rel=rel, abs_=abs)


# ── helpers ────────────────────────────────────────────────────────────────

def _bars(closes, spread=1.0, highs=None, lows=None):
    """Bars from closes with a fixed range, or explicit highs/lows."""
    out = []
    for i, c in enumerate(closes):
        h = c + spread / 2.0 if highs is None else highs[i]
        l = c - spread / 2.0 if lows is None else lows[i]
        out.append((h, l, c))
    return out


def _bench(n=200, seed=7, lo=0.5, hi=5.0):
    """A deterministic synthetic opening-ATR series (n 'days')."""
    rng = random.Random(seed)
    return [rng.uniform(lo, hi) for _ in range(n)]


def _days(n, start=date(2020, 1, 1)):
    return [(start + timedelta(days=i)).isoformat() for i in range(n)]


def _history(series):
    """history dict for a synthetic series (day labels d000, d001, ...)."""
    out: dict = {}
    for lab, v in zip(_days(len(series)), series):
        G.observe(out, "XAUUSD", lab, v)
    return out


def _harness_keep(series, idx, q, lookback=60, min_obs=20):
    """Transcribed from mask31_atr_filter.apply_filter (percentile branch).

    hist = [oa[sym][x] for x in labels if x < lab ...][-PCT_W:]
    ok   = len(hist) >= PCT_MIN and v >= np.percentile(hist, q)
    """
    hist = list(series[:idx])[-lookback:]
    if len(hist) < min_obs:
        return False
    return series[idx] >= float(np.percentile(hist, q))


# ═══════════════════════════════════════════════════════════════════════════
# 1. ATR
# ═══════════════════════════════════════════════════════════════════════════

def test_atr_is_the_mean_true_range_of_the_last_n_bars():
    # closes step by 0.5, range always 1.0, so every TR that has a previous
    # close inside the series is exactly 1.0 (|h - prev_close| = 1.0).
    closes = [10.0 + 0.5 * i for i in range(12)]
    assert G.atr(_bars(closes), n=10) == approx(1.0)


def test_atr_uses_the_previous_close_for_the_first_bar_in_the_window():
    """A gap into the window must be seen — this is what makes it causal."""
    gap = [(100.0, 99.0, 99.0)]                      # previous close = 99
    body = _bars([10.0 + 0.5 * i for i in range(10)])
    v = G.atr(gap + body, n=10)
    # the window's first bar is (h=10.5, l=9.5, c=10.0), so against prev close
    # 99 its TR is max(1.0, 88.5, 89.5) = 89.5; the other nine are 1.0 each.
    assert G.true_range(10.5, 9.5, 99.0) == 89.5     # pins the arithmetic
    assert v == approx((89.5 + 9 * 1.0) / 10.0) == approx(9.85)


def test_atr_needs_the_previous_close():
    bars = _bars([10.0 + 0.5 * i for i in range(11)])
    assert G.atr(bars, n=10) is not None             # 11 bars = window + 1
    assert G.atr(bars[:10], n=10) is None            # no previous close
    assert G.atr([], n=10) is None
    assert G.atr(bars, n=0) is None
    assert G.atr(bars, n=99) is None


def test_atr_accepts_dict_and_tuple_bars():
    closes = [10.0 + 0.5 * i for i in range(12)]
    tup = _bars(closes)
    dic = [{"h": h, "l": l, "c": c} for h, l, c in tup]
    long_ = [{"high": h, "low": l, "close": c} for h, l, c in tup]
    assert G.atr(tup, 10) == G.atr(dic, 10) == G.atr(long_, 10)


def test_atr_matches_the_122_harness_formula():
    """The harness concatenates days and takes a causal rolling SMA of TR; on a
    continuous series the last-bar value must be identical to ours."""
    def harness_last(bars, n):
        hs = [b[0] for b in bars]
        ls = [b[1] for b in bars]
        cs = [b[2] for b in bars]
        prev = [cs[0]] + cs[:-1]
        tr = [max(hs[i] - ls[i], abs(hs[i] - prev[i]), abs(ls[i] - prev[i]))
              for i in range(len(cs))]
        csum = [0.0]
        for t in tr:
            csum.append(csum[-1] + t)
        i = len(cs) - 1
        return (csum[i + 1] - csum[i + 1 - n]) / float(n)

    rng = random.Random(11)
    for _ in range(50):
        px = 100.0
        closes = []
        for _ in range(40):
            px += rng.uniform(-1.5, 1.5)
            closes.append(px)
        bars = _bars(closes, spread=2.0)
        assert G.atr(bars, 10) == approx(harness_last(bars, 10))


# ═══════════════════════════════════════════════════════════════════════════
# 2. percentile
# ═══════════════════════════════════════════════════════════════════════════

def test_percentile_matches_numpy():
    if np is None:
        return          # numpy is dev-only; the gate itself needs none
    rng = random.Random(3)
    for _ in range(30):
        vals = [rng.uniform(0.1, 9.0) for _ in range(rng.choice([5, 20, 59, 60]))]
        for q in (0, 10, 25, 40, 50, 60, 70, 75, 80, 90, 100, 63.5):
            assert G.percentile(vals, q) == approx(
                float(np.percentile(vals, q)), rel=1e-12, abs=1e-12)


def test_percentile_edge_cases():
    assert G.percentile([], 70) is None
    assert G.percentile([4.2], 70) == 4.2
    assert G.percentile([1.0, 2.0], 50) == approx(1.5)
    assert G.percentile([3.0, 1.0, 2.0], 0) == 1.0        # sorts internally
    assert G.percentile([3.0, 1.0, 2.0], 100) == 3.0
    assert G.percentile([1.0, 2.0, 3.0], 70) == approx(2.4)
    # out-of-range q is clamped rather than raising
    assert G.percentile([1.0, 2.0, 3.0], 250) == 3.0


# ═══════════════════════════════════════════════════════════════════════════
# 3. the gate decision
# ═══════════════════════════════════════════════════════════════════════════

def test_gate_fails_closed_with_no_history():
    """No history at all must SKIP, not trade — the honest default."""
    keep, why = G.decide({}, "XAUUSD", "2020-06-01", 99.0, dict(G.DEFAULTS))
    assert keep is False
    assert "0 prior days" in why


def test_gate_fails_closed_below_min_obs():
    cfg = dict(G.DEFAULTS)
    for have in range(cfg["min_obs"]):                 # 0 .. 19
        hist = _history(_bench(have) or [1.0])
        if have == 0:
            hist = {}
        keep, why = G.decide(hist, "XAUUSD", _days(120)[have], 999.0, cfg)
        assert keep is False, f"{have} prior days must fail closed"


def test_gate_decides_at_exactly_min_obs():
    cfg = dict(G.DEFAULTS)
    series = _bench(cfg["min_obs"])
    hist = _history(series)
    # a huge reading is above any percentile of these -> keep
    keep, why = G.decide(hist, "XAUUSD", _days(120)[cfg["min_obs"]], 1e6, cfg)
    assert keep is True and "1e+06" in why
    # a tiny reading is below -> skip
    keep, _ = G.decide(hist, "XAUUSD", _days(120)[cfg["min_obs"]], 1e-6, cfg)
    assert keep is False


def test_gate_keeps_at_the_threshold_and_skips_just_below():
    cfg = dict(G.DEFAULTS)
    hist = _history([1.0] * 30)
    day = _days(120)[30]
    thr = G.percentile([1.0] * 30, cfg["pct"])
    keep, _ = G.decide(hist, "XAUUSD", day, thr, cfg)
    assert keep is True, "the rule is >= the threshold"
    keep, why = G.decide(hist, "XAUUSD", day, math.nextafter(thr, 0.0), cfg)
    assert keep is False and "skip" in why


def test_gate_ignores_todays_own_reading():
    """Today's value must never be part of the history that judges it."""
    cfg = dict(G.DEFAULTS)
    series = _bench(40)
    hist = _history(series)
    day = _days(120)[40]
    before, _ = G.decide(hist, "XAUUSD", day, 1e9, cfg)
    G.observe(hist, "XAUUSD", day, 1e9)                # now today IS stored
    after, _ = G.decide(hist, "XAUUSD", day, 1e9, cfg)
    assert before == after, "recording today must not change today's own verdict"
    assert len(G.prior_values(hist, "XAUUSD", day, 60)) == 40


def test_gate_is_off_when_disabled():
    """ATR_GATE=0 is the rollback switch: it must keep everything, even with no
    history at all."""
    cfg = G.config_from_env({"ATR_GATE": "0"})
    assert cfg["enabled"] is False
    keep, why = G.decide({}, "XAUUSD", "2020-06-01", None, cfg)
    assert keep is True and "off" in why


def test_gate_only_uses_the_last_lookback_days():
    """40 old huge days + 20 recent small ones: the window decides the verdict."""
    series = [100.0] * 40 + [1.0] * 20               # 60 prior days in total
    hist = _history(series)
    day = _days(200)[60]
    wide = G.prior_values(hist, "XAUUSD", day, 60)
    tight = G.prior_values(hist, "XAUUSD", day, 20)
    assert len(wide) == 60 and max(wide) == 100.0, "the wide window sees them"
    assert len(tight) == 20 and max(tight) == 1.0, "the tight window does not"
    # 40 of 60 = 67% of the wide window is 100.0 -> p70 = 100.0 -> skip
    assert G.decide(hist, "XAUUSD", day, 1.0,
                    dict(G.DEFAULTS, lookback=60))[0] is False
    # the tight window is 20 x 1.0 -> p70 = 1.0 -> keep
    assert G.decide(hist, "XAUUSD", day, 1.0,
                    dict(G.DEFAULTS, lookback=20))[0] is True


def test_gate_skips_when_there_is_no_reading():
    """A missing ATR (thin candles, no data) is a skip, mirroring the harness's
    `v is None -> ok = False`."""
    cfg = dict(G.DEFAULTS)
    hist = _history(_bench(60))
    keep, why = G.decide(hist, "XAUUSD", _days(120)[60], None, cfg)
    assert keep is False and "no ATR reading" in why


def test_gate_is_per_symbol():
    """Each pair is judged against its OWN history — the whole point of the
    scale-free percentile form (gold, yen and the index never share a scale)."""
    cfg = dict(G.DEFAULTS)
    hist = {}
    for lab, v in zip(_days(40), [1.0] * 40):
        G.observe(hist, "XAUUSD", lab, v)
    for lab, v in zip(_days(40), [50.0] * 40):
        G.observe(hist, "USDJPY", lab, v)
    day = _days(120)[40]
    assert G.decide(hist, "XAUUSD", day, 2.0, cfg)[0] is True
    assert G.decide(hist, "USDJPY", day, 2.0, cfg)[0] is False


def test_gate_for_day_decides_before_it_records_and_is_idempotent():
    cfg = dict(G.DEFAULTS)
    series = _bench(30)
    hist = _history(series)
    day = _days(120)[30]
    first = G.gate_for_day(hist, "XAUUSD", day, 1e9, cfg)
    assert first[0] is True
    for _ in range(5):                                  # placement retries
        assert G.gate_for_day(hist, "XAUUSD", day, 1e9, cfg) == first
    assert len(hist["XAUUSD"]) == 31                    # recorded exactly once
    # and the reading is still excluded from its own history
    assert len(G.prior_values(hist, "XAUUSD", day, 60)) == 30


def test_evaluate_maps_every_symbol_and_records_nothing():
    cfg = dict(G.DEFAULTS)
    hist = _history(_bench(30))
    hist["hist_len_before"] = len(hist["XAUUSD"])
    day = _days(120)[30]
    out = G.evaluate(hist, day, {"XAUUSD": 1e9, "NAS100": None}, cfg)
    assert out["XAUUSD"][0] is True
    assert out["NAS100"][0] is False
    assert len(hist["XAUUSD"]) == 30, "evaluate must be read-only"


# ═══════════════════════════════════════════════════════════════════════════
# 4. agreement with the verified §122 harness  (the test that matters most)
# ═══════════════════════════════════════════════════════════════════════════

def test_gate_reproduces_the_122_harness_decisions():
    if np is None:
        return          # numpy is dev-only; the gate itself needs none
    """Walk a synthetic 90-day series and require byte-for-byte agreement with a
    direct transcription of the driver's percentile branch — including the
    fail-closed days before min_obs is reached."""
    for seed in (1, 2, 3, 4):
        series = _bench(90, seed=seed)
        hist = {}
        days = _days(90)
        for i, lab in enumerate(days):
            for q in (50, 60, 70, 80):
                cfg = dict(G.DEFAULTS, pct=float(q))
                got = G.decide(hist, "XAUUSD", lab, series[i], cfg)[0]
                assert got == _harness_keep(series, i, q), (
                    f"seed={seed} day={i} q={q} gate={got}")
            G.observe(hist, "XAUUSD", lab, series[i])


def test_gate_kept_share_is_in_the_measured_ballpark():
    if np is None:
        return          # numpy is dev-only; the gate itself needs none
    """Sanity: a p70 gate on stationary data keeps roughly the top 30% of days."""
    series = _bench(400, seed=5)
    hist = {}
    kept = 0
    for i, lab in enumerate(_days(400)):
        if G.gate_for_day(hist, "XAUUSD", lab, series[i], dict(G.DEFAULTS))[0]:
            kept += 1
    share = 100.0 * kept / 400
    assert 22.0 <= share <= 40.0, f"p70 kept {share:.1f}% of days"


# ═══════════════════════════════════════════════════════════════════════════
# 5. state and config plumbing
# ═══════════════════════════════════════════════════════════════════════════

def test_history_prunes_but_never_below_the_lookback_window():
    hist = {}
    for lab, v in zip(_days(400), _bench(400)):
        G.observe(hist, "XAUUSD", lab, v)
    assert len(hist["XAUUSD"]) == G.KEEP_DAYS
    assert G.KEEP_DAYS > G.DEFAULTS["lookback"] * 2, "pruning must not shrink the window"
    newest = _days(400)[-1]
    assert newest in hist["XAUUSD"], "pruning keeps the NEWEST days"


def test_history_round_trips_through_json():
    hist = {}
    for lab, v in zip(_days(30), _bench(30)):
        G.observe(hist, "XAUUSD", lab, v)
    state = {"atr_gate": {"history": hist}, "other": 1}
    again = json.loads(json.dumps(state))
    assert again["atr_gate"]["history"] == hist
    day = _days(120)[30]
    assert (G.decide(again["atr_gate"]["history"], "XAUUSD", day, 1e9, dict(G.DEFAULTS))
            == G.decide(hist, "XAUUSD", day, 1e9, dict(G.DEFAULTS)))


def test_observe_ignores_a_missing_reading_and_is_idempotent():
    hist = {}
    assert G.observe(hist, "XAUUSD", "2020-01-01", None) == {}
    G.observe(hist, "XAUUSD", "2020-01-01", 1.5)
    G.observe(hist, "XAUUSD", "2020-01-01", 1.5)
    assert hist == {"XAUUSD": {"2020-01-01": 1.5}}


def test_state_section_creates_and_reuses_the_gate_slice():
    state: dict = {}
    hist = G.state_section(state)
    assert state["atr_gate"]["history"] == {}
    G.observe(hist, "XAUUSD", "2020-01-01", 1.5)
    assert G.state_section(state) is hist, "must reuse, never clobber"
    # a corrupted/legacy state file is repaired rather than crashing
    broken = {"atr_gate": "nonsense"}
    assert G.state_section(broken) == {}
    assert broken["atr_gate"]["history"] == {}


def test_config_defaults_are_the_measured_pct70_winner():
    """Tripwire: the shipped default must stay the config §122 measured
    (pct70, ATR10, 60-day lookback, 20-obs floor). A silent change here would
    change live behaviour without changing any test."""
    cfg = G.config_from_env({})
    assert cfg == {"enabled": True, "pct": 70.0, "n": 10,
                   "lookback": 60, "min_obs": 20}


def test_config_overrides_and_junk_values():
    cfg = G.config_from_env({"ATR_GATE": "0", "ATR_GATE_PCT": "80",
                             "ATR_GATE_N": "14", "ATR_GATE_LOOKBACK": "120",
                             "ATR_GATE_MIN_OBS": "30"})
    assert cfg == {"enabled": False, "pct": 80.0, "n": 14,
                   "lookback": 120, "min_obs": 30}
    assert G.config_from_env({"ATR_GATE": "false"})["enabled"] is False
    assert G.config_from_env({"ATR_GATE": "yes"})["enabled"] is True
    # junk must not crash a live bot — fall back to the default
    junk = G.config_from_env({"ATR_GATE_PCT": "high", "ATR_GATE_N": "",
                              "ATR_GATE_LOOKBACK": "abc", "ATR_GATE_MIN_OBS": "x"})
    assert junk == G.config_from_env({})


def test_describe_proves_the_gate_is_on_in_the_boot_log():
    assert "OFF" in G.describe(G.config_from_env({"ATR_GATE": "0"}))
    line = G.describe(G.config_from_env({}))
    assert "p70" in line and "60" in line and "ATR10" in line


# ═══════════════════════════════════════════════════════════════════════════
# 6. the candles-only path (no state file needed)
# ═══════════════════════════════════════════════════════════════════════════

def _mt_rows(start_utc, n_days, per_day=20, px0=100.0, step=0.5, spread=1.0):
    """Match-Trader-shaped candle rows: `time` is a ms epoch, oldest first.

    Emits ``per_day`` M5 bars per broker day, the first at 21:00 UTC, so each
    calendar-day step of ``start_utc`` lands squarely inside ONE broker day.
    """
    rows, px = [], px0
    for d in range(n_days):
        t = start_utc + timedelta(days=d)
        for _ in range(per_day):
            rows.append({"time": int(t.timestamp() * 1000),
                         "high": px + spread / 2.0, "low": px - spread / 2.0,
                         "close": px})
            t += timedelta(minutes=5)
            px += step
    return rows


def _ref_first_bar_atr(bars, idx, n):
    """Independent reference: ATR(n) at `bars[idx]`, straight from the definition."""
    trs = []
    for i in range(idx - n + 1, idx + 1):
        h, l, _ = bars[i]
        pc = bars[i - 1][2]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / float(n)


def test_broker_day_flips_at_2100_utc():
    before = datetime(2026, 9, 24, 20, 55, tzinfo=timezone.utc)
    after = datetime(2026, 9, 24, 21, 0, tzinfo=timezone.utc)
    assert G.broker_day(before) == "2026-09-24"
    assert G.broker_day(after) == "2026-09-25", "21:00 UTC starts the next broker day"
    assert G.broker_day(before.replace(tzinfo=None)) == "2026-09-24", "naive == UTC"
    ms = int(datetime(2026, 9, 24, 21, 5, tzinfo=timezone.utc).timestamp() * 1000)
    assert G.broker_day(ms) == "2026-09-25"
    assert G.broker_day(0) == "1970-01-01"


def test_opening_atr_series_groups_by_broker_day_and_fails_closed_on_day_one():
    """Three broker days of 20 bars: the first day has no earlier close, so it
    yields no reading rather than a fabricated one."""
    start = datetime(2026, 9, 22, 21, 0, tzinfo=timezone.utc)
    rows = _mt_rows(start, 3)                    # 3 broker days x 20 bars
    series = G.opening_atr_series(rows, 10)
    assert set(series) == {"2026-09-24", "2026-09-25"}
    bars = [(r["high"], r["low"], r["close"]) for r in rows]
    assert series["2026-09-24"] == approx(_ref_first_bar_atr(bars, 20, 10))
    assert series["2026-09-25"] == approx(_ref_first_bar_atr(bars, 40, 10))
    # these synthetic bars have no gap, so every TR is the 1.0 range
    assert series["2026-09-24"] == approx(1.0)
    assert series["2026-09-25"] == approx(1.0)


def test_opening_atr_series_carries_the_previous_close_across_the_boundary():
    """The reading is continuous across the 21:00 UTC rollover — day 2's first
    bar is measured against day 1's LAST close, exactly like the harness's
    concatenated series."""
    start = datetime(2026, 9, 22, 21, 0, tzinfo=timezone.utc)
    rows = _mt_rows(start, 2, per_day=12)
    for r in rows[12:]:                       # day 2 gaps 50 points higher
        r["high"] += 50.0
        r["low"] += 50.0
        r["close"] += 50.0
    series = G.opening_atr_series(rows, 10)
    bars = [(r["high"], r["low"], r["close"]) for r in rows]
    assert series["2026-09-24"] == approx(_ref_first_bar_atr(bars, 12, 10))
    assert series["2026-09-24"] > 5.0, "the overnight gap must be visible"


def test_opening_atr_series_skips_unusable_rows():
    start = datetime(2026, 9, 22, 21, 0, tzinfo=timezone.utc)
    rows = _mt_rows(start, 2)
    junk = [{"time": None, "high": 1.0, "low": 1.0, "close": 1.0},
            {"time": 10, "high": None, "low": 1.0, "close": 1.0},
            {"time": 10, "high": 1.0, "low": None, "close": 1.0},
            {"time": 10, "high": 1.0, "low": 1.0, "close": None},
            {"time": 10, "high": "x", "low": 1.0, "close": 1.0}]
    clean = G.opening_atr_series(rows, 10)
    assert G.opening_atr_series(rows + junk, 10) == clean
    assert set(clean) == {"2026-09-24"}
    assert G.opening_atr_series([], 10) == {}
    assert G.opening_atr_series(rows, 10, offset_hours=0) != clean


def test_decide_series_excludes_today_and_fails_closed():
    cfg = dict(G.DEFAULTS)
    labs = _days(200)
    series = {lab: v for lab, v in zip(labs[:40], _bench(40))}
    today = labs[40]
    # no reading for today at all -> skip
    assert G.decide_series(series, today, cfg)[0] is False
    # a big reading on a 40-day window -> keep, and today is NOT counted in it
    series[today] = 1e9
    keep, why = G.decide_series(series, today, cfg)
    assert keep is True and "n=40" in why
    # a tiny reading -> skip
    series[today] = 1e-9
    assert G.decide_series(series, today, cfg)[0] is False
    # too few prior days -> fail closed even for a huge reading
    tiny = {lab: 1.0 for lab in labs[:5]}
    tiny[labs[5]] = 1e9
    assert G.decide_series(tiny, labs[5], cfg)[0] is False
    # and the off switch still wins over everything
    assert G.decide_series({}, "2026-01-01",
                           G.config_from_env({"ATR_GATE": "0"}))[0] is True


def test_day_is_readable_guards_the_rollover_trap():
    """At 21:00:00 the new broker day has no closed bar, so the gate would skip
    EVERY day if the bot evaluated it that early. `day_is_readable` is the guard
    the integration must use."""
    start = datetime(2026, 9, 22, 21, 0, tzinfo=timezone.utc)
    rows = _mt_rows(start, 3)
    series = G.opening_atr_series(rows, 10)
    today = max(series)
    assert G.day_is_readable(series, today) is True
    assert G.day_is_readable(series, "2026-09-26") is False, "tomorrow is not there yet"
    assert G.day_is_readable({}, "2026-09-26") is False
    # and the failure mode this prevents: evaluating the not-yet-started day
    # returns a SKIP, i.e. an entire day silently not traded
    assert G.decide_series(series, "2026-09-26", dict(G.DEFAULTS))\
        == (False, "no ATR reading -> skip")


def test_day_may_be_a_date_object_not_just_a_string():
    """The live bot's `_broker_day()` returns a `datetime.date`, while the
    series is keyed by ISO strings. A plain `series.get(day)` would return None
    for a date and make the gate fail closed on EVERY day — silently, in the
    safe direction, which is the worst kind of bug."""
    cfg = dict(G.DEFAULTS)
    labs = _days(60)
    series = {lab: v for lab, v in zip(labs, _bench(60, seed=4))}
    today = date.fromisoformat(labs[-1])
    assert G.day_key(series, today) == labs[-1]
    assert G.day_is_readable(series, today) is True
    as_str = G.decide_series(series, labs[-1], cfg)
    as_date = G.decide_series(series, today, cfg)
    assert as_str == as_date, "a date and its ISO string must agree"
    assert as_date != (False, "no ATR reading -> skip")
    # and a day with no reading is still not readable, date or string
    assert G.day_is_readable(series, date(2030, 1, 1)) is False
    assert G.decide_series(series, date(2030, 1, 1), cfg)[0] is False
    # a naive datetime works too (mid-session reads)
    assert G.day_key(series, datetime.fromisoformat(labs[-1])) == labs[-1]


def test_candles_only_path_agrees_with_the_state_file_path():
    """The two integration styles must be the same gate: a series fed straight
    in, versus one accumulated day by day through `observe`."""
    cfg = dict(G.DEFAULTS)
    labs = _days(80)
    series = {lab: v for lab, v in zip(labs, _bench(80, seed=9))}
    hist = {}
    for lab in labs[:70]:
        G.observe(hist, "XAUUSD", lab, series[lab])
    for day in labs[70:]:
        a = G.decide_series(series, day, cfg)
        b = G.decide(hist, "XAUUSD", day, series[day], cfg)
        assert a == b, f"paths disagree on {day}"
        G.observe(hist, "XAUUSD", day, series[day])


def main() -> int:
    """Run every test_* function here; returns 0 when all pass."""
    global PASS, FAIL
    tests = [fn for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    for fn in tests:
        try:
            fn()
            PASS += 1
            print(f"  \u2705 {fn.__name__}")
        except AssertionError as e:
            FAIL += 1
            print(f"  \u274c {fn.__name__}  {e}")
        except Exception as e:                       # noqa: BLE001
            FAIL += 1
            print(f"  \u274c {fn.__name__}  {type(e).__name__}: {e}")
    total = PASS + FAIL
    print(f"\n{'=' * 60}\n{100 * PASS / total if total else 0:.0f}% pass — "
          f"{PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
