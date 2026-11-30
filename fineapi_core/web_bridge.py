"""Internal endpoint used by NewAPI's signed-in console."""

import asyncio
import hmac
import json
import re
import time
from collections import OrderedDict

from aiohttp import web


QQ_NUMBER = re.compile(r"[1-9][0-9]{4,11}")
BRIDGE_SECRET = re.compile(r"[0-9a-fA-F]{64}")


class WebBindingBridge:
    def __init__(self, plugin, secret: str, group_id: str, platform_id: str, self_id: str):
        if not BRIDGE_SECRET.fullmatch(secret) or not QQ_NUMBER.fullmatch(group_id) or not platform_id:
            raise ValueError("web binding requires a bridge secret, QQ group, and OneBot platform ID")
        if self_id and not QQ_NUMBER.fullmatch(self_id):
            raise ValueError("invalid OneBot account number")
        self.plugin = plugin
        self.secret_header = f"Bearer {secret}".encode()
        self.group_id = group_id
        self.platform_id = platform_id
        self.self_id = self_id
        self.member_queries = asyncio.Semaphore(8)
        self.binding_requests: OrderedDict[str, tuple[str, float]] = OrderedDict()

    def app(self) -> web.Application:
        app = web.Application(client_max_size=2048)
        app.router.add_post("/v1/qq-binding", self.handle)
        return app

    def request_binding(self, username: str, qq: str) -> None:
        now = time.monotonic()
        self.binding_requests[username] = (qq, now + 600)
        self.binding_requests.move_to_end(username)
        while self.binding_requests:
            _, expiry = next(iter(self.binding_requests.values()))
            if expiry > now and len(self.binding_requests) <= 1024:
                break
            self.binding_requests.popitem(last=False)

    async def is_member(self, qq: str) -> bool:
        platform = self.plugin.context.get_platform_inst(self.platform_id)
        if platform is None or platform.meta().name != "aiocqhttp":
            raise RuntimeError("OneBot platform is unavailable")
        routing = {"self_id": self.self_id} if self.self_id else {}
        async with self.member_queries:
            member = await platform.get_client().call_action(
                "get_group_member_info", group_id=int(self.group_id),
                user_id=int(qq), no_cache=True, **routing,
            )
        return (
            isinstance(member, dict)
            and str(member.get("group_id")) == self.group_id
            and str(member.get("user_id")) == qq
            and member.get("role") in {"owner", "admin", "member"}
        )

    async def status(self, user_id: int, username: str, allow_bind: bool) -> dict:
        binding = await self.plugin.store.get_binding_by_user_id(user_id)
        qq = binding["qq"] if binding else ""
        grant = await self.plugin.store.get_gift_grant(qq, user_id)
        state = binding["gift_state"] if binding else "none"
        grant_state = grant["state"] if grant else "none"
        if "granted" in (state, grant_state):
            gift = "claimed"
        elif {state, grant_state} & {"pending", "unknown"}:
            gift = "review"
        elif not binding:
            gift = "unbound"
        elif (
            not self.plugin._cfg("gift.enabled", True)
            or not self.plugin.client.configured()
            or self.plugin._is_old_gift_user(user_id)
            or not self.plugin._gift_amount_usd()
        ):
            gift = "unavailable"
        elif state == "failed":
            gift = "failed"
        else:
            gift = "available"
        result = {"qq": qq, "gift": gift, "group_id": self.group_id, "allow_bind": allow_bind}
        pending = self.binding_requests.get(username)
        if allow_bind and not qq and pending and pending[1] > time.monotonic():
            result["suggested_qq"] = pending[0]
        return result

    async def handle(self, request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(auth, self.secret_header):
            return web.json_response({"code": "UNAUTHORIZED"}, status=401)
        if request.content_type != "application/json":
            return web.json_response({"code": "INVALID"}, status=400)
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeError, ValueError):
            return web.json_response({"code": "INVALID"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"code": "INVALID"}, status=400)
        action = body.get("action")
        user_id = body.get("user_id")
        role = body.get("role")
        username = body.get("username", "")
        qq = body.get("qq", "")
        if (
            action not in ("status", "bind", "unbind", "gift")
            or type(user_id) is not int or not 0 < user_id < 2**63
            or type(role) is not int or role <= 0
            or not isinstance(qq, str) or len(qq) > 128
            or (action != "status" and not qq)
            or not isinstance(username, str) or len(username) > 255
            or (action == "bind" and (not username or not QQ_NUMBER.fullmatch(qq)))
        ):
            return web.json_response({"code": "INVALID"}, status=400)

        store = self.plugin.store
        allow_bind = role < 10 or not self.plugin._cfg("binding.block_admin", True)
        if action == "bind":
            current = await store.get_binding_by_user_id(user_id)
            if current and current["qq"] == qq:
                return web.json_response(await self.status(user_id, username, allow_bind))
            if not allow_bind:
                return web.json_response({"code": "ROLE_NOT_ALLOWED"}, status=403)
            if current or await store.get_binding(qq):
                return web.json_response({"code": "BINDING_CONFLICT"}, status=409)
            try:
                member = await asyncio.wait_for(self.is_member(qq), timeout=4)
            except Exception:
                return web.json_response({"code": "MEMBERSHIP_UNAVAILABLE"}, status=503)
            if not member:
                return web.json_response({"code": "NOT_IN_GROUP"}, status=422)
            created, _ = await store.create_binding(qq, user_id, username)
            if not created:
                current = await store.get_binding_by_user_id(user_id)
                if not current or current["qq"] != qq:
                    return web.json_response({"code": "BINDING_CONFLICT"}, status=409)
            self.binding_requests.pop(username, None)
        elif action == "unbind":
            await store.delete_binding(qq, user_id=user_id)
        elif action == "gift":
            current = await store.get_binding_by_user_id(user_id)
            if not current or current["qq"] != qq:
                return web.json_response({"code": "BINDING_CHANGED"}, status=409)
            if (await self.status(user_id, username, allow_bind))["gift"] in {"available", "failed"}:
                await self.plugin._try_gift(qq, user_id, reason="web_claim")
        return web.json_response(await self.status(user_id, username, allow_bind))
