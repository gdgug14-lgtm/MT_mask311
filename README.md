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
- Credentials: baked `mt_credentials.py` (env MATCHTRADER_* still wins).
  PRIVATE repo — contains live credentials. Rotate if ever exposed.
- Tests: `python3 test_mask31_mt.py` (238 checks) + `python3 test_mt_adapter.py` (32)
- Preflight: `python3 mt_preflight.py` (auth/specs/candles/quotes + tiny probe trade)

Deploy (Railway or any container): start command `python3 matchtrader_mask31_mt.py`,
volume at /data with `BOT_STATE_DIR=/data/state`, `BOT_MOOD=1` (Phase 1).
