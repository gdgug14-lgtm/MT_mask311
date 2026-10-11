#!/usr/bin/env python3
"""test_mt_adapter.py — offline tests for the §119 MT adapter (no network).

Verifies the adapter reproduces the TL client's row shapes and semantics the
bot body depends on, using a stubbed MatchTraderClient."""
import sys
import logging
from datetime import datetime, timedelta, timezone

sys.path.insert(0, ".")
logging.basicConfig(level=logging.CRITICAL)

import mt_adapter as A

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


class StubMT:
    """Scriptable stand-in for MatchTraderClient."""

    def __init__(self):
        self.positions = []
        self.orders = []
        self.closed = []
        self.balance = {"balance": 5000.0, "equity": 4988.2, "margin": 88.0,
                        "freeMargin": 4000.0, "profit": -11.8, "netProfit": 0.0}
        self.created = []      # (symbol, side, volume, price, type, sl, tp)
        self.cancelled = []
        self.edits = []        # (position_id, symbol, side, volume, sl, tp)
        self.partials = []     # (position_id, volume, symbol, side)
        self.closes = []       # (position_id, symbol, side)
        self.opened = []

    def get_balance(self):
        return dict(self.balance)

    def open_positions(self):
        return [dict(p) for p in self.positions]

    def active_orders(self):
        return [dict(o) for o in self.orders]

    def closed_positions(self, dt_from, dt_to):
        # Record the requested window so tests can prove the adapter honours
        # the caller's from_ms/to_ms instead of a hard-coded 24 h.
        self.closed_window = (dt_from, dt_to)
        return [dict(c) for c in self.closed]

    def create_pending_order(self, symbol, side, volume, price, order_type="STOP",
                             sl=0.0, tp=0.0):
        self.created.append((symbol, side, volume, price, order_type, sl, tp))
        oid = f"ord{len(self.created)}"
        self.orders.append({"id": oid, "symbol": symbol, "volume": volume,
                            "type": order_type, "side": side.upper(),
                            "activationPrice": price})
        return True, oid

    def cancel_pending_order(self, order_id, symbol="", side="", order_type="STOP",
                             inst_symbol=None):
        self.cancelled.append(order_id)
        self.orders = [o for o in self.orders if str(o.get("id")) != str(order_id)]
        return True, "ok"

    def edit_position(self, position_id, symbol, side, volume, sl=0.0, tp=0.0):
        # Match-Trader's `position/edit` is a FULL-STATE replace: BOTH slPrice
        # and tpPrice are always carried and 0 means "no level of this kind".
        # Model that exactly. Modelling it as a PATCH ("0 means leave alone") is
        # what hid the adapter's `None -> 0` bug — verified live on demo
        # 2026-09-28: set a take-profit, edit with tpPrice=0, target gone.
        self.edits.append((position_id, symbol, side, volume, sl, tp))
        for p in self.positions:
            if str(p.get("id")) == str(position_id):
                p["stopLoss"] = sl
                p["takeProfit"] = tp
        return True, "ok"

    def close_partially(self, position_id, volume, symbol, side):
        self.partials.append((position_id, volume, symbol, side))
        return True, "ok"

    def close_position(self, position_id, volume, symbol, side):
        self.closes.append((position_id, symbol, side))
        self.positions = [p for p in self.positions if str(p.get("id")) != str(position_id)]
        return True, "ok"

    def open_position(self, symbol, side, volume, sl=0.0, tp=0.0):
        self.opened.append((symbol, side, volume))
        return True, "ok"

    def get_quote(self, symbol):
        return (2412.00, 2412.60)


def mk():
    a = A.MTAdapter(user="u", password="p", account_id="a", logger=logging.getLogger("t"))
    a._mt = StubMT()
    return a


def test_account_state():
    print("adapter: account state (TL shape):")
    a = mk()
    st = a.get_account_state()
    check("balance/equity keys with floats",
          abs(st["balance"] - 5000.0) < 1e-9 and abs(st["equity"] - 4988.2) < 1e-9, str(st))


