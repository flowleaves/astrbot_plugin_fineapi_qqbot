"""星芽管理 API 和专用签到 API 客户端。

只使用稳定的 Dashboard 管理接口：
- GET  /api/user/:id
- POST /api/user/manage   (action=add_quota, mode=add)

认证：Authorization: Bearer <个人访问令牌 PAT>
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

import aiohttp

CHECKIN_PATH = "/api/xingya/checkin/qq-bot-claim"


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
        direct_checkin_secret: str = "",
    ):
        self.base_url = (base_url or "").strip().rstrip("/")
        if self.base_url and not self.base_url.startswith(("http://", "https://")):
            self.base_url = "https://" + self.base_url
        self.access_token = (access_token or "").strip()
        self._checkin_key: bytes | None = None
        checkin_secret = direct_checkin_secret.strip()
        if len(checkin_secret) == 64:
            try:
                key = bytes.fromhex(checkin_secret)
                site = urlsplit(self.base_url)
                if (
                    len(key) == 32 and site.scheme == "https" and site.hostname
                    and site.username is None and site.password is None
                    and not (site.query or site.fragment)
                ):
                    self._checkin_key = hmac.digest(
                        key, b"xingya:qq-checkin:aes-gcm:v1", "sha256"
                    )
            except ValueError:
                pass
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

    def _headers(self, admin_auth: bool) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "fineapi-qqbot/0.7.0 (AstrBot)",
        }
        if not admin_auth:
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
        admin_auth: bool = True,
        allow_redirects: bool | None = None,
    ) -> dict[str, Any]:
        if not self.base_url:
            raise NewAPIError("插件未配置站点地址（site.base_url）")
        if admin_auth and not self.access_token:
            raise NewAPIError("插件未配置访问令牌（site.access_token）")

        url = f"{self.base_url}{path}"
        last_error: Exception | None = None

        for attempt in range(retries + 1):
            try:
                async with self._semaphore:
                    session = await self._get_session()
                    async with session.request(
                        method, url, json=payload, headers=self._headers(admin_auth),
                        allow_redirects=admin_auth if allow_redirects is None else allow_redirects,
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
                                "RESPONSE_INVALID",
                            )

                        try:
                            data = json.loads(text)
                        except ValueError as exc:
                            raise NewAPIError(
                                f"站点返回无法解析的 JSON（HTTP {resp.status}）",
                                resp.status,
                                "RESPONSE_INVALID",
                            ) from exc

                        if not isinstance(data, dict):
                            raise NewAPIError("站点返回格式异常", resp.status, "RESPONSE_INVALID")
                        if 200 <= resp.status < 300 and type(data.get("success")) is not bool:
                            raise NewAPIError("站点返回格式异常", resp.status, "RESPONSE_INVALID")

                        if not 200 <= resp.status < 300 or data.get("success") is not True:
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
            allow_redirects=False,
        )

    def checkin_configured(self) -> bool:
        return self._checkin_key is not None

    async def claim_checkin(self, user_id: int, username: str) -> tuple[bool, int]:
        key = self._checkin_key
        if key is None:
            raise NewAPIError("QQ 直签需要 HTTPS 站点和有效的签到专用密钥")
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except ImportError as exc:
            raise NewAPIError("插件缺少签到加密依赖", code="CHECKIN_CRYPTO_UNAVAILABLE") from exc

        nonce = secrets.token_bytes(12)
        data = json.dumps(
            {"user_id": user_id, "username": username, "issued_at": int(time.time())},
            ensure_ascii=False, separators=(",", ":"),
        ).encode()
        ciphertext = AESGCM(key).encrypt(nonce, data, f"POST {CHECKIN_PATH}".encode())
        envelope = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii").rstrip("=")
        response = await self._request(
            "POST", CHECKIN_PATH, {"envelope": envelope}, retries=0, admin_auth=False,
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
