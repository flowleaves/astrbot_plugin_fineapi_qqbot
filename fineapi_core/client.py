"""星芽账号查询与试吃奖励 API 客户端。

只使用稳定的 Dashboard 管理接口：
- GET  /api/xingya/qq-binding/user
- POST /api/user/manage   (action=add_quota, mode=add)

认证：Authorization: Bearer <个人访问令牌 PAT>
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import urlencode, urlsplit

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
    ):
        self.base_url = (base_url or "").strip().rstrip("/")
        if self.base_url and not self.base_url.startswith(("http://", "https://")):
            self.base_url = "https://" + self.base_url
        self.access_token = (access_token or "").strip()
        site = urlsplit(self.base_url)
        if not (site.scheme == "https" and site.hostname and
                site.username is None and site.password is None and
                not (site.query or site.fragment or site.path)):
            self.base_url = ""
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

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "fineapi-qqbot/0.8.0 (AstrBot)",
        }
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
    ) -> dict[str, Any]:
        if not self.base_url:
            raise NewAPIError("插件未配置站点地址（site.base_url）")
        if not self.access_token:
            raise NewAPIError("插件未配置访问令牌（site.access_token）")

        url = f"{self.base_url}{path}"
        last_error: Exception | None = None

        for attempt in range(retries + 1):
            try:
                async with self._semaphore:
                    session = await self._get_session()
                    async with session.request(
                        method, url, json=payload, headers=self._headers(),
                        allow_redirects=False,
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

    async def lookup_binding_user(self, username: str) -> dict[str, Any]:
        query = urlencode({"username": username})
        data = await self._request("GET", f"/api/xingya/qq-binding/user?{query}")
        user = data.get("data")
        if (
            not isinstance(user, dict) or not isinstance(user.get("username"), str)
            or any(type(user.get(field)) is not int for field in ("id", "role", "status"))
            or user["id"] <= 0
        ):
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

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