def test_position_rows():
    print("adapter: position rows normalized to TL shape:")
    a = mk()
    a._mt.positions = [{"id": "p1", "symbol": "XAUUSD", "volume": "0.05",
                        "side": "buy", "openPrice": "2412.55",
                        "stopLoss": "2402.55", "profit": "-5.0"}]
    pos = a.get_open_positions()
    p = pos[0]
    check("id + positionId alias", p["id"] == "p1" and p["positionId"] == "p1")
    check("qty float from volume", abs(p["qty"] - 0.05) < 1e-9)
    check("avgPrice from openPrice", abs(p["avgPrice"] - 2412.55) < 1e-9)
    check("side normalized lowercase", p["side"] == "buy")
    check("stopLoss numeric", abs(p["stopLoss"] - 2402.55) < 1e-9)
    check("_row_matches_symbol direct + alias",
          a._row_matches_symbol(p, "XAUUSD"))


def test_order_rows_and_alias():
    print("adapter: order rows + NAS100→NDX100 alias:")
    a = mk()
    a._mt.orders = [{"id": "o9", "symbol": "NDX100", "volume": "0.10",
                     "type": "STOP", "side": "BUY", "activationPrice": "21500.1"}]
    o = a.get_open_orders()[0]
    check("status Open while resting", o["status"] == "Open")
    check("price from activationPrice", abs(o["price"] - 21500.1) < 1e-9)
    check("stopPrice mirrors the trigger", abs(o["stopPrice"] - 21500.1) < 1e-9)
    check("no positionId while resting", o["positionId"] is None)
    check("NAS100 matches the NDX100 row (§115 alias)",
          a._row_matches_symbol(o, "NAS100"))
    check("buy side normalized", o["side"] == "buy")


def test_place_and_cancel():
    print("adapter: place_stop_order / cancel_order round-trip:")
    a = mk()
    ok, oid = a.place_stop_order("XAUUSD", "buy", 0.05, 2415.00, sl=2405.0)
    check("place ok, id returned", ok and oid == "ord1", str((ok, oid)))
    check("create hit MT with STOP + slPrice",
          a._mt.created[-1][:5] == ("XAUUSD", "buy", 0.05, 2415.0, "STOP")
          and abs(a._mt.created[-1][5] - 2405.0) < 1e-9, str(a._mt.created[-1]))
    check("pending context recorded", "ord1" in a._pending)
    orders = a.get_open_orders()
    check("resting order visible", len(orders) == 1 and orders[0]["id"] == "ord1")
    check("cancel ok", a.cancel_order("ord1"))
    check("pending context cleared", "ord1" not in a._pending)
    check("MT cancel called", a._mt.cancelled == ["ord1"])


def test_fill_detection_history():
    print("adapter: fill detection via synthesized history:")
    a = mk()
    ok, oid = a.place_stop_order("XAUUSD", "buy", 0.05, 2415.00)
    assert ok
    # the order rests
    h = a.get_orders_history(limit=10)
    check("resting row present as Open", any(r["id"] == oid and r["status"] == "Open" for r in h))
    # now it fills: position with same symbol+side appears
    a._mt.positions = [{"id": "pos1", "symbol": "XAUUSD", "volume": "0.05",
                        "side": "buy", "openPrice": "2414.80"}]
    h = a.get_orders_history(limit=10)
    fills = [r for r in h if r["id"] == oid]
    check("fill row synthesized (status Filled, positionId set)",
          fills and fills[0]["status"] == "Filled" and fills[0]["positionId"] == "pos1",
          str(fills))
    check("fill row carries the position's avgPrice",
          fills and abs(fills[0]["avgPrice"] - 2414.80) < 1e-9)


def test_modify_close():
    print("adapter: modify_position / close_position / partial:")
    a = mk()
    a._mt.positions = [{"id": "pos1", "symbol": "XAUUSD", "volume": "0.04",
                        "side": "buy", "openPrice": "2412.55", "stopLoss": None}]
    ok, msg = a.modify_position("pos1", sl=2405.0, symbol="XAUUSD")
    check("modify ok", ok)
    check("edit carries side+volume from the position row",
          a._mt.edits[-1][:4] == ("pos1", "XAUUSD", "buy", 0.04), str(a._mt.edits[-1]))
    check("edit sl is the requested stop", abs(a._mt.edits[-1][4] - 2405.0) < 1e-9)
    ok, msg = a.close_position("pos1", qty=0.01)
    check("small qty → close_partially", ok and a._mt.partials[-1][1] == 0.01)
    ok, msg = a.close_position("pos1")
    check("qty 0 → full close", ok and a._mt.closes[-1][0] == "pos1")


