# MT_mask311 — Mask31 bot ported 1:1 from TradeLocker to Match-Trader

Same strategy, same rules, same guards — different platform API.

- Bot: `matchtrader_mask31_mt.py` (X-J-N 3-pair slot + ORB 0.25x slot, 25%-TP1
  exit, day ownership, twin defenses, skip-2, 16:30-ET cutoff, 20:55 EOD flatten,
  Goat-guard phases, dynamic risk bands 0.25x-1.5x)
- Safety: daily-DD lock at -$180 (3-s poll), max 2 open trades across both
  slots (1 while the 1.5x band is active) — `MAX_OPEN_TRADES` env var, 0 disables
- Adapter: `mt_adapter.py` exposes the TradeLocker client surface over the
  Match-Trader API (`matchtrader_client.py`), so the bot body is byte-equivalent
  to the deployed TradeLocker original (`azmamax7/Mask31` @ e25fd6d)
- Credentials: BAKED in `mt_credentials.py`; an environment variable
  (`MATCHTRADER_*` / `TELEGRAM_*`) still WINS over the baked value. 🔴 Contains LIVE
  credentials — this repo must stay PRIVATE. They are also in git history
  (`e720d32`, `ec2fc29`), so deleting the file does not remove them: ROTATE if ever
  exposed.
- Tests: `python3 test_mask31_mt.py` (297 checks) + `python3 test_atr_gate.py` (35)
  + `python3 test_mt_adapter.py` (32) — 364 checks, all offline
- Preflight: `python3 mt_preflight.py` (auth/specs/candles/quotes + tiny probe trade)

Deploy (Railway or any container): start command `python3 matchtrader_mask31_mt.py`,
a volume mounted at `/data`, and ONE variable:

    BOT_STATE_DIR=/data/state      state/phase must survive container restarts

The credentials are baked in `mt_credentials.py`, so no `MATCHTRADER_*` variables
are needed — the volume alone is enough. Every variable still OVERRIDES the baked
value, which is the supported way to rotate a credential without a code change.
Optional: `BOT_MOOD=1` (already the default), `BOT_LOG_DIR=/data/logs`,
`ATR_GATE=0` (roll the §123 ATR gate back off), `MAX_OPEN_TRADES`, `ACCOUNT_SIZE`,
and `ENABLE_XJN_<PAIR>` / `ENABLE_ORB_<PAIR>` to stand a single slot down.
Boot log line 2 prints the resolved `State dir:` so the mount can be verified.
