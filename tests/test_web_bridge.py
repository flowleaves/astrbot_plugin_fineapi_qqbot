import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fineapi_core.store import Store
from test_commands import group_message, load_plugin

try:
    from fineapi_core.client import NewAPIError
    from fineapi_core.web_bridge import WebBindingBridge
except ModuleNotFoundError:
    WebBindingBridge = None


@unittest.skipUnless(WebBindingBridge, "aiohttp is not installed")
class BridgeTest(unittest.IsolatedAsyncioTestCase):
    secret = "ac" * 32
    group = "906445439"
    qq = "12345678"

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.bot = object.__new__(load_plugin())
        self.bot.store = Store(Path(self.temp.name) / "fineapi.db")
        self.addAsyncCleanup(self.bot.store.close)
        self.bot.config = {"gift": {"new_user_id_after": 0}, "web_binding": {"enabled": True}}
        self.bot._ensure_ready = AsyncMock()
        self.bot.client = SimpleNamespace(
            add_quota=AsyncMock(), configured=lambda: True, base_url="https://site.example",
        )
        self.onebot = AsyncMock(return_value={"group_id": int(self.group), "user_id": int(self.qq), "role": "member"})
        self.bot.context = SimpleNamespace(get_platform_inst=lambda _: SimpleNamespace(
            meta=lambda: SimpleNamespace(name="aiocqhttp"),
            get_client=lambda: SimpleNamespace(call_action=self.onebot),
        ))
        self.bridge = self.bot.web_bridge = WebBindingBridge(self.bot, self.secret, self.group, "onebot", "")

    async def call(self, action, user=42, qq=None, username="Alice", secret=None, role=1):
        request = SimpleNamespace(
            headers={"Authorization": "Bearer " + (self.secret if secret is None else secret)},
            content_type="application/json",
            json=AsyncMock(return_value={"action": action, "user_id": user, "username": username, "role": role, "qq": qq if qq is not None else self.qq}),
        )
        response = await self.bridge.handle(request)
        return response.status, json.loads(response.text)

    async def test_bind_checks_exact_member_and_does_not_award_automatically(self):
        status, data = await self.call("bind")
        self.assertEqual((status, data["qq"], data["gift"]), (200, self.qq, "available"))
        self.onebot.assert_awaited_once_with("get_group_member_info", group_id=int(self.group), user_id=int(self.qq), no_cache=True)
        self.bot.client.add_quota.assert_not_awaited()

    async def test_missing_member_and_unavailable_onebot_are_distinct(self):
        self.onebot.return_value = {"group_id": int(self.group), "user_id": 11111111, "role": "member"}
        self.assertEqual(await self.call("bind"), (422, {"code": "NOT_IN_GROUP"}))
        self.onebot.side_effect = TimeoutError
        self.assertEqual(await self.call("bind"), (503, {"code": "MEMBERSHIP_UNAVAILABLE"}))
        self.assertIsNone(await self.bot.store.get_binding(self.qq))

    async def test_unauthorized_bridge_call_has_no_side_effect(self):
        self.assertEqual(await self.call("bind", secret="wrong"), (401, {"code": "UNAUTHORIZED"}))
        self.onebot.assert_not_awaited()
        self.assertIsNone(await self.bot.store.get_binding(self.qq))

    async def test_website_binding_follows_existing_admin_policy(self):
        self.assertFalse((await self.call("status", role=10))[1]["allow_bind"])
        self.assertEqual((await self.call("bind", role=10))[0], 403)
        self.bot.config["binding"] = {"block_admin": False}
        self.assertEqual((await self.call("bind", role=10))[0], 200)

    async def test_legacy_binding_cannot_be_overwritten_or_unlinked_by_another_account(self):
        await self.bot.store.create_binding(self.qq, 99, "Legacy")
        self.assertEqual((await self.call("status", user=99))[1]["qq"], self.qq)
        self.assertEqual((await self.call("bind"))[0], 409)
        await self.call("unbind")
        self.assertEqual((await self.bot.store.get_binding(self.qq))["newapi_user_id"], 99)
        self.assertEqual((await self.call("unbind", user=99))[1]["qq"], "")

    async def test_group_request_only_prefills_logged_in_matching_username(self):
        event = group_message("/绑定 Alice")
        event.get_group_id = lambda: self.group
        event.get_sender_id = lambda: self.qq
        event.get_platform_id = lambda: "onebot"
        replies = [part async for part in self.bot.bind(event)]
        self.assertIn("https://site.example/dashboard", replies[0])
        self.assertIsNone(await self.bot.store.get_binding(self.qq))
        self.assertNotIn("suggested_qq", (await self.call("status", user=43, username="Bob"))[1])
        self.assertEqual((await self.call("status"))[1]["suggested_qq"], self.qq)

    async def test_concurrent_claim_and_rebind_keep_one_gift(self):
        await self.call("bind")
        await asyncio.gather(self.call("gift"), self.call("gift"))
        await self.call("unbind")
        status, data = await self.call("bind", user=43, username="Bob")
        self.assertEqual((status, data["gift"]), (200, "claimed"))
        self.assertEqual((await self.call("gift", user=43))[1]["gift"], "claimed")
        self.bot.client.add_quota.assert_awaited_once_with(42, 500000)

    async def test_ambiguous_site_failure_is_not_retried(self):
        await self.call("bind")
        self.bot.client.add_quota.side_effect = NewAPIError("Bad Gateway", 502)
        self.assertEqual((await self.call("gift"))[1]["gift"], "review")
        await self.call("gift")
        self.bot.client.add_quota.assert_awaited_once()
