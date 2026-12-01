import importlib.util
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

from fineapi_core.store import Store

try:
    from fineapi_core.client import NewAPIError
except ModuleNotFoundError:
    NewAPIError = None


def load_plugin():
    # The command tests exercise handlers without starting an AstrBot instance.
    api = ModuleType("astrbot.api")
    api.AstrBotConfig = dict
    api.logger = logging.getLogger("fineapi-test")
    event = ModuleType("astrbot.api.event")
    event.AstrMessageEvent = object
    event.filter = SimpleNamespace(command=lambda *args, **kwargs: lambda method: method)
    star = ModuleType("astrbot.api.star")
    star.Context = object
    star.Star = object
    path = Path(__file__).resolve().parents[1] / "main.py"
    spec = importlib.util.spec_from_file_location("fineapi_plugin_under_test", path)
    plugin = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {
        "astrbot": ModuleType("astrbot"),
        "astrbot.api": api,
        "astrbot.api.event": event,
        "astrbot.api.star": star,
    }):
        spec.loader.exec_module(plugin)
    return plugin.FineAPIQQBot


def group_message(text):
    return SimpleNamespace(
        message_str=text,
        get_group_id=lambda: "test-group",
        get_sender_id=lambda: "test-sender",
        is_admin=lambda: True,
        plain_result=lambda text: text,
    )


@unittest.skipUnless(NewAPIError, "aiohttp is not installed")
class CommandsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot_class = load_plugin()
        self.bot = object.__new__(bot_class)
        self.bot.config = {}
        self.bot._ensure_ready = AsyncMock()
        self.bot._try_gift = AsyncMock(return_value="")
        self.bot.store = SimpleNamespace(
            get_binding=AsyncMock(return_value=None),
            create_binding=AsyncMock(return_value=(True, "")),
        )
        self.bot.client = SimpleNamespace(
            base_url="https://site.example",
            lookup_binding_user=AsyncMock(return_value={
                "id": 123, "username": "Alice", "role": 1, "status": 1,
            }),
        )

    async def bind(self, text):
        return "".join([part async for part in self.bot.bind(group_message(text))])

    async def test_duplicate_binding_does_not_disclose_account(self):
        self.bot.store.get_binding.return_value = {"username": "private-name", "newapi_user_id": 98765}
        response = await self.bind("/绑定 Alice")
        self.assertIn("已绑定", response)
        self.assertNotIn("private-name", response)
        self.assertNotIn("98765", response)
        self.bot.client.lookup_binding_user.assert_not_awaited()

    async def test_bad_format_does_not_lookup_account(self):
        for text in ("/绑定", "/绑定   ", f"/绑定 {'a' * 21}"):
            with self.subTest(text=text):
                self.assertIn("用法", await self.bind(text))
        self.bot.client.lookup_binding_user.assert_not_awaited()

    async def test_tolerates_formatting_but_requires_exact_account(self):
        response = await self.bind("  /绑定　Alice  ")
        self.assertIn("绑定成功", response)
        self.assertNotIn("Alice", response)
        self.bot.client.lookup_binding_user.assert_awaited_once_with("Alice")
        self.bot.store.create_binding.assert_awaited_once_with("test-sender", 123, "Alice")
        self.assertIn("用户名错误", await self.bind("/绑定 alice"))
        self.bot.store.create_binding.assert_awaited_once()

    async def test_preserves_username_internal_spaces(self):
        self.bot.client.lookup_binding_user.return_value["username"] = "Alice  Smith"
        self.assertIn("绑定成功", await self.bind("绑定 Alice  Smith"))
        self.assertIn("用户名错误", await self.bind("/绑定 Alice Smith"))
        self.bot.store.create_binding.assert_awaited_once_with("test-sender", 123, "Alice  Smith")

    async def test_unknown_username_and_unavailable_site_have_distinct_replies(self):
        self.bot.client.lookup_binding_user.side_effect = NewAPIError("User not found", 404)
        self.assertIn("用户名错误", await self.bind("/绑定 Alice"))
        self.bot.client.lookup_binding_user.side_effect = NewAPIError("private error detail", 503)
        response = await self.bind("/绑定 Alice")
        self.assertIn("稍后重试", response)
        self.assertNotIn("private error detail", response)

    async def test_other_account_binding_is_checked_after_name_matches(self):
        self.bot.store.create_binding.return_value = (False, "user_bound")
        self.assertIn("用户名错误", await self.bind("/绑定 Wrong"))
        self.bot.store.create_binding.assert_not_awaited()
        self.assertIn("已被绑定", await self.bind("/绑定 Alice"))

    async def test_admin_cannot_lookup_account_in_a_group(self):
        event = group_message("/绑定查询 123")
        response = [part async for part in self.bot.admin_lookup(event, "123")]
        self.assertEqual(response, ["请私聊机器人执行该管理命令。"])
        self.bot._ensure_ready.assert_not_awaited()

    async def test_checkin_links_to_the_configured_site_without_looking_up_binding(self):
        response = [part async for part in self.bot.checkin(group_message("/签到"))]
        self.assertEqual(response, ["请前往星芽网站完成每日签到：\nhttps://site.example/checkin"])
        self.bot._ensure_ready.assert_not_awaited()
        self.bot.store.get_binding.assert_not_awaited()
        self.bot.client.lookup_binding_user.assert_not_awaited()

    async def test_legacy_direct_checkin_config_still_links_to_the_site(self):
        self.bot.config = {"checkin": {"direct_secret": "ab" * 32}}
        self.bot.client.checkin_configured = lambda: True
        self.bot.client.claim_checkin = AsyncMock(return_value=(False, 10000))
        self.bot.store.get_binding.return_value = {"username": "Alice", "newapi_user_id": 123}
        event = group_message("/签到")
        event.get_group_id = lambda: ""

        response = [part async for part in self.bot.checkin(event)]

        self.assertEqual(response, ["请前往星芽网站完成每日签到：\nhttps://site.example/checkin"])
        self.bot.client.claim_checkin.assert_not_awaited()

    async def test_checkin_uses_default_site_if_no_base_url_is_configured(self):
        self.bot.client.base_url = ""
        response = [part async for part in self.bot.checkin(group_message("/签到"))]
        self.assertEqual(response, ["请前往星芽网站完成每日签到：\nhttps://xingya.site/checkin"])

    async def test_checkin_ignores_groups_outside_the_existing_whitelist(self):
        self.bot.config = {"access": {"whitelist_groups": ["other-group"]}}
        self.assertEqual([part async for part in self.bot.checkin(group_message("/签到"))], [])