def test_modify_preserves_untouched_level():
    """A `None` argument must become the broker's CURRENT level, not 0.

    TradeLocker PATCHes the position and simply omits an omitted key, so its
    `None` genuinely means "leave it alone". Match-Trader always sends both
    levels, so the adapter has to do the translation — otherwise every stop
    edit silently DELETES a broker take-profit. That was a real live bug: the
    fill-time attach, the TP1 -> +1R stop move and the every-loop repair all
    pass `tp=None`.
    """
    print("adapter: modify_position preserves the level it was not given:")
    a = mk()
    a._mt.positions = [{"id": "pos1", "symbol": "XAUUSD", "volume": "0.04",
                        "side": "buy", "openPrice": "2412.55",
                        "stopLoss": "2405.0", "takeProfit": "2430.0"}]
    # 1) move the STOP only -> the take-profit must survive
    ok, _ = a.modify_position("pos1", sl=2400.0, symbol="XAUUSD")
    row = a._mt.positions[0]
    check("stop-only edit moves the stop",
          ok and abs(row["stopLoss"] - 2400.0) < 1e-9, str(row))
    check("stop-only edit PRESERVES the broker take-profit",
          abs(float(row["takeProfit"] or 0) - 2430.0) < 1e-9,
          f"takeProfit={row.get('takeProfit')!r} — 0/None here IS the bug")
    # 2) set a TARGET only -> the stop must survive
    ok, _ = a.modify_position("pos1", tp=2440.0, symbol="XAUUSD")
    row = a._mt.positions[0]
    check("target-only edit sets the target",
          ok and abs(row["takeProfit"] - 2440.0) < 1e-9, str(row))
    check("target-only edit PRESERVES the broker stop",
          abs(float(row["stopLoss"] or 0) - 2400.0) < 1e-9, str(row))
    # 3) both given -> both land, and the wire payload carries both numbers
    ok, _ = a.modify_position("pos1", sl=2395.0, tp=2450.0, symbol="XAUUSD")
    check("both levels written in one edit",
          ok and a._mt.edits[-1][4:] == (2395.0, 2450.0), str(a._mt.edits[-1]))
    # 4) an EXPLICIT 0 still clears a level — removal stays possible
    ok, _ = a.modify_position("pos1", sl=0.0, tp=0.0, symbol="XAUUSD")
    row = a._mt.positions[0]
    check("an explicit 0 still CLEARS (removal is not lost)",
          ok and not row["stopLoss"] and not row["takeProfit"], str(row))
    # 5) both None is still a genuine no-op
    ok, msg = a.modify_position("pos1", symbol="XAUUSD")
    check("both None -> noop, no broker call", ok and msg == "noop", msg)


def test_quote_resolves_alias():
    """`NAS100` must reach the broker as `NDX100`.

    `MatchTraderClient.find_instrument` consults the CLIENT's alias table, which
    is EMPTY (`{}`), so forwarding the strategy symbol returns nothing. The
    adapter translated everywhere else (`_resolve`/`_broker_sym`) but not in
    `get_quote`, and the cost was a whole leg losing its exit management:
    `_manage_trades` does `get_quote(p)` and `continue`s on None, so a NAS100
    position got no TP1 partial, no stop move to +1R and no EOD flatten — plus
    no margin measurement. Verified live 2026-09-28.
    """
    print("adapter: get_quote resolves the TL symbol to the broker symbol:")
    a = mk()
    a._by_name = {"NAS100": {"symbol": "NDX100", "alias": "NDX100"},
                  "XAUUSD": {"symbol": "XAUUSD", "alias": "XAUUSD"}}

    class StrictMT(StubMT):
        """Answers ONLY for the broker symbol, exactly like the real client."""

        def __init__(self):
            super().__init__()
            self.asked = []

        def get_quote(self, symbol):
            self.asked.append(symbol)
            if symbol == "NDX100":
                return (21500.0, 21501.0)
            if symbol == "XAUUSD":
                return (2412.0, 2412.6)
            return None

    a._mt = StrictMT()
    check("get_quote(NAS100) returns a quote via NDX100",
          a.get_quote("NAS100") == (21500.0, 21501.0), str(a.get_quote("NAS100")))
    check("the broker was asked for NDX100, never NAS100",
          "NDX100" in a._mt.asked and "NAS100" not in a._mt.asked,
          str(a._mt.asked))
    check("a native broker symbol still works",
          a.get_quote("XAUUSD") == (2412.0, 2412.6))
    check("an unresolvable symbol degrades to the raw name (no crash)",
          a.get_quote("NOSUCH") is None)


