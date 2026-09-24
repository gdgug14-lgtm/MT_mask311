"""mt_credentials.py — CREDENTIALS STRIPPED (2026-09-24, user instruction).

The bot is in TACTICS mode (FundingPips 2-Step Pro re-fit). To make it
impossible for the bot to start trading in the background while the code is
being edited, the baked credentials were REMOVED from this repository.

The bot now reads every credential from environment variables and FAILS
CLOSED if any of them is missing: MatchTraderClient raises before it can
authenticate, so no order can ever be placed.

To run for real, set in the deployment environment (Railway variables):
    MATCHTRADER_BASE_URL     e.g. https://mtr-platform.fundingpips.com
    MATCHTRADER_EMAIL        portal login
    MATCHTRADER_PASSWORD     portal password
    MATCHTRADER_ACCOUNT_ID   the trading account id
    MATCHTRADER_BROKER_ID    e.g. 1
    TELEGRAM_BOT_TOKEN       optional (notifier disables itself if blank)
    TELEGRAM_CHAT_ID         optional

This file exists so the import in matchtrader_client.py keeps working.
"""

from typing import Dict

DEFAULTS: Dict[str, str] = {
    # Intentionally EMPTY — credentials are environment-only now.
    "base_url": "",
    "email": "",
    "password": "",
    "account_id": "",
    "broker_id": "",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
}
