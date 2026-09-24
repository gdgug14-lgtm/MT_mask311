"""mt_credentials.py — the baked Match-Trader credentials for this PRIVATE repo.

Restored 2026-09-24 at the user's request so a Railway deploy needs only the
volume + BOT_STATE_DIR (see RESULTS.md §125 / AGENT_MEMORY.md). This was the §120
"TACTICS MODE" state (empty file, credentials env-only) until then; §124 proved
that path needs the MATCHTRADER_* variables set in the service, and the user
prefers them baked so he only adds the volume.

Precedence is unchanged — an explicit argument, then the ENVIRONMENT variable,
then this module. So a Railway variable still OVERRIDES anything here, which
makes rotating a credential a deploy-setting change rather than a code change.

🔴 THIS FILE CONTAINS LIVE CREDENTIALS. The repository must stay PRIVATE, and the
credentials are already in this repo's git history (e720d32, ec2fc29). If they are
ever exposed, rotate the FundingPips password (and the Telegram bot token) — do
NOT rely on deleting this file, history keeps it.
"""

from typing import Dict

DEFAULTS: Dict[str, str] = {
    "base_url": "https://mtr-platform.fundingpips.com",
    "email": "azma.dx7@gmail.com",
    "password": "e7c661a7bf",
    "account_id": "2061288",
    "broker_id": "1",
    "telegram_bot_token": "8643292253:AAEtuJrB7b4CKK-RuTl9AFYq_KwbBRadgPQ",
    "telegram_chat_id": "5244655536",
}