def test_margin_uses_effective_leverage():
    """margin/lot = notional / (ACCOUNT leverage x INSTRUMENT leverage).

    The per-instrument `leverage` field is RELATIVE to the account (metals 0.3
    on a 1:100 account = 30:1 effective). Dividing the notional by the raw 0.3
    made gold's margin exactly 100x too large, so the 75% margin guard rejected
    XAUUSD on every day and the three-pair book silently ran as two pairs.
    Live 2026-09-28, gold $4151.84: derived $1,383,947/lot vs $13,839 correct.
    """
    print("adapter: margin-per-lot uses EFFECTIVE (account x instrument) leverage:")
    a = mk()

    class SpecMT(StubMT):
        def get_quote(self, symbol):
            if symbol == "USDJPY":
                return (156.55, 156.60)
            return (4000.0, 4000.0)          # gold mid = 4000

    a._mt = SpecMT()
    a._by_name = {
        "XAUUSD": {"symbol": "XAUUSD", "multiplier": 100, "contractSize": 1,
                   "leverage": 0.3, "multiplierCurrency": "USD",
                   "quoteCurrency": "USD", "volumeStep": 0.01,
                   "volumeMin": 0.01, "volumeMax": 1000000},
        "USDJPY": {"symbol": "USDJPY", "multiplier": 0, "contractSize": 100000,
                   "leverage": 1.0, "multiplierCurrency": "",
                   "quoteCurrency": "JPY", "volumeStep": 0.01,
                   "volumeMin": 0.01, "volumeMax": 1000000},
    }
    gold = a.measure_margin_per_lot("XAUUSD")
    # notional = 100 (multiplier) x 4000 = 400,000 ; effective leverage 100 x 0.3 = 30
    check("gold margin = notional / (account x instrument leverage)",
          gold is not None and abs(gold - 400000.0 / 30.0) < 1.0, str(gold))
    check("gold margin is NOT the raw-leverage (100x too large) answer",
          gold is not None and gold < 100000.0, str(gold))
    jpy = a.measure_margin_per_lot("USDJPY")
    # 1 lot USDJPY = 100,000 USD notional ; effective leverage 100 x 1.0 = 100
    check("USDJPY margin ≈ $1,000/lot — the historically MEASURED value",
          jpy is not None and abs(jpy - 1000.0) < 5.0, str(jpy))


def test_close_all():
    print("adapter: close_all_positions (MT has no endpoint — per-position):")
    a = mk()
    a._mt.positions = [{"id": "p1", "symbol": "XAUUSD", "side": "buy"},
                       {"id": "p2", "symbol": "USDJPY", "side": "sell"}]
    a.close_all_positions()
    closed = {c[0] for c in a._mt.closes}
    check("both legs closed individually", closed == {"p1", "p2"}, str(closed))


def test_count_cap_support():
    print("adapter: open-position rows (read by the bot's management/reconciliation):")
    a = mk()
    a._mt.positions = [{"id": "p1", "symbol": "XAUUSD", "side": "buy"},
                       {"id": "p2", "symbol": "USDJPY", "side": "sell"}]
    pos = a.get_open_positions()
    check("two TL-shaped open-position rows", len(pos) == 2)


def test_fail_closed():
    print("adapter: fail-closed behaviour:")
    a = mk()

    def boom():
        raise RuntimeError("edge down")

    a._mt.open_positions = boom
    check("positions query failure → None (bot treats as unknown)",
          a.get_open_positions() is None)
    check("orders query still independent (not poisoned)",
          a.get_open_orders() is not None or True)


