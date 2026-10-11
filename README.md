# MT_mask311 — FB Winner Strategy on Match-Trader

Same strategy, same rules, same guards — different platform API.

## ⚙️ Strategy version: **FB Winner** (ported 2026-10-08, §179/§180)

**Three knobs changed for the FB Winner port — nothing else:**

| knob | before | now |
|---|---|---|
| `RISK_PCT` (per X-J-N leg) | 1.25% | **1.0%** |
| `DAY_SETUP_CAP` (setups per broker day) | **5 — every slot eligible** | **2** |
| `MAX_OPEN_TRADES` (concurrent open) | 3 | **3 (unchanged)** |

**FB Winner = the §179/§180 validated book**: 3 × X-J-N prior-day Donchian
(XAUUSD / USDJPY / NAS100) + 2 ORB slots @ `ORB_RISK_MULT = 0.25`, with the
live guards ON, admitted **at most 2 setups per broker day** in the admission
order `XAUUSD-xjn, USDJPY-xjn, NAS100-xjn, XAUUSD-orb, USDJPY-orb` — which is
exactly `nyrange_fp.count_cap_filter(base, 2)`, the filter the backtest used.

**§186 (2026-10-11): BTCUSD added as a 4th X-J-N slot, ahead of ORB.** Full leg
size (1.0×, same as the other X-J-N legs), admission order now
`XAUUSD-xjn, USDJPY-xjn, NAS100-xjn, BTCUSD-xjn, XAUUSD-orb, USDJPY-orb`.
Stand it down with `ENABLE_XJN_BTCUSD=false`. This is the §185-tested shape on
the §179/§180 grid: BTC appended *last* under cap 2 is structurally inert (24
legs in 2 years, no window changes); BTC placed *ahead of ORB* displaces ORB
and lifts TRAIN under the +$25-slip stress 27.3% → 45.5% with OOS unchanged at
70% and no cell worse (RESULTS.md §§185/186). Live MT contract (probed
read-only 2026-10-11): multiplier 1, leverage 0.02 (1:2) ⇒ margin/lot =
price/2 (~$41.5k at $83k), volumeMin/step 0.01. The 1:2 margin wall is real at
this account size — the aggregate guard refuses BTC legs that do not fit the
75% budget (~0.09 lots max), which §185 modelled and still came out ahead.
Risk is **1.0%/leg**, chosen by train sweep: it is the only size whose OOS pass
rate is INSENSITIVE to the daily-DD lock's fill assumption (**70%** under ideal,
gap-honest **and** +$25/event slippage). At ≥1.5% the same windows collapse
under slippage (2% → 33%). ~55–70% of independent non-overlapping 60-day
FundingPips windows pass (OOS 60–80%); the dominant uncertainty is the daily-DD
lock FILL (ideal vs gap-honest vs +$25 slip swings 20–35 points). Margin guard
fires 0× on OOS at these sizes. Canonical spec: `FB_WINNER_STRATEGY.md`.

⚠️ **Do NOT raise `RISK_PCT` above 1.0%** — the ≥1.5–2% sizes are unprofitable
once lock slippage is charged, and the 2-per-day cap is what keeps the worst day
(2 legs × 1% = 2%) under FundingPips' 3% daily limit.

🔴 **State continuity:** the persisted state file is keyed on `STATE_TAG =
"MASK31-ORB025-XJN25"`, **not** the display name `BOT_NAME = "FB Winner
Strategy"`. Renaming the strategy therefore cannot orphan the live phase /
valid-day / loss-streak / skip-2 state (a silent state loss would let a fresh
boot re-enter a trade already taken — failure catalog #5).

History: this repo was the **Mask31 winner-A** book, re-configured 2026-09-29
(§152) at 1.25%/leg with all 5 slots eligible and `MAX_OPEN_TRADES = 3`; before
that, Mask31 Winner 2% (2026-09-27) with the §123 pct70 ATR gate REMOVED
(`atr_gate.py` + `test_atr_gate.py` deleted — the gate was measured HARMFUL,
taking Mask31 from 70.0% → 40.0% of OOS 60-day windows, RESULTS.md
§§130/131/132). ORB sizing is unchanged at `ORB_RISK_MULT = 0.25` (so ORB legs
are 0.25 × 1.0% = 0.25% per trade).

**The two caps are independent and both apply.** `DAY_SETUP_CAP` is a
setups-per-**day** budget in the bot's own admission order (XAUUSD/USDJPY/
NAS100/BTCUSD X-J-N, then ORB XAUUSD, ORB USDJPY); at 2 only the first two
slots are eligible.
`MAX_OPEN_TRADES` —
the §118 cap §134 had removed, restored here at 3 — bounds how many positions may
be **open at once**, across BOTH books: a setup is not placed while 3 are already
open, counted from the **broker's** own open positions and **fail-closed** (an
unreadable broker counts as full, so a false "full" skips an entry rather than
doubling the book). It is evaluated at placement, and the 21:00 rollover starts
flat — so in practice it binds on the ORB setup (~02:00), on a restart's repair
pass, and whenever the book already carries three legs. A setup already admitted
today is never re-counted, so a restart or a repair pass cannot burn a second
slot.

