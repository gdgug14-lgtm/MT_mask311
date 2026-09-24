"""Baked-in deployment credentials for the COMBO E bot (Match-Trader / FundingPips).

⚠️ READ THIS BEFORE CHANGING ANYTHING IN THIS FILE.

Why this file exists
--------------------
The deployment was deliberately reduced to a SINGLE service variable — the Railway
volume path `BOT_STATE_DIR=/data/state`. Everything else the bot needs to
authenticate is compiled in below, so the service boots with no credentials set.

Rules of the road
-----------------
1. **Environment variables still WIN.** Every reader does
   `os.environ.get(NAME) or DEFAULTS[...]`, so `MATCHTRADER_PASSWORD=… python3 …`
   or a Railway variable overrides this file without touching code. The test
   suite uses exactly that hook to simulate a build with no baked credentials,
   which is why the fail-closed "missing required env" path still exists and is
   still tested.
2. **These values are in git history forever.** Deleting them in a later commit
   does NOT remove them from earlier commits. If this repository is ever made
   public, forked, shared, or mirrored anywhere, treat the password and the
   Telegram token as compromised and ROTATE them:
   password  -> FundingPips / Match-Trader portal
   token     -> Telegram @BotFather (`/revoke`)
3. **Never copy this file into a repository that is not exclusively yours.**
   As of 2026-09-21 it exists only in the PRIVATE `azmamax7/MT_comb-E`.
4. Account-specific, so it is COMBO E's file. The other bots in this repo read
   the same defaults through `matchtrader_client` / `mt_common`, which is fine
   because they all run against this same FundingPips account.
"""

from __future__ import annotations

from typing import Dict

# Live-verified 2026-09-21 against account …1288
# (preflight PASS, demo=True, Evaluation-2Step-Pro-Phase1, $5,000).
DEFAULTS: Dict[str, str] = {
    # FundingPips Match-Trader management plane
    "base_url": "https://mtr-platform.fundingpips.com",
    # Login credentials
    "email": "azma.dx7@gmail.com",
    "password": "e7c661a7bf",
    # The $5,000 evaluation account
    "account_id": "2061288",
    "broker_id": "1",
    # Telegram alerts. The notifier stays DISABLED unless BOTH are present
    # (`mt_common.TelegramNotifier.enabled`), so blanking either one is a no-op,
    # not a crash. Resolved live 2026-09-21: message the bot, then
    #   curl -s "https://api.telegram.org/bot<TOKEN>/getUpdates"
    # and read result[].message.chat.id.
    "telegram_bot_token": "8643292253:AAEtuJrB7b4CKK-RuTl9AFYq_KwbBRadgPQ",
    "telegram_chat_id": "5244655536",
}
