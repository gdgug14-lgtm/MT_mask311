#!/usr/bin/env python3
"""mt_preflight.py — §119 live preflight for the ★ FB Winner Strategy MT port
(3× X-J-N + 2 ORB @0.25×, RISK_PCT 1.0%, DAY_SETUP_CAP 2; §179/§180).

READ-ONLY + (explicitly user-approved) one tiny probe trade. Verifies, in order:
  1. auth + account selection (balance/equity readable)
  2. instruments for XAUUSD/USDJPY/NAS100 (aliases resolved, specs derived)
  3. candles (M5 DataFrame with the TL column contract)
  4. quotes (bid/ask)
  5. pip-value derivation vs TL convention
  6. [LIVE] small-order lifecycle: place 0.01-lot market-free STOP far from
     market, verify it rests, move... (stop orders don't fill if placed away
     from market) — then CANCEL it and verify zero resting orders.
  7. [LIVE, optional --probe-market] 0.01-lot MARKET open → SL attach → SL
     move → partial close → full close → verify flat.

Usage:
  python3 mt_preflight.py            # stages 1-5 (read-only) + 6 (stop order)
  python3 mt_preflight.py --no-trade # stages 1-5 only
"""
from __future__ import annotations

import logging
import sys
import time
from datetime import datetime, timezone

from mt_adapter import MTAdapter

# §126: MTAdapter validates its ARGUMENTS (env-first resolution lives in the bot
# module, §124), so this tool must resolve the credentials the same way instead
# of calling `MTAdapter()` bare — which raised `credentials missing` even on a
# fully baked/environment-configured deployment.
from matchtrader_mask31_mt import _mt_credential_args

PASS = []
FAIL = []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    mark = "✅" if cond else "❌"
    print(f"  {mark} {name} {detail}")


def main(no_trade: bool) -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s | %(levelname)s | %(message)s")
    log = logging.getLogger("preflight")
    a = MTAdapter(**_mt_credential_args(), logger=log)

    print("== 1. auth ==")
    ok = a.authenticate()
    check("authenticate + instrument cache", ok)
    if not ok:
        return 1
    st = a.get_account_state()
    check("balance/equity readable", st.get("balance", 0) > 0, str(st))
    print(f"     balance={st.get('balance')} equity={st.get('equity')}")

    print("== 2. instruments ==")
    specs = {}
    # §186: BTCUSD is the 4th X-J-N slot — its live spec must resolve too
    # (pipValuePerLot $1.00, mult 1, broker symbol BTCUSD, 1:2 leverage).
    for sym in ("XAUUSD", "USDJPY", "NAS100", "BTCUSD"):
        spec = a.get_instrument_spec(sym)
        check(f"{sym} spec", spec is not None)
        if spec:
            specs[sym] = spec
            print(f"     {sym}: pipValuePerLot=${spec['pipValuePerLot']:.2f} "
                  f"minLot={spec['minLot']} step={spec['lotStep']} "
                  f"mult={spec['multiplier']} broker={spec['broker_symbol']}")

    print("== 3. candles ==")
    df = a.get_candles_ml("XAUUSD", 5, 50)
    check("M5 candles 50 bars", df is not None and len(df) == 50,
          f"rows={None if df is None else len(df)}")
    if df is not None and len(df):
        cols = list(df.columns)
        check("candle columns match TL contract",
              cols == ["time", "open", "high", "low", "close", "volume"], str(cols))
        print(f"     last close {df.iloc[-1]['close']} @ {df.iloc[-1]['time']}")

    print("== 4. quotes ==")
    q = a.get_quote("XAUUSD")
    check("XAUUSD bid/ask", q is not None and q[0] > 0 and q[1] > 0, str(q))

    print("== 5. pip values vs TL convention ==")
    if "XAUUSD" in specs:
        pv = specs["XAUUSD"]["pipValuePerLot"]
        check("XAUUSD pipValuePerLot ≈ $10 (TL parity)", abs(pv - 10.0) < 1.0, f"{pv:.2f}")
    if "USDJPY" in specs:
        pv = specs["USDJPY"]["pipValuePerLot"]
        check("USDJPY pipValuePerLot ≈ $6.4 (TL parity)", 4.0 < pv < 9.0, f"{pv:.2f}")
    if "NAS100" in specs:
        pv = specs["NAS100"]["pipValuePerLot"]
        print(f"     NAS100 pipValuePerLot={pv:.2f} (TL=$10; MT multiplier may differ — "
              f"bot sizes by the live value, spread caps need re-derivation if ≠10)")

    if no_trade:
        print("== 6-7 skipped (--no-trade) ==")
        print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
        return 1 if FAIL else 0

    print("== 6. [LIVE] resting STOP order lifecycle (away from market) ==")
    if q is None:
        check("stop-order test skipped: no quote", False)
        return 1
    mid = (q[0] + q[1]) / 2.0
    # SELL STOP below market + BUY STOP above market = cannot fill at rest
    ok1, info1 = a.place_stop_order("XAUUSD", "sell", 0.01, round(mid - 5.0, 2))
    check("SELL STOP placed below market", ok1, str(info1))
    orders = a.get_open_orders() or []
    check("resting order visible on MT", any(o["id"] == info1 for o in orders),
          f"n={len(orders)}")
    okc = a.cancel_order(info1)
    check("cancel ok", okc)
    time.sleep(1.0)
    orders = a.get_open_orders() or []
    check("no resting orders remain", not orders, f"n={len(orders)}")

    print("== 7. [LIVE] 0.01-lot market probe: open → SL → SL-move → close ==")
    # GUARD: the probe requires a flat account so we never touch a foreign leg.
    pre = a.get_open_positions() or []
    if pre:
        check("probe skipped: account NOT flat (flatten first)", False, f"n={len(pre)}")
        return 1
    ok2, info2 = a._mt.open_position(a._broker_sym("XAUUSD"), "buy", 0.01)
    check("0.01 XAUUSD market BUY", ok2, str(info2))
    if not ok2:
        return 1
    time.sleep(2.0)
    pos = [p for p in (a.get_open_positions() or [])
           if a._row_matches_symbol(p, "XAUUSD")]
    check("XAUUSD position visible", len(pos) == 1, f"n={len(pos)}")
    if pos:
        pid = pos[0]["id"]
        qty = pos[0]["qty"]
        avg = pos[0]["avgPrice"]
        print(f"     open: id={pid} qty={qty} avg={avg}")
        ok3, m3 = a.modify_position(pid, sl=round(avg - 3.0, 2), symbol="XAUUSD")
        check("SL attached", ok3, m3)
        ok4, m4 = a.modify_position(pid, sl=round(avg - 1.0, 2), symbol="XAUUSD")
        check("SL moved (tightened)", ok4, m4)
        ok6, m6 = a.close_position(pid)
        check("full close", ok6, m6)
        time.sleep(2.0)
        pos2 = a.get_open_positions() or []
        check("account flat again", not pos2, f"n={len(pos2)}")
    st2 = a.get_account_state()
    print(f"     balance after probe: {st2.get('balance')} (was {st.get('balance')})")

    print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main("--no-trade" in sys.argv))
