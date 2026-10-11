#!/usr/bin/env python3
"""mt_adapter.py — TradeLocker-client-shaped adapter over the Match-Trader API.

§119 port: run the TL Mask31 bot (tradelocker_mask31_025x.py) 1:1 on
Match-Trader by giving it a client with the EXACT TradeLockerClient surface
it expects, backed by the battle-tested MatchTraderClient.

Surface implemented (every `self.client.*` call in the TL bot):
  authenticate, ensure_connected, get_account_state, get_candles_ml,
  get_instrument_spec, get_quote, get_open_positions, get_open_orders,
  get_orders_history, _row_matches_symbol, find_position, has_open_position,
  place_stop_order, cancel_order, cancel_entry_orders, close_position,
  modify_position, measure_margin_per_lot, cancel_all_orders.

Row normalization (TL shapes the bot relies on):
  position rows: id, symbol, qty, avgPrice, side, stopLoss, profit
  order rows:    id, symbol, side, status(Open/Filled/Cancelled), positionId,
                 price, avgPrice, qty, type
  history rows:  same as orders; pending→position transitions are synthesized
                 as status="filled" rows carrying positionId + avgPrice.
"""
from __future__ import annotations

import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from matchtrader_client import MatchTraderClient, as_float
import mt_common as _mc

# FundingPips' ACCOUNT leverage. Match-Trader carries a per-instrument `leverage`
# that is RELATIVE to this (offer.leverage), so the money leverage is
# `ACCOUNT_LEVERAGE x instrument.leverage` — see `mt_common.effective_leverage_for`,
# which is the measured + cross-checked source of that rule. Overridable because
# it is a broker-account property, not a code constant.
ACCOUNT_LEVERAGE = float(os.environ.get("MATCHTRADER_ACCOUNT_LEVERAGE", "100"))

# TL bot module-level tables these defaults mirror (the bot overwrites them
# from get_instrument_spec at startup, like it does on TradeLocker).
DEFAULT_PIP_SIZE = {"XAUUSD": 0.1, "USDJPY": 0.01, "NAS100": 1.0,
                    "NDX100": 1.0, "XAGUSD": 0.01, "BTCUSD": 1.0}
DEFAULT_PIP_VALUE = {"XAUUSD": 10.0, "USDJPY": 6.4, "NAS100": 10.0,
                     "NDX100": 10.0, "XAGUSD": 10.0, "BTCUSD": 1.0}
DEFAULT_PRICE_DECIMALS = {"XAUUSD": 2, "USDJPY": 3, "NAS100": 2,
                          "NDX100": 2, "XAGUSD": 3, "BTCUSD": 2}
MT_ALIASES = {"NAS100": ["NDX100", "NAS100"], "XAUUSD": ["XAUUSD", "GOLD"],
              "USDJPY": ["USDJPY"], "BTCUSD": ["BTCUSD"]}

SIDE_MAP = {"buy": "buy", "sell": "sell", "long": "buy", "short": "sell"}


def _norm_side(v: Any) -> str:
    s = str(v or "").strip().lower()
    if s in ("buy", "long", "b"):
        return "buy"
    if s in ("sell", "short", "s"):
        return "sell"
    return s


def _f(v: Any) -> Optional[float]:
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _epoch_ms(v: Any) -> Optional[int]:
    """Normalise any broker timestamp to epoch MILLISECONDS (int), else None.

    Match-Trader's `closed-positions` rows carry `time` / `timeIso` as an
    ISO-8601 string ("2026-10-05T12:34:56.789Z"), while other endpoints send
    numeric epoch seconds or milliseconds. The bot's `_history_day()` only
    parses NUMBERS, so handing it the raw ISO string made the day come back
    `None` and valid-day recovery silently dropped every row.
    """
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        fv = float(v)
        if not math.isfinite(fv):
            return None
        return int(round(fv if abs(fv) > 10_000_000_000 else fv * 1000.0))
    s = str(v).strip()
    if not s:
        return None
    try:
        fv = float(s)
        if math.isfinite(fv):
            return int(round(fv if abs(fv) > 10_000_000_000 else fv * 1000.0))
    except ValueError:
        pass
    try:
        iso = (s[:-1] + "+00:00") if s[-1:] in ("Z", "z") else s
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(round(dt.timestamp() * 1000.0))
    except (ValueError, OverflowError, OSError):
        return None