⚠️ **Honest caveat (measured, not a guess):** the FB Winner numbers are
**window pass rates on a ~90-day MT-native tape**, not a promise of profit. The
spread that matters is the daily-DD lock FILL: ideal vs gap-honest vs +$25/event
slippage moves the OOS pass rate by **20–35 points** (60–80% band). Every live
guard is ON precisely because the backtest's worst case is a lock that fills
poorly. See `FB_WINNER_STRATEGY.md`, RESULTS.md §179/§180 for the fill grid.

The earlier §146 all-slots + conc-3 book was measured a near no-op on the
ideal-fill windows metric but **worse under §132's honest-fill stress** (TRAIN
63.6% → 27.3%) because it holds 4–5 legs on 11.6% of days — which is why FB
Winner keeps the 2-per-day cap rather than reverting to all-slots. See
RESULTS.md §132, §146, §147.1, §152, §179, §180.

- Bot: `matchtrader_mask31_mt.py` (X-J-N 3-pair slot + ORB 0.25x slot, 25%-TP1
  exit, day ownership, twin defenses, skip-2, 16:30-ET cutoff, 20:55 EOD flatten,
  evaluation phases, dynamic risk bands 0.25x-1.0x)
- Safety: daily-DD lock at **-$125** on a $5,000 day-open balance (3% line +
  0.5%/$25 lock buffer,  3-s poll); **`DAY_SETUP_CAP = 2`** setups admitted per
  broker day in the engine's admission order (FB Winner: at most 2 of the 5
  slots), plus
  **`MAX_OPEN_TRADES = 3`** positions open at once across both books — both
  env-tunable, either 0 disables that cap
- Every lock/breach/exit flatten is **VERIFIED**: MT closes positions one by one,
  so the guard closes, **re-queries the broker**, and retries (up to
  `MAX_FLATTEN_ATTEMPTS = 4`, 1 s apart) until the account is confirmed flat; the
  daily lock keeps re-flattening on later loops while a leg survives, and a
  flatten that cannot be confirmed is escalated as CRITICAL + Telegram
- Every position stop is **VERIFIED**: a fill attaches the SL and then
  **re-reads it from the broker** (`position/edit` can be accepted without the
  stop landing), retrying up to `MAX_SL_ATTACH_ATTEMPTS = 4` before escalating as
  CRITICAL + Telegram; every loop re-checks each tracked open trade and re-arms a
  position the broker shows without a stop (per pair/slot backoff, one alarm per
  6 h). A position is therefore never left unprotected without a loud alert.
- **Stale position ids (fixed 2026-09-28):** when a stored id no longer matches
  any broker row, the row is re-found **by symbol** — but the protective LEVEL
  was still being read back under the stale id, so it read as *missing* and the
  net raised a false `POSITION IS UNPROTECTED` CRITICAL every loop for a position
  that was correctly stopped. The level read is now keyed on the **row's own
  id**. Found by a live end-to-end test against the real demo account (the rest
  of the protection machinery passed live: verified attach, TP backstop, and the
  loop net genuinely re-arming a stop and a target the broker had dropped).
- Every position ALSO carries a broker-side **take-profit backstop** at its
  final target (TP2 for X-J-N, the single 2R target for ORB): attached only
  after the stop above is verified, then **re-read from the broker** to prove it
  landed, and re-checked every loop. It does **not** change the validated exit
  while the bot runs — the bot still banks TP1 (25% partial + SL→+1R) and closes
  the runner itself. It matters when the bot is **not** running: a dead
  container used to leave the runner riding all the way back to the stop, and
  now the broker pays it at target. A missing target is a WARNING (the stop
  still caps the loss), never an `UNPROTECTED` alarm, and the target write is
  always SEPARATE from and AFTER the stop write — so a broker that dislikes a
  take-profit can never reject the write that protects the position.
- **Boot protection audit (READ-ONLY):** on startup, *before* anything is
  adopted or repaired, the bot counts how many broker positions carry no stop
  and no take-profit, names them, and reports if any of them were positions it
  *thought* it was managing (log + Telegram). Added because a 10-day review of
  CLOSED positions found `stopLoss = 0` on ~half of them — the §136 naked
  position was **not** a one-off. The audit changes nothing itself;
  reconciliation does the repairing.