@unittest.skipUnless(NewAPIError, "aiohttp is not installed")
class TrialGiftCommandsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.bot = object.__new__(load_plugin())
        self.bot.config = {"gift": {"enabled": True, "amount_usd": 1, "new_user_id_after": 8352}}
        self.bot._ensure_ready = AsyncMock()
        self.bot.store = Store(Path(directory.name) / "fineapi.db")
        self.addAsyncCleanup(self.bot.store.close)
        self.bot.client = SimpleNamespace(
            lookup_binding_user=AsyncMock(return_value={
                "id": 8989, "username": "test-new-user", "role": 1, "status": 1,
            }),
            add_quota=AsyncMock(),
        )

    async def bind_new_account(self):
        event = group_message("/绑定 test-new-user")
        return "\n".join([part async for part in self.bot.bind(event)])

    async def claim(self):
        event = group_message("/试吃奖励")
        return "\n".join([part async for part in self.bot.claim_gift(event)])

    async def test_new_account_on_previously_rewarded_qq_gets_the_qq_reason(self):
        await self.bot.store.create_binding("test-sender", 8600, "old-account")
        await self.bot.store.complete_gift("test-sender", 8600, 500000, "first_bind")
        await self.bot.store.delete_binding("test-sender")

        response = await self.bind_new_account()
        self.assertIn("绑定成功", response)
        self.assertIn("该QQ已经领取过试吃奖励", response)
        self.assertNotIn("8600", response)
        self.assertIn("该QQ已经领取过试吃奖励", await self.claim())
        self.bot.client.add_quota.assert_not_awaited()

    async def test_claim_keeps_the_account_reason_when_another_qq_was_rewarded(self):
        await self.bot.store.complete_gift("other-sender", 8989, 250000, "first_bind")

        self.assertIn("试吃奖励已经领取过了", await self.bind_new_account())
        self.assertIn("试吃奖励已经领取过了", await self.claim())
        self.bot.client.add_quota.assert_not_awaited()