class MTAdapter:
    """TradeLockerClient surface over MatchTraderClient (1:1 bot port shim)."""

    def __init__(self, user="", password="", server="", env="", logger=None,
                 account_id: str = "", broker_id: str = "1"):
        self.logger = logger
        # Fail closed when credentials are absent — the bot must be UNRUNNABLE
        # rather than trade on a partial config. Since §125 the baked
        # mt_credentials.DEFAULTS carry the live set (environment still wins), so
        # a real deploy supplies these; a value missing from BOTH layers still
        # raises here, before any network call.
        missing = [k for k, v in {
            "MATCHTRADER_EMAIL": user, "MATCHTRADER_PASSWORD": password,
            "MATCHTRADER_ACCOUNT_ID": account_id,
        }.items() if not str(v or "").strip()]
        if missing:
            raise RuntimeError(
                "MTAdapter: credentials missing (" + ", ".join(missing) + ") — "
                "the bot will not start. Set MATCHTRADER_EMAIL / "
                "MATCHTRADER_PASSWORD / MATCHTRADER_ACCOUNT_ID in the deployment, "
                "or bake them into mt_credentials.DEFAULTS.")
        self._mt = MatchTraderClient(
            email=(user or None), password=(password or None),
            account_id=(account_id or None), broker_id=(broker_id or None),
            logger=logger,
        )
        self._instruments: List[Dict] = []
        self._by_name: Dict[str, Dict] = {}
        self._pip_size = dict(DEFAULT_PIP_SIZE)
        self._pip_value = dict(DEFAULT_PIP_VALUE)
        # pending-order bookkeeping: TL pending id -> MT context for cancel/edit
        self._pending: Dict[str, Dict[str, Any]] = {}

    # ── logging helper ────────────────────────────────────────────────────
    def _log(self, level: str, msg: str):
        if self.logger is not None:
            getattr(self.logger, level, self.logger.info)(msg)

    # ── symbol normalization / matching ──────────────────────────────────
    @staticmethod
    def _norm(sym: str) -> str:
        return str(sym or "").upper().split(".")[0].strip()

    def _resolve(self, symbol: str) -> Optional[Dict]:
        """Find the MT instrument row for a TL symbol (alias-aware, §115)."""
        base = self._norm(symbol)
        if not self._by_name:
            self._load_instruments()
        if base in self._by_name:
            return self._by_name[base]
        for alias in MT_ALIASES.get(base, []):
            if alias in self._by_name:
                return self._by_name[alias]
        return None

    def _broker_sym(self, symbol: str) -> str:
        """Best-effort broker symbol resolution — NEVER triggers a network
        instrument reload from inside a trading call (the caller-side
        resolution happens once in authenticate/_load_instruments)."""
        base = self._norm(symbol)
        if base in self._by_name:
            return str(self._by_name[base].get("symbol") or symbol)
        for alias in MT_ALIASES.get(base, []):
            if alias in self._by_name:
                return str(self._by_name[alias].get("symbol") or symbol)
        return symbol

    def _row_matches_symbol(self, row: Dict, symbol: str) -> bool:
        row_syms = {self._norm(row.get(k)) for k in
                    ("symbol", "symbolName", "name", "instrument", "alias")}
        base = self._norm(symbol)
        if base in row_syms:
            return True
        return any(a in row_syms for a in MT_ALIASES.get(base, []))

    # ── auth / connection ────────────────────────────────────────────────
    def authenticate(self) -> bool:
        """One handshake attempt: MT login + instrument cache. Transient edge
        answers RETRY inside MatchTraderClient.login (its own backoff logic);
        a raised exception here means a genuine failure — return False so the
        bot's gate treats it like a failed handshake (it re-calls this every
        loop via ensure_connected)."""
        try:
            self._mt.login()
        except Exception as e:
            self._log("warning", f"MT authenticate failed: {type(e).__name__}: {e}")
            return False
        self._load_instruments()   # empty cache is OK — spec calls re-fetch
        return True

    def ensure_connected(self) -> bool:
        try:
            return bool(self._mt.ensure_connected())
        except Exception as e:
            self._log("warning", f"MT ensure_connected: {e}")
            return False

    def _load_instruments(self) -> bool:
        try:
            insts = self._mt.instruments(refresh=len(self._instruments) == 0)
        except Exception as e:
            self._log("warning", f"MT instruments: {e}")
            return False
        self._instruments = insts or []
        self._by_name = {}
        for i in self._instruments:
            for k in ("symbol", "name", "alias"):
                v = self._norm(i.get(k))
                if v and v not in self._by_name:
                    self._by_name[v] = i
        self._log("info", f"Instruments cached: {len(self._by_name)}")
        return bool(self._by_name)

    def find_instrument(self, symbol: str) -> Optional[Dict]:
        if not self._by_name and not self._load_instruments():
            return None
        return self._resolve(symbol)

    # ── account state ────────────────────────────────────────────────────
    def get_account_state(self) -> Dict[str, float]:
        d = self._mt.get_balance()
        return {"balance": _f(d.get("balance")) or 0.0,
                "equity": _f(d.get("equity")) or 0.0,
                "margin": _f(d.get("margin")) or 0.0,
                "free_margin": _f(d.get("free_margin")) or 0.0}

    # ── candles ──────────────────────────────────────────────────────────
    def get_candles_ml(self, symbol, resolution_minutes: int, count: int,
                       timeout: int = 60) -> Optional[pd.DataFrame]:
        inst = self._resolve(symbol)
        if not inst:
            self._log("warning", f"Instrument not found: {symbol}")
            return None
        sym = str(inst.get("symbol") or symbol)
        now = datetime.now(timezone.utc)
        dt_from = now - timedelta(minutes=resolution_minutes * (count + 2))
        try:
            # MT interval format is uppercase M5/M15/... (verified live: "m5" → 400)
            rows = self._mt.candles(sym, f"M{resolution_minutes}", dt_from, now)
        except Exception as e:
            self._log("warning", f"Candles {symbol} exception: {e}")
            return None
        if not rows:
            return None
        df = pd.DataFrame(rows)
        # normalize time column (ms epoch or ISO)
        tcol = next((c for c in ("t", "time", "timestamp", "date") if c in df.columns), None)
        if tcol is None:
            return None
        vals = df[tcol]
        if vals.dtype == object and str(vals.iloc[0]).startswith(("1", "2")) and "-" in str(vals.iloc[0]):
            df["time"] = pd.to_datetime(vals, utc=True, errors="coerce").dt.tz_localize(None)
        else:
            df["time"] = pd.to_datetime(pd.to_numeric(vals, errors="coerce"),
                                        unit="ms", utc=True).dt.tz_localize(None)
        for src, dst in (("o", "open"), ("h", "high"), ("l", "low"), ("c", "close"),
                         ("open", "open"), ("high", "high"), ("low", "low"), ("close", "close")):
            if src in df.columns:
                df[dst] = pd.to_numeric(df[src], errors="coerce")
        if "v" in df.columns:
            df["volume"] = pd.to_numeric(df["v"], errors="coerce")
        elif "volume" not in df.columns:
            df["volume"] = 0.0
        cols = [c for c in ("time", "open", "high", "low", "close", "volume") if c in df.columns]
        df = df[cols].dropna(subset=["close"]).sort_values("time").reset_index(drop=True)
        # MT may include the still-forming bar as the last row when its window is
        # open — TL convention drops it. A closed bar has time+resolution <= now.
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if len(df):
            last = df.iloc[-1]["time"]
            try:
                if (now - last).total_seconds() < resolution_minutes * 60:
                    df = df.iloc[:-1]
            except TypeError:
                pass
        return df.tail(count).reset_index(drop=True) if len(df) else None

    # ── instrument spec (TL keys, MT facts) ──────────────────────────────
    def get_instrument_spec(self, symbol) -> Optional[Dict]:
        inst = self._resolve(symbol)
        if not inst:
            return None
        base = self._norm(symbol)
        pip = self._pip_size.get(base, 1.0)
        contract = _f(inst.get("contractSize")) or 1.0
        mult = _f(inst.get("multiplier")) or 0.0
        # value of one full price unit per lot:
        #   derivatives (indices/metals on MT): multiplier per lot
        #   forex: contractSize in base ccy
        unit_value = mult if mult > 0 else contract
        pip_value = unit_value * pip
        qccy = str(inst.get("quoteCurrency") or "").upper()
        if qccy == "JPY" and base == "USDJPY":
            q = self.get_quote(symbol)
            if q and q[0]:
                pip_value = pip_value / q[0]
        return {
            "symbol": symbol,
            "broker_symbol": inst.get("symbol"),
            "lotSize": contract,
            "tickSize": _f(inst.get("sizeOfOnePoint")) or pip,
            "minLot": _f(inst.get("volumeMin")) or 0.01,
            "maxLot": _f(inst.get("volumeMax")) or 10.0,
            "lotStep": _f(inst.get("volumeStep")) or 0.01,
            "leverage": _f(inst.get("leverage")) or 1.0,
            "pipValuePerLot": pip_value,
            "multiplier": mult,
            # `mt_common` reads `contract_size` / `multiplier_currency` (the
            # client's spec shape). Publish them here too so BOTH spec shapes
            # describe the same instrument — without `contract_size` a FOREX
            # notional falls back to the legacy hard-coded pip table.
            "contract_size": contract,
            "multiplier_currency": str(inst.get("multiplierCurrency") or "USD").upper(),
            "quote_currency": qccy,
        }

    def get_quote(self, symbol) -> Optional[Tuple[float, float]]:
        """Bid/ask, with the strategy symbol resolved FIRST.

        `MatchTraderClient.find_instrument` consults the CLIENT's alias table,
        which is EMPTY (`{}`), so forwarding the strategy symbol returns nothing:
        `get_quote("NAS100")` -> None while `get_quote("NDX100")` works.
        `_resolve` / `_broker_sym` already translate everywhere else in this
        adapter; this one method did not.

        The cost was not cosmetic. `_manage_trades` / `_manage_orb_trades` do
        `bid, ask = get_quote(p)` and `continue` when it is None, so a NAS100
        position received NO TP1 partial close, NO stop move to +1R and NO EOD
        flatten; and `measure_margin_per_lot` silently returned None, leaving
        that pair with no margin guard at all. Verified live 2026-09-28.
        """
        try:
            return self._mt.get_quote(self._broker_sym(symbol))
        except Exception:
            return None

    # ── pending-order fill bookkeeping (adapter-internal) ─────────────
    def note_position_opened(self, symbol: str, side: str, order_id: str = "",
                             price: float = 0.0, qty: float = 0.0):
        """Optional hook: lets the bot record that a pending id filled, making
        history synthesis exact even without a matching-price heuristic."""
        if order_id:
            self._pending[str(order_id)] = {
                "symbol": symbol, "side": str(side).lower(),
                "price": price, "qty": qty, "type": "STOP",
                "filled": True,
            }

    # ── positions / orders (TL-shaped rows) ──────────────────────────────
    def _tl_position(self, p: Dict) -> Dict:
        """MT client rows arrive normalized (open_price/stop_loss/volume), but
        accept the raw API keys too (openPrice/stopLoss/qty)."""
        pid = str(p.get("id") or p.get("positionId") or "")
        sl = _f(p.get("stop_loss"))
        if sl is None:
            sl = _f(p.get("stopLoss"))
        qty = _f(p.get("volume"))
        if qty is None:
            qty = _f(p.get("qty"))
        avg = _f(p.get("open_price"))
        if avg is None:
            avg = _f(p.get("openPrice") or p.get("avgPrice"))
        # Same two-key tolerance the stop above already has. Without this the
        # take-profit was readable only in its NORMALISED form (`take_profit`),
        # so any raw MT row (`takeProfit`) silently read as None — which would
        # make `modify_position` mistake a live target for "no target" and 0 it.
        tp = _f(p.get("take_profit"))
        if tp is None:
            tp = _f(p.get("takeProfit"))
        return {
            "id": pid,
            "positionId": pid,
            "symbol": p.get("symbol"), "alias": p.get("alias"),
            "side": _norm_side(p.get("side")),
            "qty": qty or 0.0,
            "avgPrice": avg or 0.0,
            "stopLoss": sl,
            "stopLossPrice": sl,
            "takeProfit": tp,
            "profit": _f(p.get("profit")) or 0.0,
            "open": True,
        }

    def get_open_positions(self) -> Optional[List[Dict]]:
        try:
            rows = self._mt.open_positions()
        except Exception as e:
            self._log("warning", f"MT open_positions: {e}")
            return None
        return [self._tl_position(p) for p in (rows or [])]

    def get_open_orders(self) -> Optional[List[Dict]]:
        try:
            rows = self._mt.active_orders()
        except Exception as e:
            self._log("warning", f"MT active_orders: {e}")
            return None
        out = []
        for o in (rows or []):
            oid = str(o.get("id") or "")
            ctx = self._pending.get(oid, {})
            side = _norm_side(o.get("side")) or str(ctx.get("side", ""))
            # MT normalizes the trigger into `price` (from activationPrice);
            # tolerate raw rows that still carry activationPrice.
            price = _f(o.get("price"))
            if price is None:
                price = _f(o.get("activationPrice"))
            out.append({
                "id": oid,
                "orderId": oid,
                "symbol": o.get("symbol") or ctx.get("symbol"),
                "alias": o.get("alias"),
                "side": side or ctx.get("side", ""),
                "type": str(o.get("type") or ctx.get("type") or "STOP").upper(),
                "status": "Open",
                "price": price if price is not None else _f(ctx.get("price")),
                "stopPrice": (price if price is not None else None)
                             or _f(ctx.get("price")) or _f(o.get("price")),
                "avgPrice": None,
                "positionId": None,          # resting entry: no child linkage on MT
                "qty": _f(o.get("volume")) or _f(ctx.get("qty")),
                "createdDate": o.get("creation_time"),
            })
        return out

    def get_orders_history(self, limit: int = 40, from_ms: Optional[int] = None,
                           to_ms: Optional[int] = None) -> Optional[List[Dict]]:
        """Synthesized TL history: active orders (Open) + filled entries (the
        pending id now lives as a position) + recent closed positions.

        The TL bot reads this for (a) fill detection in _sync_fills_and_arm,
        (b) adoption context in _reconcile_broker_state, (c) close-reason
        classification in _classify_external_close."""
        orders = self.get_open_orders()
        if orders is None:
            return None
        positions = self.get_open_positions()
        if positions is None:
            return None
        rows: List[Dict] = []
        fill_rows: List[Dict] = []
        filled_oids: set = set()
        open_pids = {str(p.get("id")) for p in positions}

        def _matching_position(psym, pside):
            """The open position a pending order became, matched ALIAS-AWARE.

            A pending order stores the TL symbol the bot passed in ("NAS100")
            while the position row carries the BROKER symbol ("NDX100"). The
            guard here used a raw `(symbol, side)` tuple compare, so those never
            matched, NO fill row was emitted, and the bot never learned the fill
            had happened — so it never armed a stop, never tracked the trade,
            and never ran TP1/TP2/EOD on it. Live 2026-09-28: exactly why 3 of 4
            NDX100 closes carried `stopLoss = 0` and were held for 131-316
            minutes, while USDJPY (an identity mapping) was 0 of 5. Ambiguity
            for a symbol open in two slots is resolved by SIDE first.
            """
            if not psym:
                return None
            for p in positions:
                if _norm_side(p.get("side")) != pside:
                    continue
                try:
                    if self._row_matches_symbol(p, psym):
                        return p
                except Exception:
                    continue
            return None

        # 1) pending ids that became positions -> FILL rows (emitted first so
        #    _sync_fills_and_arm sees the fill; no stale Open duplicate remains)
        for oid, ctx in list(self._pending.items()):
            psym = ctx.get("symbol")
            pside = _norm_side(ctx.get("side"))
            pos = None
            known = str(ctx.get("position_id") or "")
            if known and known in open_pids:
                pos = next((p for p in positions
                            if str(p.get("id")) == known), None)
            if pos is None:
                pos = _matching_position(psym, pside)
            if pos:
                    pos_avg = _f(pos.get("avgPrice"))
                    if pos_avg is None:
                        pos_avg = _f(pos.get("open_price")) or _f(pos.get("openPrice"))
                    pos_qty = _f(pos.get("qty"))
                    if pos_qty is None:
                        pos_qty = _f(pos.get("volume")) or _f(ctx.get("qty"))
                    ctx["position_id"] = pos.get("id")   # remember: exact next time
                    filled_oids.add(oid)
                    fill_rows.append({
                        "id": oid, "orderId": oid,
                        "symbol": psym, "alias": None,
                        "side": pside, "type": "STOP",
                        "status": "Filled",
                        "positionId": pos.get("id"),
                        "price": _f(ctx.get("price")),
                        "avgPrice": pos_avg,
                        "qty": pos_qty,
                        "createdDate": None,
                    })
        rows.extend(fill_rows)
        # 2) still-resting entries (skip ids that already filled)
        for o in orders:
            if str(o.get("id") or "") in filled_oids:
                continue
            rows.append(o)
        # 3) closed positions -> CLOSE rows (fill price + realised P&L).
        #    NOTE the broker's REAL keys: `closePrice`, `time`/`timeIso`,
        #    `netProfit`, `profit`, `closeReason`. An earlier version read
        #    `close_price`/`close_time` (Match-Trader never sends those) and
        #    carried no P&L, which killed BOTH consumers of this section:
        #    recover_from_realized_history (valid-day recovery) and
        #    _classify_external_close (broker-side SL/TP win/loss -> skip-2).
        #    Measured live: history rows 0 -> 43 for a 120-day window.
        try:
            now = datetime.now(timezone.utc)
            # Honour the caller's window (the boot recovery asks for 120 days).
            # Only closed positions are date-bounded, so from_ms/to_ms apply
            # here; with no window given we keep the original 24 h default.
            if from_ms is not None:
                t_from = datetime.fromtimestamp(float(from_ms) / 1000.0,
                                                tz=timezone.utc)
            else:
                t_from = now - timedelta(hours=24)
            if to_ms is not None:
                t_to = datetime.fromtimestamp(float(to_ms) / 1000.0,
                                              tz=timezone.utc)
            else:
                t_to = now
            closed = self._mt.closed_positions(t_from, t_to) or []
            for c in closed:
                csym = c.get("symbol")
                cside = _norm_side(c.get("side"))
                cpx = _f(c.get("closePrice"))
                if cpx is None:
                    cpx = _f(c.get("close_price"))       # tolerate old shape
                stamp = c.get("time")
                if stamp in (None, ""):
                    stamp = c.get("timeIso")
                if stamp in (None, ""):
                    stamp = c.get("closeTime") or c.get("close_time")
                created = _epoch_ms(stamp)
                rows.append({
                    "id": str(c.get("id") or ""),
                    "symbol": csym, "alias": None,
                    "side": "sell" if cside == "buy" else "buy",  # the CLOSE side
                    "type": "CLOSE",
                    "status": "Filled",
                    "positionId": str(c.get("id") or ""),
                    "price": cpx, "avgPrice": cpx,
                    "qty": _f(c.get("volume")) or _f(c.get("qty")),
                    "createdDate": created,             # epoch MILLISECONDS
                    "netProfit": _f(c.get("netProfit")),
                    "profit": _f(c.get("profit")),
                    "closeReason": c.get("closeReason"),
                })
        except Exception as e:
            self._log("warning", f"MT closed_positions: {e}")
        return rows[:limit]

    def find_position(self, position_id, symbol: str = "", positions=None) -> Optional[Dict]:
        if positions is None:
            positions = self.get_open_positions()
        if positions is None:
            return None
        for p in positions:
            if str(p.get("id") or p.get("positionId") or "") == str(position_id):
                return p
        if symbol:
            for p in positions:
                if self._row_matches_symbol(p, symbol):
                    return p
        return None

    def has_open_position(self, symbol, conservative: bool = True) -> bool:
        positions = self.get_open_positions()
        if positions is None:
            return bool(conservative)
        return any(self._row_matches_symbol(p, symbol) for p in positions)

    # ── order placement ──────────────────────────────────────────────────
    def place_stop_order(self, symbol, side, qty, stop_price,
                         sl: Optional[float] = None,
                         tp: Optional[float] = None) -> Tuple[bool, str]:
        ok, info = self._mt.create_pending_order(
            self._broker_sym(symbol), SIDE_MAP.get(str(side).lower(), side),
            float(qty), float(stop_price), order_type="STOP",
            sl=float(sl or 0.0), tp=float(tp or 0.0))
        if ok and info:
            self._pending[str(info)] = {
                "symbol": symbol, "side": str(side).lower(),
                "price": float(stop_price), "qty": float(qty), "type": "STOP",
            }
        return ok, info

    def cancel_order(self, order_id) -> bool:
        ctx = self._pending.get(str(order_id), {})
        try:
            ok, _ = self._mt.cancel_pending_order(
                str(order_id), self._broker_sym(ctx.get("symbol", "")),
                side=ctx.get("side", "buy"), order_type="STOP")
        except Exception as e:
            self._log("warning", f"MT cancel {order_id}: {e}")
            return False
        if ok:
            self._pending.pop(str(order_id), None)
        return ok

    def cancel_entry_orders(self, symbols: Optional[List[str]] = None,
                            keep_ids: Optional[set] = None) -> bool:
        orders = self.get_open_orders()
        if orders is None:
            return False
        wanted = set(symbols) if symbols else None
        keep = {str(x) for x in (keep_ids or ()) if x}
        ok = True
        for o in orders:
            if wanted is not None and not any(self._row_matches_symbol(o, s) for s in wanted):
                continue
            if o.get("positionId"):
                continue                       # protective child — never touch
            oid = str(o.get("id") or "")
            if not oid or oid in keep:
                continue
            if not self.cancel_order(oid):
                ok = False
        return ok

    def cancel_all_orders(self, symbols: Optional[List[str]] = None) -> bool:
        return self.cancel_entry_orders(symbols=symbols)

    # ── position management ──────────────────────────────────────────────
    def modify_position(self, position_id, sl: Optional[float] = None,
                        tp: Optional[float] = None,
                        symbol: str = "") -> Tuple[bool, str]:
        """Change a position's stop and/or take-profit.

        `None` means "leave this level as it is", which is the TradeLocker
        contract this surface mirrors (TL PATCHes `/trade/positions/{id}` and
        simply OMITS an omitted key, so the broker keeps the level).

        Match-Trader has no such patch: `position/edit` is a FULL-STATE replace
        that always carries BOTH `slPrice` and `tpPrice`, and `0` means "no
        level of this kind". Sending 0 for an argument the caller left as None
        therefore does not mean "unchanged" — it DELETES the level.

        That was a real porting bug: every stop edit (fill-time attach, the
        TP1 -> +1R move, the every-loop repair) would silently wipe a
        broker-side take-profit. Verified live 2026-09-28 on demo: setting a
        take-profit then editing with `tpPrice=0` left the position with no TP.
        So translate `None` into whatever the broker currently holds.
        """
        if sl is None and tp is None:
            return True, "noop"
        pos = self.find_position(position_id, symbol=symbol)
        if pos is None:
            return False, "position-not-found"
        # Send the id of the position we ACTUALLY LOCATED, never the caller's.
        # `find_position` falls back to matching by SYMBOL, so a caller passing
        # "" or a stale id still resolves a real position here — but the old
        # code then sent the caller's EMPTY/STALE id anyway and the broker
        # answered `HTTP 410: Position with id  not found for client: ...`, so
        # the stop was silently never attached. Proven live 2026-09-28: EVERY
        # _attach_sl_verified with an empty id failed all 4 attempts — and so
        # did the every-loop repair, which retries with the same stored id and
        # therefore could never fix the position either. This is the write-side
        # twin of the read-side stale-id defect in `_broker_level_state`.
        pid = str(pos.get("id") or pos.get("positionId") or position_id or "")
        vol = _f(pos.get("qty")) or 0.0
        side = pos.get("side") or "buy"
        sl_val = float(sl) if sl is not None else (_f(pos.get("stopLoss")) or 0.0)
        tp_val = float(tp) if tp is not None else (_f(pos.get("takeProfit")) or 0.0)
        ok, info = self._mt.edit_position(
            pid, self._broker_sym(symbol or pos.get("symbol") or ""),
            side, vol, sl=sl_val, tp=tp_val)
        return ok, info

    def close_position(self, position_id, qty: float = 0) -> Tuple[bool, str]:
        pos = self.find_position(position_id)
        if pos is None:
            return False, "position-not-found"
        sym = self._broker_sym(pos.get("symbol") or "")
        side = pos.get("side") or "buy"
        vol = _f(pos.get("qty")) or 0.0
        # Same rule as modify_position: close the position we actually located.
        pid = str(pos.get("id") or pos.get("positionId") or position_id or "")
        if qty and vol and float(qty) < vol - 1e-9:
            return self._mt.close_partially(pid, float(qty), sym, side)
        return self._mt.close_position(pid, vol, sym, side)

    def close_all_positions(self) -> None:
        """Account-wide flatten (the TL DELETE /positions call). MT has no such
        endpoint — close every open position individually, best-effort."""
        try:
            rows = self._mt.open_positions()
        except Exception as e:
            self._log("warning", f"close_all: open_positions failed: {e}")
            return
        for p in (rows or []):
            pid = str(p.get("id") or "")
            sym = self._broker_sym(p.get("symbol") or "")
            side = _norm_side(p.get("side")) or "buy"
            if not pid:
                continue
            try:
                vol = _f(p.get("volume")) or 0.0
                ok, info = self._mt.close_position(pid, vol, sym, side)
                if not ok:
                    self._log("warning", f"close_all {pid}: {info}")
            except Exception as e:
                self._log("warning", f"close_all {pid}: {e}")

    def measure_margin_per_lot(self, symbol, max_lots: float = 0.01) -> Optional[float]:
        """Margin required for 1.00 lot, derived WITHOUT opening anything.

        Delegates to `mt_common.margin_per_volume_for` — the ONE measured and
        cross-checked implementation. Effective leverage is
        `ACCOUNT_LEVERAGE x the instrument's RELATIVE leverage field` (FundingPips
        runs a 1:100 base, so FX 1.0 -> 100, metals 0.3 -> 30, indices 0.2 -> 20),
        and the notional comes from the instrument's own multiplier/contractSize.

        This method used to divide the notional by the RAW instrument `leverage`
        — 0.3 for gold — which is not a leverage ratio at all, it is relative to
        the account. That made gold's margin exactly 100x too large, so the 75%
        margin guard rejected XAUUSD on every single day and the three-pair book
        silently ran as two pairs. Live 2026-09-28, gold $4151.84:
        **derived $1,383,947/lot vs the correct $13,839/lot**.

        (The historical $999.99/lot for USDJPY is reproduced exactly.)
        """
        inst = self._resolve(symbol)
        if not inst:
            return None
        spec = self.get_instrument_spec(symbol)
        q = self.get_quote(symbol)
        if not spec or not q or not q[0]:
            return None
        price = (q[0] + q[1]) / 2.0
        # Live USDJPY rate for any JPY-denominated notional.
        rate = None
        try:
            rq = self.get_quote("USDJPY")
            if rq and rq[0] and rq[1]:
                rate = (rq[0] + rq[1]) / 2.0
        except Exception:
            rate = None
        margin = _mc.margin_per_volume_for(symbol, spec, price, rate, ACCOUNT_LEVERAGE)
        eff = _mc.effective_leverage_for(spec, ACCOUNT_LEVERAGE)
        worst = abs(price) * _mc.value_per_price_unit_for(symbol, spec, rate)
        self._log("info", f"[{symbol}] margin/lot derived: ${margin:.2f} "
                          f"(notional ${worst:,.0f} / effective lev {eff:g})")
        return margin