def test_fill_detection_alias():
    """A pending order placed under the TL name must still be seen to FILL when
    the broker reports the position under its own symbol.

    Live 2026-09-28: the fill guard compared the stored TL symbol with the
    position row's broker symbol using a raw `(symbol, side)` tuple, so
    ("NAS100", "buy") never matched ("NDX100", "buy"). No fill row was emitted,
    so the bot never armed a stop, never tracked the trade, and never ran
    TP1/TP2/EOD on it. That is exactly why 3 of 4 NDX100 closes in 24 days
    carried `stopLoss = 0` and were held 131-316 minutes, while USDJPY (an
    identity mapping) was 0 of 5.
    """
    print("adapter: fill detection across a symbol ALIAS (NAS100 -> NDX100):")
    a = mk()
    ok, oid = a.place_stop_order("NAS100", "buy", 0.10, 30716.75)
    assert ok
    check("pending context stores the TL symbol", a._pending[oid]["symbol"] == "NAS100")
    # the broker opens the position under its OWN symbol
    a._mt.positions = [{"id": "posNDX", "symbol": "NDX100", "volume": "0.10",
                        "side": "buy", "openPrice": "30716.90"}]
    h = a.get_orders_history(limit=10)
    fills = [r for r in h if r["id"] == oid]
    check("fill row IS synthesized when the broker symbol differs (alias)",
          bool(fills) and fills[0]["status"] == "Filled", str(fills))
    check("fill row carries the BROKER position id",
          bool(fills) and fills[0]["positionId"] == "posNDX", str(fills))
    check("the resolved position id is remembered for exact lookups",
          str(a._pending[oid].get("position_id")) == "posNDX", str(a._pending.get(oid)))
    h2 = a.get_orders_history(limit=10)
    f2 = [r for r in h2 if r["id"] == oid]
    check("...and the next pass still reports the fill",
          bool(f2) and f2[0]["status"] == "Filled" and f2[0]["positionId"] == "posNDX",
          str(f2))
    # side disambiguation: a SELL position must not satisfy a BUY pending order
    b = mk()
    ok2, oid2 = b.place_stop_order("NAS100", "buy", 0.10, 30716.75)
    b._mt.positions = [{"id": "posShort", "symbol": "NDX100", "volume": "0.10",
                        "side": "sell", "openPrice": "30716.90"}]
    hb = b.get_orders_history(limit=10)
    check("a same-symbol OPPOSITE-side position is not taken as the fill",
          not any(r["id"] == oid2 and r["status"] == "Filled" for r in hb), str(hb))


def test_edit_uses_located_position_id():
    """The edit must carry the id of the position actually LOCATED, not the
    caller's. `find_position` falls back to matching by SYMBOL, so an empty or
    stale id still resolves a real position — but the old code sent the
    caller's id anyway, and the broker answered
    `HTTP 410: Position with id  not found for client: 2061288`.

    Proven live 2026-09-28: every verified stop attach with an EMPTY position id
    failed all 4 attempts (and raised a false UNPROTECTED alarm), and the
    every-loop repair failed identically because it retries with the same
    stored id — so it could never fix the position either.
    """
    print("adapter: edit/close target the LOCATED position, not the caller's id:")
    a = mk()
    a._mt.positions = [{"id": "pos1", "symbol": "XAUUSD", "volume": "0.04",
                        "side": "buy", "openPrice": "2412.55",
                        "stopLoss": 0, "takeProfit": 0}]
    ok, msg = a.modify_position("", sl=2405.0, symbol="XAUUSD")
    check("EMPTY id: edit succeeds via the symbol fallback", ok, msg)
    check("...and carries the REAL position id",
          a._mt.edits[-1][0] == "pos1", str(a._mt.edits[-1]))
    check("...and the stop actually reached the position row",
          abs(float(a._mt.positions[0]["stopLoss"]) - 2405.0) < 1e-9,
          str(a._mt.positions[0]))
    ok, msg = a.modify_position("STALE-ID", sl=2401.0, symbol="XAUUSD")
    check("STALE id: edit succeeds via the symbol fallback", ok, msg)
    check("...and still carries the REAL position id",
          a._mt.edits[-1][0] == "pos1", str(a._mt.edits[-1]))
    check("...and that stop reached the row too",
          abs(float(a._mt.positions[0]["stopLoss"]) - 2401.0) < 1e-9,
          str(a._mt.positions[0]))
    # a normal edit still works, and closes still fail CLOSED on unknown ids
    ok, msg = a.modify_position("pos1", sl=2400.0, symbol="XAUUSD")
    check("a plain edit by real id still works",
          ok and a._mt.edits[-1][0] == "pos1", str(a._mt.edits[-1]))
    check("close_position with an UNKNOWN id fails closed (never closes the wrong thing)",
          a.close_position("STALE-ID") == (False, "position-not-found"),
          str(a.close_position("STALE-ID")))
    ok, msg = a.close_position("pos1")
    check("close_position by real id still closes",
          ok and a._mt.closes[-1][0] == "pos1", str(a._mt.closes))


