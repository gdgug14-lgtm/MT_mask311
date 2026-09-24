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
- Credentials: env-ONLY (`MATCHTRADER_*`). `mt_credentials.py` ships EMPTY and
  the bot FAILS CLOSED without them (MTAdapter raises before authenticating), so
  it can never trade on a partial config. Git HISTORY still holds the old baked
  credentials — keep this repo PRIVATE.
- Tests: `python3 test_mask31_mt.py` (292 checks) + `python3 test_atr_gate.py` (35)
  + `python3 test_mt_adapter.py` (32) — 359 checks, all offline
- Preflight: `python3 mt_preflight.py` (auth/specs/candles/quotes + tiny probe trade)

Deploy (Railway or any container): start command `python3 matchtrader_mask31_mt.py`,
a volume mounted at `/data`, and these service variables:

    BOT_STATE_DIR=/data/state      state/phase must survive container restarts
    MATCHTRADER_BASE_URL=https://mtr-platform.fundingpips.com
    MATCHTRADER_EMAIL=<portal login>
    MATCHTRADER_PASSWORD=<portal password>
    MATCHTRADER_ACCOUNT_ID=<trading account id>
    MATCHTRADER_BROKER_ID=1
    BOT_MOOD=1                     Phase 1 = Step 1 evaluation

The first five are REQUIRED — the three credential values have no baked
fallback, so the bot exits instead of trading. Optional: `TELEGRAM_BOT_TOKEN` /
`TELEGRAM_CHAT_ID` (notifier disables itself when blank), `BOT_LOG_DIR=/data/logs`,
`ATR_GATE=0` (roll the §123 ATR gate back off), `MAX_OPEN_TRADES`, `ACCOUNT_SIZE`.
Boot log line 2 prints the resolved `State dir:` so mounting can be verified.