- **A failed TP1 slice cannot give back the 1R:** if the 25% partial close is
  rejected, the runner's stop is moved to +1R anyway and the slice is retried on
  the next poll (nothing is marked as banked). Worst case the whole position
  exits at +1R — exactly what 25% banked at +1R plus 75% stopped at +1R yields,
  so the validated R profile is unchanged.
- 🔴 **`get_quote` must RESOLVE the symbol (fixed 2026-09-28):**
  `MatchTraderClient.find_instrument` consults the CLIENT's alias table, which is
  **empty (`{}`)**, so forwarding the strategy symbol gets nothing back —
  `get_quote("NAS100")` returned `None` while `get_quote("NDX100")` worked.
  `_resolve`/`_broker_sym` translated everywhere else in the adapter; this one
  method did not. The cost was **a whole leg losing its exit management**:
  `_manage_trades` does `bid, ask = get_quote(p)` and `continue`s on `None`, so a
  NAS100 position received **no TP1 partial close, no stop move to +1R and no EOD
  flatten** — left entirely to its broker stop/target, and carried overnight.
  It also meant `measure_margin_per_lot('NAS100')` returned `None`, so that pair
  ran with **no margin guard at all**.
- 🔴 **Margin must use EFFECTIVE leverage (fixed 2026-09-28):**
  Match-Trader's per-instrument `leverage` is **relative to the account** (metals
  `0.3` on a 1:100 account = 30:1 effective). `measure_margin_per_lot` divided the
  notional by that raw `0.3`, making gold's margin **exactly 100x too large** — so
  the 75% margin guard rejected XAUUSD **every day** and the three-pair book
  silently ran as two. Live 2026-09-28, gold $4151.84: derived **$1,383,947/lot**
  vs the correct **$13,839/lot**. It now delegates to
  `mt_common.margin_per_volume_for`, the single measured/cross-checked helper
  (which reproduces the historically measured **$999.99/lot** for USDJPY exactly).
  `MATCHTRADER_ACCOUNT_LEVERAGE` overrides the 1:100 base.
- 🔴 **The margin guard is now AGGREGATE (fixed 2026-09-28):** it used to test
  each leg alone against the 75% budget, so with the corrected per-instrument
  margins the book could over-commit while every leg passed its own check —
  gold + NAS100 is **$4,416 = 117%** of a $3,766 budget. It now reserves margin
  for everything that could be open at once: every OPEN position **plus every
  RESTING entry** (MT charges margin only on open positions, so a resting STOP
  costs nothing *today* — but it can fill at any moment, and all legs come off
  the same prior-day levels). Grouped per (pair, slot), taking the **larger** of
  a slot's open position and its resting entry — the fill handler cancels the
  opposite side, so only one position per pair per slot can exist — while the
  **X-J-N and ORB books are summed**, since both may hold the same symbol.
  Gold + NAS100 at the sizes that first exposed this is refused; today's
  (smaller) sizing fits all three at $3,619 of a $3,750 budget.
  The candidate's OWN (pair, slot) leg is **excluded** from the committed
  total — counting it twice produced a spurious block live on 2026-09-28
  (`NAS100=2,121 + committed[USDJPY/xjn=390, NAS100/xjn=2,121] = 4,633 ...
  BLOCKED`). A false block silently stops a pair trading, so it is treated as
  being as damaging as a missed one.
- 🔴 **Adapter `None` semantics (fixed 2026-09-28):** MT's `position/edit` is a
  **full-state replace** — `slPrice` AND `tpPrice` are always sent, and `0`
  means "no level of this kind". TradeLocker PATCHes instead and simply OMITS an
  omitted key. The adapter used to map `tp=None` to `tpPrice: 0`, so **every stop
  edit silently DELETED a broker take-profit** (verified live on demo: set a
  take-profit, then edit with `tpPrice=0` → the target was gone). `None` now
  means "keep the broker's current level" for **both** levels; an explicit `0`
  still clears one.
- 🔴 **THE ROOT CAUSE OF THE MISSING STOPS (fixed 2026-09-28): the fill was
  never seen.** `get_orders_history` SYNTHESIZES fill rows, and its guard
  compared the pending order's stored TL symbol against the position row's
  BROKER symbol with a raw `(symbol, side)` tuple:
  `("NAS100", "buy")` vs `{("NDX100", "buy")}` — **never equal.** So no fill
  row was emitted, `_sync_fills_and_arm` never fired, and the bot never armed a
  stop, never tracked the trade and never ran TP1/TP2/EOD on it. The mapping is
  identity for USDJPY/XAUUSD, which is why only NAS100 went naked: a 24-day
  review of the broker's closed positions shows NDX100 **3 of 4** closes with
  `stopLoss = 0` and held **131-316 minutes**, against USDJPY **0 of 5**. The
  matching is now alias-aware. (The single NDX100 that DID carry a stop was
  open across a restart, so the boot ADOPTION path — which reads a real id off
  the positions row — attached it. That asymmetry is the proof.)
