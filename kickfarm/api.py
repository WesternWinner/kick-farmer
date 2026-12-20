"""Thin async client for the undocumented endpoints the kick.com web app uses.

Every endpoint accepts the `session_token` cookie value as a Bearer token. Requests go through
curl_cffi with a Chrome TLS fingerprint, because Kick's WAF blocks ordinary HTTP clients.
Endpoint notes: see README.md ("How it works").
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional

from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

log = logging.getLogger(__name__)

MAIN = "https://kick.com"
WEB = "https://web.kick.com/api"
WS_API = "https://websockets.kick.com"
# Public constant shipped in Kick's web bundle (NEXT_PUBLIC_WEBSOCKET_CLIENT_TOKEN).
WS_CLIENT_TOKEN = "e1393935a959b4020a4491574f6490129f678acdaa92760471263db43487f823"
CDN = "https://ext.cdn.kick.com/"
RETRY_STATUS = {429, 500, 502, 503, 504}


class KickError(Exception):
    def __init__(self, status: int, body: str = ""):
        super().__init__(f"Kick request failed (HTTP {status})")
        self.status = status
        self.body = body


class AuthError(KickError):
    """The session token is missing, invalid or expired."""


def cdn(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    return url if url.startswith("http") else CDN + url.lstrip("/")


class KickAPI:
    def __init__(self, token: Optional[str] = None):
        self.token = token
        self.session = AsyncSession(impersonate="chrome", timeout=20)

    async def close(self) -> None:
        try:
            await self.session.close()
        except Exception:  # noqa: BLE001 - best effort on shutdown
            pass

    def _headers(self, auth: bool) -> Dict[str, str]:
        h = {"Accept": "application/json", "Origin": MAIN, "Referer": MAIN + "/"}
        if auth:
            if not self.token:
                raise AuthError(401)
            h["Authorization"] = "Bearer " + self.token
        return h

    async def _req(self, method: str, url: str, *, auth: bool = True, body: Any = None,
                   extra: Optional[Dict[str, str]] = None, retry: bool = True) -> Any:
        headers = {**self._headers(auth), **(extra or {})}
        attempts = 3 if retry else 1
        status, text = 0, ""
        for attempt in range(attempts):
            try:
                kw: Dict[str, Any] = {"headers": headers}
                if body is not None:
                    kw["json"] = body
                r = await self.session.request(method, url, **kw)
                status, text = r.status_code, r.text or ""
            except RequestException as e:
                status, text = 0, str(e)
            else:
                if status == 401 and auth:
                    raise AuthError(401, text)
                if 200 <= status < 300:
                    try:
                        return json.loads(text) if text else {}
                    except ValueError:
                        raise KickError(status, text[:300]) from None
                if status not in RETRY_STATUS:
                    break
            if attempt < attempts - 1:
                await asyncio.sleep(3 * (attempt + 1) + (10 if status == 429 else 0))
        raise KickError(status, text[:300])

    async def get(self, url: str, auth: bool = True) -> Any:
        return await self._req("GET", url, auth=auth)

    async def post(self, url: str, body: Any = None, retry: bool = False) -> Any:
        # POSTs (claims) are not retried blindly: a timeout may mean it already went through.
        return await self._req("POST", url, body=body if body is not None else {}, retry=retry)

    # ---------- account ----------
    async def me(self) -> Dict[str, Any]:
        v = await self.get(f"{MAIN}/api/v1/user")
        # An invalid token gets HTTP 200 with `{}`, not a 401.
        if not isinstance(v, dict) or "id" not in v:
            raise AuthError(401)
        return v

    async def level(self) -> Dict[str, Any]:
        return (await self.get(f"{WEB}/v1/gamification/user/level")).get("data") or {}

    async def challenges(self) -> List[Dict[str, Any]]:
        return (await self.get(f"{WEB}/v1/gamification/challenges")).get("data") or []

    async def claim_challenge(self, cid: str) -> Any:
        return await self.post(f"{WEB}/v1/gamification/challenges/{cid}/claim")

    async def streak(self) -> Any:
        return (await self.get(f"{WEB}/v1/gamification/streak")).get("data")

    # ---------- drops ----------
    async def campaigns(self) -> List[Dict[str, Any]]:
        return (await self.get(f"{WEB}/v1/drops/campaigns", auth=bool(self.token))).get("data") or []

    async def drops_progress(self) -> List[Dict[str, Any]]:
        return (await self.get(f"{WEB}/v1/drops/progress")).get("data") or []

    async def claim_drop(self, reward_id: str, campaign_id: str) -> Any:
        return await self.post(f"{WEB}/v1/drops/claim",
                               {"reward_id": reward_id, "campaign_id": campaign_id})

    # ---------- inventory ----------
    async def rewards(self) -> Any:
        return (await self.get(f"{WEB}/v1/rewards")).get("data")

    async def owned_rewards(self) -> List[Dict[str, Any]]:
        """Everything in your Kick inventory, with the date you got it (Dec 2026 inventory)."""
        # without include_daily_rewards Kick leaves out the daily chest's prizes
        d = (await self.get(f"{WEB}/v2/rewards?include_daily_rewards=true")).get("data") or {}
        return d.get("rewards") or [] if isinstance(d, dict) else d

    async def boxed_rewards(self) -> List[Dict[str, Any]]:
        d = (await self.get(f"{WEB}/v1/rewards/boxed")).get("data") or {}
        return d.get("rewards") or [] if isinstance(d, dict) else d

    async def mark_unboxed(self, ids: List[str]) -> Any:
        return await self.post(f"{WEB}/v1/rewards/mark-unboxed", {"ids": ids})

    async def collectibles(self) -> Any:
        return (await self.get(f"{WEB}/v1/gamification/collectibles")).get("data")

    # ---------- streams ----------
    async def channel_info(self, slug: str) -> Dict[str, Any]:
        return await self.get(f"{MAIN}/api/v2/channels/{slug}/info", auth=bool(self.token))

    async def live_in_category(self, category_id: int, limit: int = 30) -> List[Dict[str, Any]]:
        v = await self.get(f"{WEB}/v1/livestreams?category_id={category_id}&limit={limit}"
                           "&sort=viewer_count_desc", auth=False)
        return ((v.get("data") or {}).get("livestreams")) or []

    async def top_live(self, limit: int = 20) -> List[Dict[str, Any]]:
        v = await self.get(f"{WEB}/v1/livestreams?limit={limit}&sort=viewer_count_desc", auth=False)
        return ((v.get("data") or {}).get("livestreams")) or []

    async def followed_live(self) -> List[str]:
        v = await self.get(f"{MAIN}/api/v2/channels/followed")
        chans = v.get("channels") or [] if isinstance(v, dict) else []
        return [c["channel_slug"] for c in chans if c.get("is_live") and c.get("channel_slug")]

    async def watch_interval(self) -> int:
        try:
            v = await self.get(f"{MAIN}/api/internal/settings/global", auth=False)
            return int(v["events"]["tracking.user.watch.livestream"]["interval"])
        except Exception:  # noqa: BLE001 - fall back to the known default
            return 120

    async def viewer_token(self) -> str:
        v = await self._req("GET", f"{WS_API}/viewer/v1/token",
                            extra={"X-CLIENT-TOKEN": WS_CLIENT_TOKEN})
        return v["data"]["token"]
