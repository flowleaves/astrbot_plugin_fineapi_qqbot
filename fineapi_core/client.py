"""NewAPI 管理 API 客户端。

只使用稳定的 Dashboard 管理接口：
- GET  /api/user/:id
- POST /api/user/manage   (action=add_quota, mode=add)

认证：Authorization: Bearer <个人访问令牌 PAT>
"""

from __future__ import annotations

import asyncio
import hmac
import json
import time
from typing import Any
from urllib.parse import urlsplit

import aiohttp


class NewAPIError(Exception):
    def __init__(self, message: str, status: int = 0, code: str = ""):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


class NewAPIClient:
    def __init__(
        self,
        base_url: str,
        access_token: str,
        *,
        admin_user_id: int = 0,
        timeout_seconds: int = 10,
        max_concurrent_requests: int = 12,
        checkin_secret: str = "",
    ):
        self.base_url = (base_url or "").strip().rstrip("/")
        if self.base_url and not self.base_url.startswith(("http://", "https://")):
            self.base_url = "https://" + self.base_url
        self.access_token = (access_token or "").strip()
        raw_checkin_secret = checkin_secret.strip()
        try:
            secret = bytes.fromhex(raw_checkin_secret) if len(raw_checkin_secret) == 64 else b""
            site = urlsplit(self.base_url)
            secure_site = (
                site.scheme == "https" and site.hostname
                and not (site.username or site.password or site.query or site.fragment)
            )
        except ValueError:
            secret = b""
            secure_site = False
        self._checkin_secret = secret if len(secret) == 32 and secure_site else b""
        self.admin_user_id = int(admin_user_id or 0)
        self.timeout = aiohttp.ClientTimeout(total=max(3, int(timeout_seconds or 10)))
        self._session: aiohttp.ClientSession | None = None
        self._lock = asyncio.Lock()
        # 绑定请求集中时，限制同时打到 NewAPI 的请求数，避免 429 与超时。
        self._semaphore = asyncio.Semaphore(
            max(1, int(max_concurrent_requests or 12))
        )

    def configured(self) -> bool:
        return bool(self.base_url and self.access_token)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is not None and not self._session.closed:
            return self._session
        async with self._lock:
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession(timeout=self.timeout)
            return self._session

    def _headers(self, checkin: bool = False) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "fineapi-qqbot/0.6.0 (AstrBot)",
        }
        if checkin:
            headers["X-Xingya-Checkin-Key"] = hmac.digest(
                self._checkin_secret, b"xingya-checkin-bot:claim:v1", "sha256"
            ).hex()
            return headers

        headers["Authorization"] = f"Bearer {self.access_token}"
        # 仅旧版 NewAPI 需要；rc50 可填 0 不发送。
        if self.admin_user_id > 0:
            headers["New-Api-User"] = str(self.admin_user_id)
        return headers

    @staticmethod
    def _friendly_http_message(status: int, message: str) -> str:
        if status == 401:
            return "访问令牌无效或已过期，请检查插件配置"
        if status == 403:
            return "访问令牌权限不足，或请求被 Cloudflare/WAF 拦截"
        if status == 404:
            return message or "用户或接口不存在"
        if status == 429:
            return "请求过于频繁，请稍后再试"
        return message or f"站点返回 HTTP {status}"

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        retries: int = 2,
        checkin: bool = False,
    ) -> dict[str, Any]:
        if not self.base_url:
            raise NewAPIError("插件未配置站点地址（site.base_url）")
        if checkin and not self.checkin_configured():
            raise NewAPIError("机器人签到需要 HTTPS 站点地址和专用密钥")
        if not checkin and not self.access_token:
            raise NewAPIError("插件未配置访问令牌（site.access_token）")

        url = f"{self.base_url}{path}"
        last_error: Exception | None = None

        for attempt in range(retries + 1):
            try:
                async with self._semaphore:
                    session = await self._get_session()
                    async with session.request(
                        method, url, json=payload, headers=self._headers(checkin),
                        allow_redirects=not checkin,
                    ) as resp:
                        text = await resp.text()
                        content_type = (resp.headers.get("Content-Type") or "").lower()

                        if (
                            resp.status in (429, 500, 502, 503, 504)
                            and attempt < retries
                        ):
                            await asyncio.sleep(0.5 * (attempt + 1))
                            continue

                        if resp.status >= 500:
                            raise NewAPIError(
                                self._friendly_http_message(resp.status, ""), resp.status
                            )

                        if "application/json" not in content_type:
                            raise NewAPIError(
                                f"站点返回了非 JSON 响应（HTTP {resp.status}），"
                                "可能被 Cloudflare 拦截或地址配置错误",
                                resp.status,
                            )

                        try:
                            data = json.loads(text)
                        except ValueError as exc:
                            raise NewAPIError(
                                f"站点返回无法解析的 JSON（HTTP {resp.status}）",
                                resp.status,
                            ) from exc

                        if not isinstance(data, dict):
                            raise NewAPIError("站点返回格式异常", resp.status)

                        if resp.status >= 400 or not data.get("success", False):
                            message = str(data.get("message") or "")
                            raise NewAPIError(
                                self._friendly_http_message(resp.status, message),
                                resp.status,
                                str(data.get("code") or ""),
                            )

                        return data
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = exc
                if attempt < retries:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise NewAPIError("连接星芽站点失败，请稍后重试") from exc

        raise NewAPIError("请求星芽站点失败") from last_error

    async def get_user(self, user_id: int) -> dict[str, Any]:
        data = await self._request("GET", f"/api/user/{int(user_id)}")
        user = data.get("data")
        if not isinstance(user, dict):
            raise NewAPIError("站点未返回用户信息")
        return user

    async def add_quota(self, user_id: int, quota: int) -> None:
        # 注意：不做自动重试，避免“请求已生效但响应超时”导致重复发放。
        await self._request(
            "POST",
            "/api/user/manage",
            {
                "id": int(user_id),
                "action": "add_quota",
                "mode": "add",
                "value": int(quota),
            },
            retries=0,
        )

    def checkin_configured(self) -> bool:
        return bool(self._checkin_secret)

    def checkin_authorization_url(self, user_id: int, binding_id: str) -> str:
        expires = int(time.time()) + 600
        payload = f"xingya-checkin-bot:v1:{user_id}:{binding_id}:{expires}".encode("ascii")
        signature = hmac.digest(self._checkin_secret, payload, "sha256").hex()
        return f"{self.base_url}/checkin#qq-checkin={binding_id}.{expires}.{signature}"

    async def claim_checkin(self, binding_id: str) -> tuple[bool, int]:
        response = await self._request(
            "POST", "/api/xingya/checkin/bot-claim", {"binding_id": binding_id},
            retries=0, checkin=True,
        )
        data = response.get("data")
        if isinstance(data, dict):
            already = data.get("already_claimed")
            quota = data.get("quota_awarded")
            if type(already) is bool and type(quota) is int and quota >= 0:
                return already, quota
        raise NewAPIError("站点未返回可确认的签到结果")

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
