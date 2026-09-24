"""Match-Trader Platform API client (reconstruction, 2026-09-18).

Verified against the official docs (https://app.theneo.io/match-trade/platform-api,
fetched 2026-09-18, copy in /tmp/mtdocs):

  manager plane  (base_url = https://<host>)
    GET  manager/platform-details        -> {partnerId, platformUrl, brokerName}
    POST manager/mtr-login {email,password,brokerId}
         -> {token, accounts:[{tradingAccountId, offer{uuid,partnerId,demo,
             system{uuid,tradingApiDomain}}, tradingApiToken,
             tradingAccountToken{token,expiration}}], selectedAccount}
         (LIVE CONTRACT VERIFIED 2026-09-19 on mtr-platform.fundingpips.com: the
         account array is under `accounts`; the docs' `tradingAccounts` name is
         accepted too, `selectedAccount` is ignored — never trust either, the
         configured account id must be found explicitly)
    POST manager/refresh-token           (cookie co-auth=<token>, <=4/hr)

  trading plane  (platform_url + /mtr-api/<SYSTEM_UUID>/...)
    headers: Accept: application/json, Auth-trading-api: <tradingApiToken>,
             Cookie: co-auth=<token>
    GET  balance
    GET  effective-instruments
    GET  candles?symbol&interval&from&to
    GET  quotations?symbols=A,B
    GET  open-positions
    GET  active-orders
    POST pending-order/create   {instrument, orderSide, volume, price, type,
                                 slPrice, tpPrice, isMobile}
    POST pending-order/edit     {instrument, id, orderSide, type, volume,
                                 slPrice, tpPrice, priceOrder, isMobile}
    POST pending-order/cancel   {instrument, id, orderSide, type, isMobile}
    POST position/open          {instrument, orderSide, volume, slPrice, tpPrice,
                                 isMobile}
    POST position/edit          {instrument, id, orderSide, volume, slPrice,
                                 tpPrice, isMobile}
    POST position/close-partially {positionId, volume, isMobile, instrument,
                                   orderSide}
    POST position/close         {positionId, instrument, orderSide, volume}
    POST closed-positions       {from, to} -> {operations:[...]}  (real P&L!)

CRITICAL PLATFORM QUIRK: this host sits behind Cloudflare bot protection.
  * A browser-like User-Agent is REQUIRED — the default python-requests UA gets
    HTTP 403 "Just a moment..." on every endpoint (verified 2026-09-18).
  * It is NOT SUFFICIENT from a datacenter IP. Verified live 2026-09-23: the
    Railway container got HTTP 403 + `Cf-Mitigated: challenge` on
    GET /manager/platform-details while the SAME headers returned HTTP 200 from
    a different egress. That is a Cloudflare *managed challenge* against the
    host, so the bot reported "Authentication failed" for a request Match-Trader
    never received, then exited 1 and Railway restart-looped it ~1x/s — the
    traffic pattern that keeps such an edge hot (same failure class as the
    TradeLocker Mask31 handoff, commit e7c09f1).
  * Defences, all in this module: a full Chrome header set; a real Chrome
    TLS/HTTP2 fingerprint via `curl_cffi` impersonation when available; exact
    challenge detection (`Cf-Mitigated: challenge`); bounded exponential-backoff
    retries that RECYCLE the challenged session; and an auth path that retries
    transient/edge failures while failing closed at once on a genuine credential
    rejection.

CREDENTIAL DISCIPLINE: tokens/cookies/email/account ids are never logged, and
every exception is redacted through `_redact()` before it reaches a log line.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests

import mt_credentials as _CRED

__all__ = ["MatchTraderClient", "MatchTraderError", "as_float"]

BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

MANAGER_TIMEOUT = 25
TRADING_TIMEOUT = 25
REFRESH_MAX_PER_HOUR = 4          # documented hard limit
REQUEST_CEILING_PER_MIN = 450     # documented limit is 500/min — stay under

# ── Cloudflare resilience (added 2026-09-23) ───────────────────────────────
# Bounded backoff for edge refusals. A challenge / 429 answer is generated in
# FRONT of the origin, i.e. the request was never processed — which is what makes
# retrying it safe even for a money-moving POST. A 5xx is ambiguous, so only
# reads are retried there.
CF_MAX_ATTEMPTS = int(os.environ.get("CF_MAX_ATTEMPTS", "3"))
CF_BASE_DELAY = float(os.environ.get("CF_BASE_DELAY", "5"))
CF_MAX_DELAY = float(os.environ.get("CF_MAX_DELAY", "60"))
CF_JITTER = float(os.environ.get("CF_JITTER", "3"))

# Auth retries — same knob names/defaults as the TradeLocker Mask31 handoff fix
# (commit e7c09f1), so both platforms behave alike.
AUTH_MAX_ATTEMPTS = int(os.environ.get("AUTH_MAX_ATTEMPTS", "5"))
AUTH_BASE_DELAY = float(os.environ.get("AUTH_BASE_DELAY", "6"))
AUTH_MAX_DELAY = float(os.environ.get("AUTH_MAX_DELAY", "60"))
AUTH_JITTER = float(os.environ.get("AUTH_JITTER", "2"))

# `MATCHTRADER_IMPERSONATE` selects the curl_cffi browser profile (default
# "chrome"; off/0/false/no disables it). When curl_cffi is missing or disabled
# the client falls back to plain requests — this dependency can never break a
# deploy, it can only improve the odds of clearing the bot wall.
IMPERSONATE_DEFAULT = os.environ.get("MATCHTRADER_IMPERSONATE", "chrome")
IMPERSONATE_OFF = ("", "0", "false", "no", "off", "none")
CHROME_ACCEPT_ENCODING = "gzip, deflate, br, zstd"


def browser_headers(impersonating: bool) -> Dict[str, str]:
    """A real Chrome XHR header set, in Chrome's own order.

    Cloudflare scores the whole header block: a bare User-Agent swap still leaves
    obviously-absent client hints (sec-ch-ua*) and fetch metadata.
    `Accept-Encoding` is only forced when curl_cffi is driving, because it
    decodes br/zstd natively — plain `requests` must keep urllib3's own value or
    an encoding it cannot decode would come back undecoded.
    """
    h = {
        "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Linux"',
        "User-Agent": BROWSER_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }
    if impersonating:
        h["Accept-Encoding"] = CHROME_ACCEPT_ENCODING
    return h


def build_session(impersonate: Optional[str] = None,
                  logger: Optional[logging.Logger] = None) -> Tuple[Any, str, bool]:
    """Return `(session, label, impersonating)`.

    Prefers `curl_cffi.requests.Session(impersonate=…)`, which speaks with a real
    Chrome TLS (JA3/JA4) and HTTP/2 fingerprint — the signal a Cloudflare managed
    challenge actually keys on for a datacenter IP. Falls back to `requests` when
    curl_cffi is absent or disabled, so behaviour degrades instead of breaking.
    """
    want = IMPERSONATE_DEFAULT if impersonate is None else impersonate
    want = str(want or "").strip()
    if want.lower() not in IMPERSONATE_OFF:
        try:
            from curl_cffi import requests as curl_requests   # type: ignore
            return curl_requests.Session(impersonate=want), f"curl_cffi(impersonate={want})", True
        except Exception as e:                                # noqa: BLE001
            (logger or logging.getLogger("matchtrader.client")).warning(
                "curl_cffi impersonation unavailable (%s: %s) — falling back to requests "
                "(browser headers only)", type(e).__name__, e)
    return requests.Session(), "requests", False


class MatchTraderError(RuntimeError):
    """Raised for any unrecoverable client-level failure (already redacted)."""


class MatchTraderAuthRejected(MatchTraderError):
    """The PLATFORM itself rejected the credentials (HTTP 400/401, JSON body).

    Deliberately distinct from an edge/challenge failure: this one must fail
    closed on the FIRST attempt. Retrying a wrong password just locks the account
    and makes the bot wall angrier, so `ensure_connected` does not loop on it.
    """


# The server's orderSide enum accepts EXACTLY "BUY" / "SELL" (verified live on
# 2026-09-21 — the demo smoke test got "HTTP 500: Cannot deserialize value of type
# OrderSide from String \"LONG\"" and left a position un-closable). The bots
# speak long/short internally, so EVERY orderSide must go through this mapper.
_SIDE_ENUM = {"long": "BUY", "buy": "BUY", "short": "SELL", "sell": "SELL"}


def broker_side(side: Any) -> str:
    """Map an internal side ('long'/'short'/'buy'/'sell'/'BUY'/'SELL') to the
    broker's orderSide enum: 'BUY' or 'SELL'. Unknown input is upper-cased and
    passed through (so the server's own error stays visible)."""
    raw = str(side if side is not None else "").strip()
    mapped = _SIDE_ENUM.get(raw.lower())
    return mapped if mapped else raw.upper()


def as_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    """Normalize Match-Trader's string-or-number numerics.

    Handles None, '', '0', 0, '10000.00', ' 1.10873 ', '1,5' and non-numeric
    junk (returns `default`)."""
    if value is None:
        return default
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace("\u00a0", "")
    if not s:
        return default
    if "," in s and "." not in s:
        s = s.replace(",", ".")
    s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return default


class MatchTraderClient:
    """Manager + trading API client for Match-Trader (one trading account)."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        email: Optional[str] = None,
        password: Optional[str] = None,
        account_id: Optional[str] = None,
        broker_id: Optional[str] = None,
        logger: Optional[logging.Logger] = None,
        session: Optional[requests.Session] = None,
        aliases: Optional[Dict[str, Sequence[str]]] = None,
    ) -> None:
        # Credential precedence everywhere: explicit argument > environment
        # variable > baked-in default (`mt_credentials.DEFAULTS`). The deployment
        # ships with no credential variables set, so the baked defaults are what
        # normally wins; the env layer is kept so a Railway variable (or a test)
        # can still override or blank them out.
        self.base_url = (base_url or os.environ.get("MATCHTRADER_BASE_URL")
                         or _CRED.DEFAULTS.get("base_url", "")).rstrip("/")
        self.email = (email or os.environ.get("MATCHTRADER_EMAIL")
                      or _CRED.DEFAULTS.get("email", ""))
        self.password = (password or os.environ.get("MATCHTRADER_PASSWORD")
                         or _CRED.DEFAULTS.get("password", ""))
        self.account_id = str(account_id or os.environ.get("MATCHTRADER_ACCOUNT_ID")
                              or _CRED.DEFAULTS.get("account_id", "")).strip()
        self.broker_id = str(broker_id or os.environ.get("MATCHTRADER_BROKER_ID")
                             or _CRED.DEFAULTS.get("broker_id", "")).strip()
        self.log = logger or logging.getLogger("matchtrader.client")
        # strategy symbol -> acceptable broker symbols, tried in order
        # (verified live 2026-09-19: FundingPips lists NDX100 where the strategy
        # and TradeLocker use NAS100). Every symbol-taking method resolves through
        # `find_instrument`, so one map fixes candles/quotes/orders alike.
        self.aliases: Dict[str, List[str]] = {
            str(k).upper(): [str(a) for a in v] for k, v in (aliases or {}).items()
        }

        # session state (never logged)
        self._token: Optional[str] = None              # cookie co-auth=<token>
        self._trading_api_token: Optional[str] = None  # header Auth-trading-api
        self._account_token: Optional[str] = None      # tradingAccountToken.token
        self._account_token_exp: Optional[str] = None
        self._system_uuid: Optional[str] = None
        self._trading_api_domain: Optional[str] = None
        self._platform_url: Optional[str] = None
        self._selected: Optional[Dict[str, Any]] = None
        self._all_accounts: List[Dict[str, Any]] = []
        self._instruments: Optional[List[Dict[str, Any]]] = None

        self._refresh_times: List[float] = []
        self._req_times: List[float] = []
        self._last_login_at: float = 0.0
        self.authenticated = False
        self.platform_details: Dict[str, Any] = {}

        self._impersonate = IMPERSONATE_DEFAULT
        if session is not None:
            # A caller-supplied session is NEVER replaced (tests / embedding);
            # only its cookie jar is cleared when it gets challenged.
            self.s = session
            self.transport, self._impersonating, self._owns_session = "injected", False, False
        else:
            self.s, self.transport, self._impersonating = build_session(self._impersonate, self.log)
            self._owns_session = True
        self.s.headers.update(browser_headers(self._impersonating))
        self.log.info("HTTP transport: %s", self.transport)

    # ── redaction ─────────────────────────────────────────────────────────
    def _redact(self, text: Any) -> str:
        s = str(text)
        if self.email:
            s = s.replace(self.email, "<email>")
        if self.password:
            s = s.replace(self.password, "<password>")
        for secret in (self._token, self._trading_api_token, self._account_token):
            if secret:
                s = s.replace(secret, "<token>")
        s = re.sub(r"co-auth=[^;,\s\"']+", "co-auth=<token>", s, flags=re.I)
        s = re.sub(r"eyJ[A-Za-z0-9_\-\.]{10,}", "<jwt>", s)
        s = re.sub(r"(?i)(auth-trading-api\"?\s*[:=]\s*)\"?[^\"'\s,}]+", r"\1<token>", s)
        return s

    def _rate_limit(self) -> None:
        now = time.time()
        self._req_times = [t for t in self._req_times if now - t < 60.0]
        if len(self._req_times) >= REQUEST_CEILING_PER_MIN:
            sleep_for = 60.0 - (now - self._req_times[0]) + 0.05
            if sleep_for > 0:
                self.log.warning("Rate ceiling reached — sleeping %.1fs", sleep_for)
                time.sleep(sleep_for)
        self._req_times.append(time.time())

    # ── raw transport ─────────────────────────────────────────────────────
    def _trading_headers(self) -> Dict[str, str]:
        h = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Auth-trading-api": self._trading_api_token or "",
        }
        if self._token:
            h["Cookie"] = f"co-auth={self._token}"
        return h

    def _manager_headers(self) -> Dict[str, str]:
        h = {"Accept": "application/json", "Content-Type": "application/json"}
        if self._token:
            h["Cookie"] = f"co-auth={self._token}"
        return h

    # ── edge / bot-wall handling (added 2026-09-23) ────────────────────────
    @staticmethod
    def _hdr(r: Any, name: str) -> Optional[str]:
        """Header read that tolerates response-like objects without `.headers`."""
        h = getattr(r, "headers", None)
        try:
            return h.get(name) if h is not None else None
        except AttributeError:
            return None

    @classmethod
    def _is_challenge(cls, r: Any) -> bool:
        """True when the EDGE answered with a Cloudflare bot challenge.

        Verified live 2026-09-23: HTTP 403, `Cf-Mitigated: challenge`,
        `Server: cloudflare`, an HTML body titled "Just a moment..." and a CSP
        naming challenges.cloudflare.com. The challenge is generated in front of
        the origin, so the request was never processed — which is why this is
        separated from an ordinary 403 and may safely be retried.
        """
        if (cls._hdr(r, "Cf-Mitigated") or "").strip().lower() == "challenge":
            return True
        if getattr(r, "status_code", None) not in (403, 429, 503):
            return False
        body = (getattr(r, "text", "") or "")[:600].lower()
        return "just a moment" in body or "challenges.cloudflare.com" in body

    @staticmethod
    def _backoff(attempt: int, base: float, cap: float, jitter: float) -> float:
        """Exponential backoff with jitter (`attempt` is 1-based)."""
        return min(base * (2 ** max(0, attempt - 1)), cap) + random.uniform(0.0, max(0.0, jitter))

    def _recycle_session(self) -> None:
        """Drop a challenged connection/cookie jar and start a fresh one.

        Cloudflare binds a refusal to the TCP/TLS flow and to cookies it set on
        it, so re-using the same session can replay the challenge forever. A
        caller-supplied session object is never replaced, only cleared.
        """
        if not self._owns_session:
            try:
                self.s.cookies.clear()
            except Exception:                                  # noqa: BLE001
                try:
                    self.s.cookies = []
                except Exception:                              # noqa: BLE001
                    pass
            return
        try:
            self.s.close()
        except Exception:                                      # noqa: BLE001
            pass
        try:
            self.s, label, self._impersonating = build_session(self._impersonate, self.log)
            self.s.headers.update(browser_headers(self._impersonating))
            self.transport = label
            self.log.info("HTTP session recycled (%s)", self.transport)
        except Exception as e:                                 # noqa: BLE001
            self.log.warning("Session recycle failed (%s: %s)", type(e).__name__, e)

    def _do(
        self,
        method: str,
        url: str,
        *,
        plane: str,
        json_body: Optional[dict] = None,
        params: Optional[dict] = None,
        _retry_on_401: bool = True,
    ) -> "requests.Response":
        attempt = 0
        while True:
            attempt += 1
            self._rate_limit()
            headers = self._trading_headers() if plane == "trading" else self._manager_headers()
            try:
                r = self.s.request(
                    method, url, headers=headers, json=json_body, params=params,
                    timeout=TRADING_TIMEOUT if plane == "trading" else MANAGER_TIMEOUT,
                    allow_redirects=False,
                )
            except requests.RequestException as e:
                # Read-only only: a dropped connection on a POST may have been
                # APPLIED, so a mutation must surface it to the engine's own
                # (idempotent) retry path instead of being re-sent here.
                if method.upper() in ("GET", "HEAD") and attempt < CF_MAX_ATTEMPTS:
                    delay = self._backoff(attempt, CF_BASE_DELAY, CF_MAX_DELAY, CF_JITTER)
                    self.log.warning("%s %s failed (%s) — retrying in %.1fs",
                                     method, self._path_of(url), type(e).__name__, delay)
                    self._recycle_session()
                    time.sleep(delay)
                    continue
                raise MatchTraderError(
                    f"{method} {url} failed: {type(e).__name__}: {self._redact(e)}"
                ) from None

            if r.status_code == 401 and _retry_on_401:
                self.log.warning("%s %s -> 401; refreshing token once", method, self._path_of(url))
                if self.refresh_token():
                    return self._do(method, url, plane=plane, json_body=json_body,
                                    params=params, _retry_on_401=False)
                raise MatchTraderError(f"{method} {self._path_of(url)} -> 401 (refresh failed)")

            if self._is_challenge(r) and attempt < CF_MAX_ATTEMPTS:
                delay = self._backoff(attempt, CF_BASE_DELAY, CF_MAX_DELAY, CF_JITTER)
                self.log.warning(
                    "Cloudflare bot challenge on %s (attempt %d/%d) — recycling the session, "
                    "retrying in %.1fs", self._path_of(url), attempt, CF_MAX_ATTEMPTS, delay)
                self._recycle_session()
                time.sleep(delay)
                continue

            if r.status_code == 429 and attempt < CF_MAX_ATTEMPTS:
                wait = as_float(self._hdr(r, "Retry-After"))
                delay = min(wait, CF_MAX_DELAY) if wait and wait > 0 else \
                    self._backoff(attempt, CF_BASE_DELAY, CF_MAX_DELAY, CF_JITTER)
                self.log.warning("%s %s -> 429; retrying in %.1fs (attempt %d/%d)",
                                 method, self._path_of(url), delay, attempt, CF_MAX_ATTEMPTS)
                time.sleep(delay)
                continue

            if 500 <= r.status_code < 600 and method.upper() in ("GET", "HEAD") \
                    and attempt < CF_MAX_ATTEMPTS:
                delay = self._backoff(attempt, CF_BASE_DELAY, CF_MAX_DELAY, CF_JITTER)
                self.log.warning("%s %s -> HTTP %d; retrying in %.1fs (attempt %d/%d)",
                                 method, self._path_of(url), r.status_code, delay,
                                 attempt, CF_MAX_ATTEMPTS)
                time.sleep(delay)
                continue

            if self._is_challenge(r):
                raise MatchTraderError(
                    f"{method} {self._path_of(url)} -> HTTP {r.status_code}: Cloudflare bot "
                    f"challenge NOT cleared after {attempt} attempt(s) — the edge is blocking "
                    f"this host and Match-Trader never saw the request (this is NOT a credential "
                    f"problem). Browser headers are already sent; try curl_cffi impersonation "
                    f"(MATCHTRADER_IMPERSONATE=chrome), move the service to a less-flagged "
                    f"egress, or wait it out. Body: {self._redact(getattr(r, 'text', ''))[:160]}"
                )

            if r.status_code == 403:
                body = self._redact(getattr(r, "text", ""))[:200]
                raise MatchTraderError(
                    f"{method} {self._path_of(url)} -> 403 (Cloudflare/bot filter? "
                    f"browser User-Agent is required) {body}"
                )
            return r

    @staticmethod
    def _path_of(url: str) -> str:
        return re.sub(r"^https?://[^/]+", "", url)

    def _json_or_error(self, r: "requests.Response", what: str,
                       allow_list: bool = False) -> Any:
        if r.status_code >= 400:
            raise MatchTraderError(f"{what} -> HTTP {r.status_code}: {self._redact(r.text)[:300]}")
        try:
            data = r.json()
        except Exception:
            raise MatchTraderError(f"{what} -> non-JSON response: {self._redact(r.text)[:200]}") from None
        if isinstance(data, dict):
            return data
        # Some read endpoints answer with a BARE ARRAY (verified live 2026-09-19:
        # `effective-instruments` on mtr-platform.fundingpips.com). Only the
        # read-only callers opt in; mutations stay dict-only on purpose so a
        # surprise shape can never be mistaken for "success".
        if allow_list and isinstance(data, list):
            return data
        raise MatchTraderError(f"{what} -> unexpected payload type {type(data).__name__}")

    @staticmethod
    def _rows(d: Any, *keys: str) -> List[Dict[str, Any]]:
        """Pull a row list out of a bare array OR a keyed object (live platforms do
        both); falling back to the first all-dict list value when the key is unknown."""
        if isinstance(d, list):
            return [x for x in d if isinstance(x, dict)]
        if isinstance(d, dict):
            for k in keys:
                v = d.get(k)
                if isinstance(v, list):
                    return [x for x in v if isinstance(x, dict)]
            for v in d.values():
                if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
                    return list(v)
        return []

    # ── manager plane ─────────────────────────────────────────────────────
    def get_platform_details(self) -> Dict[str, Any]:
        url = f"{self.base_url}/manager/platform-details"
        r = self._do("GET", url, plane="manager")
        data = self._json_or_error(r, "platform-details")
        self.platform_details = data
        self._platform_url = str(data.get("platformUrl") or "").rstrip("/") or self.base_url
        if not self.broker_id:
            self.broker_id = str(data.get("partnerId") or "").strip()
        self.log.info(
            "Platform details: brokerName=%r platformUrl=%s partnerId=%s",
            data.get("brokerName"), self._platform_url, data.get("partnerId"),
        )
        return data

    def login(self) -> Dict[str, Any]:
        """Authenticate and select the configured trading account (fail closed)."""
        missing = [k for k, v in (
            ("MATCHTRADER_BASE_URL", self.base_url),
            ("MATCHTRADER_EMAIL", self.email),
            ("MATCHTRADER_PASSWORD", self.password),
            ("MATCHTRADER_ACCOUNT_ID", self.account_id),
        ) if not v]
        if missing:
            # A config error, not a transient one: never worth a retry loop.
            raise MatchTraderAuthRejected("missing required env: " + ", ".join(missing))

        if not self.platform_details:
            self.get_platform_details()
        if not self.broker_id:
            raise MatchTraderError("MATCHTRADER_BROKER_ID missing and platform-details had no partnerId")

        url = f"{self.base_url}/manager/mtr-login"
        r = self._do("POST", url, plane="manager",
                     json_body={"email": self.email, "password": self.password,
                                "brokerId": str(self.broker_id)},
                     _retry_on_401=False)
        # A 4xx answered BY THE PLATFORM in JSON is a real credential/config
        # rejection (verified live 2026-09-19: the auth service answers 401 for a
        # bad password) — fail closed on the spot rather than backing off. A
        # challenge/HTML answer is caught earlier by `_do`.
        if r.status_code in (400, 401) and "json" in \
                (self._hdr(r, "Content-Type") or "").lower():
            raise MatchTraderAuthRejected(
                f"mtr-login -> HTTP {r.status_code}: {self._redact(getattr(r, 'text', ''))[:200]}"
            )
        data = self._json_or_error(r, "mtr-login")

        self._token = data.get("token") or self._token
        # The live platform returns the account array under `accounts`; the public
        # API docs name it `tradingAccounts`. Accept both (verified 2026-09-19).
        accounts = data.get("accounts")
        if accounts is None:
            accounts = data.get("tradingAccounts")
        if accounts is None:
            accounts = data.get("data")
        accounts = accounts or []
        if isinstance(accounts, dict):
            accounts = [accounts]
        if not isinstance(accounts, list) or not accounts:
            raise MatchTraderError("login returned no accounts/tradingAccounts")
        self._all_accounts = accounts

        selected = self._select_account(accounts, self.account_id)
        if selected is None:
            ids = [self._acct_id(a) for a in accounts]
            raise MatchTraderError(
                f"account id {self._mask_id(self.account_id)} not present on this login "
                f"(available: {[self._mask_id(i) for i in ids]})"
            )
        self._selected = selected
        self._trading_api_token = selected.get("tradingApiToken")
        at = selected.get("tradingAccountToken") or {}
        self._account_token = at.get("token")
        self._account_token_exp = at.get("expiration")
        offer = selected.get("offer") or {}
        system = offer.get("system") or {}
        self._system_uuid = system.get("uuid") or os.environ.get("MATCHTRADER_SYSTEM_UUID") \
            or os.environ.get("MATCHTRADER_TRADING_API_DOMAIN")
        self._trading_api_domain = system.get("tradingApiDomain")
        if not self._system_uuid:
            raise MatchTraderError("account payload has no system uuid — cannot build trading URLs")
        if not self._trading_api_token:
            raise MatchTraderError("account payload has no tradingApiToken")
        self._last_login_at = time.time()
        self.authenticated = True
        self._instruments = None
        self.log.info(
            "Authenticated | account=%s | system=%s… | systemType=%s | demo=%s | "
            "brokerName=%r | tokenExp=%s",
            self._mask_id(self._acct_id(selected)),
            str(self._system_uuid)[:8],
            system.get("systemType"),
            self.demo_flag(),
            self.platform_details.get("brokerName"),
            self._account_token_exp,
        )
        return data

    @staticmethod
    def _acct_id(acct: Dict[str, Any]) -> str:
        for key in ("tradingAccountId", "id", "_id", "uuid"):
            v = acct.get(key)
            if v not in (None, ""):
                return str(v)
        return ""

    @staticmethod
    def _mask_id(value: Any) -> str:
        """Show only the last 4 chars of an identifier in logs."""
        s = str(value or "")
        return ("…" + s[-4:]) if len(s) > 4 else ("<set>" if s else "<empty>")

    @classmethod
    def _select_account(cls, accounts: Sequence[Dict[str, Any]], wanted: str) -> Optional[Dict[str, Any]]:
        want = str(wanted).strip()
        want_bare = want[2:] if want.upper().startswith("D#") else want
        for acct in accounts:
            if cls._acct_id(acct) == want or cls._acct_id(acct) == want_bare:
                return acct
        # accept a suffix match (dashboard may prefix/suffix the id)
        for acct in accounts:
            if cls._acct_id(acct).endswith(want_bare) and want_bare:
                return acct
        return None

    def account_leverage(self) -> float:
        """Account-level leverage from the offer (100 on FundingPips); per-instrument
        margin is sized against account_leverage × instrument_leverage."""
        offer = (self._selected or {}).get("offer") or {}
        lev = as_float(offer.get("leverage"))
        return float(lev) if lev and lev > 0 else 100.0

    def demo_flag(self) -> Optional[bool]:
        """True when the selected offer is flagged demo by the platform."""
        if not self._selected:
            return None
        offer = self._selected.get("offer") or {}
        if offer.get("demo") is not None:
            return bool(offer.get("demo"))
        system = offer.get("system") or {}
        if system.get("demo") is not None:
            return bool(system.get("demo"))
        return None

    def account_summary(self) -> Dict[str, Any]:
        """Non-secret identity summary for logs/preflight reports."""
        offer = (self._selected or {}).get("offer") or {}
        system = offer.get("system") or {}
        return {
            "account_id_masked": self._mask_id(self.account_id),
            "account_id_matches": bool(self._selected),
            "broker_id": self.broker_id,
            "broker_name": self.platform_details.get("brokerName"),
            "platform_url": self._platform_url,
            "system_uuid_masked": self._mask_id(self._system_uuid),
            "system_type": system.get("systemType"),
            "trading_api_domain": self._trading_api_domain,
            "demo": self.demo_flag(),
            "offer_name": offer.get("name"),
            "currency": offer.get("currency"),
            "leverage": offer.get("leverage"),
        }

    def refresh_token(self) -> bool:
        """POST manager/refresh-token (<=4/hour). Returns True when it worked."""
        if not self._token:
            return False
        now = time.time()
        self._refresh_times = [t for t in self._refresh_times if now - t < 3600.0]
        if len(self._refresh_times) >= REFRESH_MAX_PER_HOUR:
            self.log.warning("Refresh skipped — hourly limit (%d) reached", REFRESH_MAX_PER_HOUR)
            return False
        url = f"{self.base_url}/manager/refresh-token"
        try:
            r = self._do("POST", url, plane="manager", json_body={}, _retry_on_401=False)
        except MatchTraderError as e:
            self.log.warning("Refresh failed: %s", e)
            return False
        self._refresh_times.append(now)
        if r.status_code >= 400:
            self.log.warning("Refresh -> HTTP %s", r.status_code)
            return False
        # the refreshed session token arrives as a cookie
        for c in self.s.cookies:
            if c.name == "co-auth" and c.value:
                self._token = c.value
        self.log.info("Token refreshed (used %d/%d this hour)",
                      len(self._refresh_times), REFRESH_MAX_PER_HOUR)
        return True

    def ensure_connected(self) -> bool:
        """(Re)login when the session has gone stale. Never raises.

        TRANSIENT failures (Cloudflare challenge, 5xx, network, 429) are retried
        with exponential backoff + jitter, because the alternative — returning
        False at once — makes the caller exit 1 and turns a brief edge refusal
        into a Railway restart storm. A CREDENTIAL rejection fails closed on the
        first attempt. Knobs: AUTH_MAX_ATTEMPTS (5), AUTH_BASE_DELAY (6s),
        AUTH_MAX_DELAY (60s), AUTH_JITTER (2s).
        """
        if self.authenticated and (time.time() - self._last_login_at) < 12 * 60:
            return True
        attempts = max(1, AUTH_MAX_ATTEMPTS)
        for attempt in range(1, attempts + 1):
            try:
                self.login()
                return True
            except MatchTraderAuthRejected as e:
                self.log.error("Authentication REJECTED by the platform: %s", self._redact(e))
                self.authenticated = False
                return False
            except Exception as e:                             # noqa: BLE001
                self.authenticated = False
                first_line = self._redact(e).splitlines()[0][:200]
                if attempt >= attempts:
                    self.log.error("Re-authentication failed after %d attempt(s): %s",
                                   attempts, first_line)
                    return False
                delay = min(AUTH_BASE_DELAY * (2 ** (attempt - 1)), AUTH_MAX_DELAY) \
                    + random.uniform(0.0, max(0.0, AUTH_JITTER))
                self.log.warning(
                    "Re-authentication attempt %d/%d failed (%s) — recycling the session, "
                    "retrying in %.1fs", attempt, attempts, first_line, delay)
                self._recycle_session()
                time.sleep(delay)
        return False

    # ── trading plane ─────────────────────────────────────────────────────
    def _turl(self, path: str) -> str:
        if not self._system_uuid:
            raise MatchTraderError("not authenticated — no system uuid")
        root = (self._platform_url or self.base_url).rstrip("/")
        return f"{root}/mtr-api/{self._system_uuid}/{path.lstrip('/')}"

    def _trading(self, method: str, path: str, *, json_body: Optional[dict] = None,
                 params: Optional[dict] = None, what: str = "",
                 allow_list: bool = False) -> Any:
        url = self._turl(path)
        r = self._do(method, url, plane="trading", json_body=json_body, params=params)
        return self._json_or_error(r, what or f"{method} {path}", allow_list=allow_list)

    def get_balance(self) -> Dict[str, float]:
        d = self._trading("GET", "balance", what="balance")
        return {
            "balance": as_float(d.get("balance"), 0.0) or 0.0,
            "equity": as_float(d.get("equity"), 0.0) or 0.0,
            "free_margin": as_float(d.get("freeMargin"), 0.0) or 0.0,
            "margin": as_float(d.get("margin"), 0.0) or 0.0,
            "profit": as_float(d.get("profit"), 0.0) or 0.0,
            "net_profit": as_float(d.get("netProfit"), 0.0) or 0.0,
            "currency": d.get("currency") or "USD",
        }

    def instruments(self, refresh: bool = False) -> List[Dict[str, Any]]:
        if self._instruments is None or refresh:
            d = self._trading("GET", "effective-instruments", what="effective-instruments",
                              allow_list=True)
            self._instruments = self._rows(d, "instruments", "effectiveInstruments", "data")
            self.log.info("Loaded %d instruments", len(self._instruments))
        return self._instruments or []

    @staticmethod
    def _sym_of(inst: Dict[str, Any]) -> str:
        return str(inst.get("alias") or inst.get("symbol") or "")

    def find_instrument(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Match by alias first (clean name), then by broker symbol, case-insensitive,
        tolerating suffixes such as '.test' / '.raw' / 'X'-suffixed crypto names.
        Configured aliases (e.g. NAS100 -> NDX100) are tried in order."""
        want = symbol.strip().upper()
        insts = self.instruments()
        candidates = [want] + [a.strip().upper() for a in self.aliases.get(want, []) if a.strip()]
        for cand in candidates:
            for inst in insts:
                if self._sym_of(inst).upper() == cand:
                    return inst
            for inst in insts:
                if str(inst.get("symbol", "")).upper() == cand:
                    return inst
        for cand in candidates:
            for inst in insts:
                if self._sym_of(inst).upper().startswith(cand):
                    return inst
        return None

    def instrument_spec(self, symbol: str) -> Optional[Dict[str, Any]]:
        inst = self.find_instrument(symbol)
        if not inst:
            return None
        return {
            "requested": symbol,
            "broker_symbol": inst.get("symbol"),
            "alias": self._sym_of(inst),
            "price_precision": inst.get("pricePrecision"),
            "volume_precision": inst.get("volumePrecision"),
            "volume_min": as_float(inst.get("volumeMin")),
            "volume_max": as_float(inst.get("volumeMax")),
            "volume_step": as_float(inst.get("volumeStep")),
            "contract_size": as_float(inst.get("contractSize")),
            "size_of_one_point": as_float(inst.get("sizeOfOnePoint")),
            # MEASURED LIVE 2026-09-19: `multiplier` (with multiplierCurrency) is the
            # contract value per 1.00 price move per lot (XAUUSD 100, NDX100 20,
            # USOIL 1000 …); FOREX uses contractSize and leaves multiplier 0.
            "multiplier": as_float(inst.get("multiplier")),
            "multiplier_currency": inst.get("multiplierCurrency"),
            # per-instrument leverage RELATIVE to the account's (XAUUSD 0.3,
            # indices 0.2, forex 1.0): account × this = the effective 1:N ratio
            # (100×0.3 = 1:30 metals, matching FundingPips' published table).
            "leverage": as_float(inst.get("leverage")),
            "description": inst.get("description"),
            "quote_currency": inst.get("quoteCurrency"),
            "base_currency": inst.get("baseCurrency"),
            "type": inst.get("type"),
            "session_open": inst.get("sessionOpen"),
            "divider": as_float(inst.get("divider"), 1.0),
            "stops_level": as_float(inst.get("stopsLevel")),
            "freeze_level": as_float(inst.get("freezeLevel")),
        }

    def quotations(self, symbols: Sequence[str]) -> List[Dict[str, Any]]:
        # resolve through find_instrument so aliases (NAS100 -> NDX100) work
        resolved = []
        for s in symbols:
            if not s:
                continue
            inst = self.find_instrument(s)
            resolved.append(str((inst or {}).get("symbol") or s))
        joined = ",".join(dict.fromkeys(resolved))
        d = self._trading("GET", "quotations", params={"symbols": joined}, what="quotations",
                          allow_list=True)
        rows = self._rows(d, "quotations", "data")
        out = []
        for row in rows:
            out.append({
                "symbol": row.get("symbol"), "alias": row.get("alias"),
                "bid": as_float(row.get("bid")), "ask": as_float(row.get("ask")),
                "change": as_float(row.get("change")),
                "timestamp_ms": row.get("timestampMs"), "timestamp_sec": row.get("timestampSec"),
            })
        return out

    def get_quote(self, symbol: str) -> Optional[Tuple[float, float]]:
        inst = self.find_instrument(symbol)
        sym = (inst or {}).get("symbol") or symbol
        for row in self.quotations([sym]):
            bid, ask = row.get("bid"), row.get("ask")
            if bid is not None and ask is not None:
                return float(bid), float(ask)
        return None

    def candles(self, symbol: str, interval: str, dt_from: datetime,
                dt_to: Optional[datetime] = None, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """GET mtr-api/<sys>/candles. `dt_from`/`dt_to` are UTC (naive or aware)."""
        inst = self.find_instrument(symbol)
        sym = (inst or {}).get("symbol") or symbol
        dt_to = dt_to or datetime.now(timezone.utc)

        def iso(dt: datetime) -> str:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        d = self._trading("GET", "candles", params={
            "symbol": sym, "interval": interval, "from": iso(dt_from), "to": iso(dt_to),
        }, what=f"candles({sym},{interval})", allow_list=True)
        rows = self._rows(d, "candles", "data")
        out = []
        for c in rows:
            out.append({
                "time": c.get("time"),
                "open": as_float(c.get("open")), "high": as_float(c.get("high")),
                "low": as_float(c.get("low")), "close": as_float(c.get("close")),
                "volume": as_float(c.get("volume")),
            })
        if limit is not None and len(out) > limit:
            out = out[-limit:]
        return out

    def open_positions(self) -> List[Dict[str, Any]]:
        d = self._trading("GET", "open-positions", what="open-positions", allow_list=True)
        return [self._norm_position(p) for p in self._rows(d, "positions", "data")]

    def active_orders(self) -> List[Dict[str, Any]]:
        d = self._trading("GET", "active-orders", what="active-orders", allow_list=True)
        rows = self._rows(d, "orders", "data")
        out = []
        for o in rows:
            out.append({
                "id": str(o.get("id") or ""),
                "symbol": o.get("symbol"), "alias": o.get("alias"),
                "volume": as_float(o.get("volume")),
                "type": (o.get("type") or "").upper(),
                "side": (o.get("side") or "").upper(),
                "price": as_float(o.get("activationPrice")),
                "stop_loss": as_float(o.get("stopLoss")),
                "take_profit": as_float(o.get("takeProfit")),
                "creation_time": o.get("creationTime"),
                "comment": o.get("comment"),
            })
        return out

    @staticmethod
    def _norm_position(p: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": str(p.get("id") or ""),
            "symbol": p.get("symbol"), "alias": p.get("alias"),
            "volume": as_float(p.get("volume")),
            "side": (p.get("side") or "").upper(),
            "open_price": as_float(p.get("openPrice")),
            "open_time": p.get("openTime"),
            "open_time_ms": p.get("openTimeMillis"),
            "stop_loss": as_float(p.get("stopLoss")),
            "take_profit": as_float(p.get("takeProfit")),
            "profit": as_float(p.get("profit")),
            "net_profit": as_float(p.get("netProfit")),
            "current_price": as_float(p.get("currentPrice")),
            "commission": as_float(p.get("commission")),
            "legs": p.get("positions") if isinstance(p.get("positions"), list) else [],
        }

    def closed_positions(self, dt_from: datetime, dt_to: datetime) -> List[Dict[str, Any]]:
        """POST closed-positions — the one endpoint that exposes REALIZED P&L."""
        def iso(dt: datetime) -> str:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        d = self._trading("POST", "closed-positions",
                          json_body={"from": iso(dt_from), "to": iso(dt_to)},
                          what="closed-positions", allow_list=True)
        return self._rows(d, "operations", "data")

    # ── order/position mutations (return (ok, info)) ──────────────────────
    @staticmethod
    def _ok(d: Dict[str, Any]) -> Tuple[bool, str]:
        status = str(d.get("status") or "").upper()
        order_id = d.get("orderId") or ""
        if status == "OK":
            return True, str(order_id)
        return False, (d.get("errorMessage") or d.get("nativeCode") or status or "unknown error")

    def create_pending_order(self, symbol: str, side: str, volume: float, price: float,
                             order_type: str = "STOP", sl: float = 0.0, tp: float = 0.0,
                             ) -> Tuple[bool, str]:
        inst = self.find_instrument(symbol)
        if not inst:
            return False, f"instrument {symbol} not found"
        d = self._trading("POST", "pending-order/create", json_body={
            "instrument": inst.get("symbol"),
            "orderSide": broker_side(side),
            "volume": volume,
            "price": price,
            "type": order_type.upper(),
            "slPrice": sl or 0,
            "tpPrice": tp or 0,
            "isMobile": False,
        }, what="pending-order/create")
        ok, info = self._ok(d)
        self.log.info("create_pending_order %s %s vol=%s @%s type=%s -> %s",
                      inst.get("symbol"), side, volume, price, order_type, "OK" if ok else info)
        return ok, info

    def edit_pending_order(self, order_id: str, symbol: str, side: str, volume: float,
                           price: float, order_type: str = "STOP", sl: float = 0.0,
                           tp: float = 0.0) -> Tuple[bool, str]:
        inst = self.find_instrument(symbol)
        d = self._trading("POST", "pending-order/edit", json_body={
            "instrument": (inst or {}).get("symbol", symbol),
            "id": order_id, "orderSide": broker_side(side), "type": order_type.upper(),
            "volume": volume, "slPrice": sl or 0, "tpPrice": tp or 0,
            "priceOrder": price, "isMobile": False,
        }, what="pending-order/edit")
        return self._ok(d)

    def cancel_pending_order(self, order_id: str, symbol: str = "", side: str = "",
                             order_type: str = "STOP",
                             inst_symbol: Optional[str] = None) -> Tuple[bool, str]:
        d = self._trading("POST", "pending-order/cancel", json_body={
            "instrument": inst_symbol or symbol,
            "id": order_id,
            "orderSide": broker_side(side),
            "type": order_type.upper(),
            "isMobile": False,
        }, what="pending-order/cancel")
        return self._ok(d)

    def open_position(self, symbol: str, side: str, volume: float,
                      sl: float = 0.0, tp: float = 0.0) -> Tuple[bool, str]:
        inst = self.find_instrument(symbol)
        if not inst:
            return False, f"instrument {symbol} not found"
        d = self._trading("POST", "position/open", json_body={
            "instrument": inst.get("symbol"), "orderSide": broker_side(side),
            "volume": volume, "slPrice": sl or 0, "tpPrice": tp or 0, "isMobile": False,
        }, what="position/open")
        return self._ok(d)

    def edit_position(self, position_id: str, symbol: str, side: str, volume: float,
                      sl: float = 0.0, tp: float = 0.0) -> Tuple[bool, str]:
        inst = self.find_instrument(symbol)
        d = self._trading("POST", "position/edit", json_body={
            "instrument": (inst or {}).get("symbol", symbol),
            "id": position_id, "orderSide": broker_side(side), "volume": volume,
            "slPrice": sl or 0, "tpPrice": tp or 0, "isMobile": False,
        }, what="position/edit")
        return self._ok(d)

    def close_partially(self, position_id: str, volume: float, symbol: str, side: str,
                        ) -> Tuple[bool, str]:
        inst = self.find_instrument(symbol)
        d = self._trading("POST", "position/close-partially", json_body={
            "positionId": position_id, "volume": volume, "isMobile": False,
            "instrument": (inst or {}).get("symbol", symbol), "orderSide": broker_side(side),
        }, what="position/close-partially")
        return self._ok(d)

    def close_position(self, position_id: str, volume: float, symbol: str, side: str,
                       ) -> Tuple[bool, str]:
        inst = self.find_instrument(symbol)
        d = self._trading("POST", "position/close", json_body={
            "positionId": position_id, "instrument": (inst or {}).get("symbol", symbol),
            "orderSide": broker_side(side), "volume": volume,
        }, what="position/close")
        return self._ok(d)