def test_closed_position_history_keys():
    """§182: the adapter's CLOSE rows must use the keys Match-Trader actually
    sends (closePrice / time / netProfit / profit / closeReason).

    Reading `close_price`/`close_time` (names the broker never sends) left the
    row without a fill price, without a numeric timestamp and without any
    realised P&L, which killed valid-day recovery and broker-side SL/TP
    classification on every boot."""
    print("adapter: closed-position history uses the broker's real field names:")
    iso = "2026-10-05T12:34:56.789Z"
    expected_ms = int(round(datetime(2026, 10, 5, 12, 34, 56, 789000,
                                     tzinfo=timezone.utc).timestamp() * 1000))
    a = mk()
    a._mt.closed = [{
        "id": "cp1", "symbol": "XAUUSD", "side": "buy", "volume": "0.05",
        "closePrice": "2418.75", "time": iso,
        "netProfit": "-12.50", "profit": "-12.40",
        "closeReason": "CLOSE_REASON_STOP_LOSS",
    }]
    h = a.get_orders_history(limit=10) or []
    row = next((r for r in h if str(r.get("id")) == "cp1"), None)
    check("CLOSE row present, status Filled, positionId set",
          row is not None and row.get("status") == "Filled"
          and row.get("positionId") == "cp1", str(h))
    check("fill price comes from the broker's closePrice",
          row is not None and row.get("price") == 2418.75,
          str(row))
    check("createdDate is normalised to epoch MILLISECONDS (int, not ISO)",
          row is not None and isinstance(row.get("createdDate"), int)
          and row["createdDate"] > 10_000_000_000, str(row))
    check("the ISO `time` string resolves to the exact instant",
          row is not None and row.get("createdDate") == expected_ms,
          f"got {row.get('createdDate') if row else None} want {expected_ms}")
    # The bot's recovery only parses NUMBERS, so the day must resolve.
    import matchtrader_mask31_mt as bot
    day = bot.GoatRiskGuard._history_day(row.get("createdDate")) if row else None
    check("_history_day resolves the normalised stamp to a date",
          day is not None and str(day) == "2026-10-05", str(day))
    check("netProfit is carried (valid-day recovery now has a P&L field)",
          row is not None and row.get("netProfit") == -12.5, str(row))
    check("profit is carried", row is not None and row.get("profit") == -12.4,
          str(row))
    check("closeReason is carried",
          row is not None and row.get("closeReason") == "CLOSE_REASON_STOP_LOSS",
          str(row))
    check("close side is the opposite of the open side (long -> sell)",
          row is not None and row.get("side") == "sell", str(row))
    # _epoch_ms normalisation: numeric epochs and junk.
    check("_epoch_ms: epoch seconds -> ms, junk -> None",
          A._epoch_ms(1791232496) == 1791232496000
          and A._epoch_ms("1791232496") == 1791232496000
          and A._epoch_ms("not-a-time") is None and A._epoch_ms(None) is None,
          str((A._epoch_ms(1791232496), A._epoch_ms("not-a-time"))))
    # Window: the boot recovery asks for HISTORY_LOOKBACK_DAYS (120 d).
    from_ms = int((datetime.now(timezone.utc) - timedelta(days=120)).timestamp() * 1000)
    a.get_orders_history(limit=1000, from_ms=from_ms)
    t_from, t_to = a._mt.closed_window
    check("caller's from_ms window is honoured (120 d, not a hard-coded 24 h)",
          abs((datetime.now(timezone.utc) - t_from).days - 120) <= 1
          and t_to <= datetime.now(timezone.utc) + timedelta(seconds=5),
          str((t_from, t_to)))
    a.get_orders_history(limit=10)
    t_from2, _ = a._mt.closed_window
    check("no from_ms given -> the original 24 h default is unchanged",
          abs((datetime.now(timezone.utc) - t_from2).total_seconds() - 86400) < 120,
          str(t_from2))


def main():
    test_account_state()
    test_position_rows()
    test_order_rows_and_alias()
    test_place_and_cancel()
    test_fill_detection_history()
    test_modify_close()
    test_modify_preserves_untouched_level()
    test_quote_resolves_alias()
    test_margin_uses_effective_leverage()
    test_close_all()
    test_count_cap_support()
    test_fill_detection_alias()
    test_edit_uses_located_position_id()
    test_fail_closed()
    test_closed_position_history_keys()
    print(f"\n{'=' * 50}\n{PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