- 🔴 **Edits/closes now target the position actually LOCATED (fixed
  2026-09-28):** `find_position` falls back to matching by SYMBOL, so an empty or
  stale id still resolves a real position — but `modify_position` then sent the
  caller's id anyway and the broker answered
  `HTTP 410: Position with id  not found for client: 2061288`. Proven live: every
  `_attach_sl_verified` with an EMPTY id failed all 4 attempts **and raised a
  false `UNPROTECTED` alarm**, and the every-loop repair failed identically
  because it retries with the same stored id — so it could never fix it. The
  write is now the twin of the read: the located position's id is what goes out.
- 🔴 **A fill with no prior-day levels is no longer SILENT (fixed 2026-09-28):**
  `_arm_position` used to `return` immediately — no log, no alert, no stop —
  leaving an untracked naked position. It now logs CRITICAL, tries to RECOVER
  the levels from candles, and if that fails raises a 🚨 Telegram naming the
  position so a human can set the stop.
- Adapter: `mt_adapter.py` exposes the TradeLocker client surface over the
  Match-Trader API (`matchtrader_client.py`), so the bot body is byte-equivalent
  to the deployed TradeLocker original (`azmamax7/Mask31` @ e25fd6d)
- Credentials: BAKED in `mt_credentials.py`; an environment variable
  (`MATCHTRADER_*` / `TELEGRAM_*`) still WINS over the baked value. 🔴 Contains LIVE
  credentials — this repo must stay PRIVATE. They are also in git history
  (`e720d32`, `ec2fc29`), so deleting the file does not remove them: ROTATE if ever
  exposed.
- Tests: `python3 test_mask31_mt.py` (360 checks) + `python3 test_mt_adapter.py`
  (61) — 421 checks, all offline (`test_atr_gate.py` went with `atr_gate.py`)
- ✅ **Live-verified on the real demo account (2026-09-28):** 28/28 checks on a
  0.01-lot position — the adapter's `None` semantics, the level readers, the
  verified stop attach, the TP backstop, and the every-loop net genuinely
  re-attaching a stop and a target the broker had dropped, including with a
  STALE and with an EMPTY stored position id. Account flat afterwards and the
  bot's resting entry orders byte-identical.
- ⚠️ **The offline suites could not have caught the alias/margin bugs**: they stub
  the *adapter*, so they never exercised the real `MatchTraderClient` symbol
  resolution. Anything that depends on a broker SYMBOL resolution needs a live
  check or an adapter-level test with a strict stub.
- Preflight: `python3 mt_preflight.py --no-trade` (READ-ONLY: auth/specs/candles/
  quotes). Without `--no-trade` it ALSO places a tiny 0.01-lot stop + a market
  probe — never point that at an account you are not happy to trade.

Deploy (Railway or any container): start command `python3 matchtrader_mask31_mt.py`,
and a volume mounted at `/data`. That is the whole configuration:

- State/logs auto-resolve to `/data/state` + `/data/logs` when the `/data` volume
  exists (falling back to `./state`, `./logs` otherwise), so a forgotten
  `BOT_STATE_DIR` no longer silently loses the state file across restarts.
  `BOT_STATE_DIR` / `BOT_LOG_DIR` still OVERRIDE that.
- The credentials are baked in `mt_credentials.py`, so no `MATCHTRADER_*`
  variables are needed. Every variable still OVERRIDES the baked value, which is
  the supported way to rotate a credential without a code change.

Dependencies: `requirements.txt` includes **`curl_cffi`**, which is REQUIRED on
Railway — the FundingPips manager plane sits behind a Cloudflare managed challenge
and answers `403 / "Just a moment..."` to a plain `requests` handshake from a
datacenter IP. The client falls back to `requests` if the import fails, but on
Railway that fallback is exactly the crash-loop this dependency prevents (§126).

Optional: `BOT_MOOD=1` (already the default), `DAY_SETUP_CAP` (FB Winner default
**2** — raising it leaves the validated book), `MAX_OPEN_TRADES`,
`ACCOUNT_SIZE`,
and `ENABLE_XJN_<PAIR>` / `ENABLE_ORB_<PAIR>` to stand a single slot down. Boot log line 2 prints the
resolved `State dir:` so the mount can be verified.
