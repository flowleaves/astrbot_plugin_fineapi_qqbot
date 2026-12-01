import asyncio
import importlib.util
import logging
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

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
    def register_filter(matcher):
        def decorate(method):
            method.matches_message = matcher
            return method
        return decorate

    event.filter = SimpleNamespace(
        command=lambda command: register_filter(lambda text: text.split(maxsplit=1)[:1] == [command]),
        regex=lambda pattern: register_filter(re.compile(pattern).search),
    )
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


def group_message(
    text, group="test-group", platform="qq_official_webhook", sender="test-sender",
    *, channel=False, addressed=True,
):
    return SimpleNamespace(
        message_str=text,
        message_obj=SimpleNamespace(
            raw_message=SimpleNamespace(group_openid=None if channel else group)
        ),
        get_group_id=lambda: group,
        get_platform_name=lambda: platform,
        get_sender_id=lambda: sender,
        plain_result=lambda text: text,
        is_at_or_wake_command=addressed,
        should_call_llm=Mock(),
    )


@unittest.skipUnless(NewAPIError, "aiohttp is not installed")
class BindingCommandsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.bot = object.__new__(load_plugin())
        self.bot.config = {"access": {"group_openid": "test-group"}}
        self.bot._ensure_ready = AsyncMock()
        self.bot.store = Store(Path(directory.name) / "fineapi.db")
        self.addAsyncCleanup(self.bot.store.close)
        self.user = {"id": 8353, "username": "Alice  张", "role": 1, "status": 1}
        self.bot.client = SimpleNamespace(
            lookup_binding_user=AsyncMock(return_value=self.user),
            add_quota=AsyncMock(),
        )

    async def bind(self, text="/绑定 Alice  张", **source):
        return "".join([part async for part in self.bot.bind(group_message(text, **source))])

    async def test_new_users_receive_the_trial_automatically_once(self):
        self.assertIn("试吃奖励已到账", await self.bind())
        self.assertEqual("你已绑定星芽账号。", await self.bind())
        self.bot.client.lookup_binding_user.assert_awaited_once_with("Alice  张")
        self.bot.client.add_quota.assert_awaited_once_with(8353, 500000)

    async def test_user_at_threshold_can_bind_without_receiving_a_trial(self):
        self.user["id"] = 8352
        self.assertEqual("✅ 绑定成功。", await self.bind(platform="qq_official"))
        self.bot.client.add_quota.assert_not_awaited()

    async def test_binds_in_a_qq_group_without_a_configured_group_openid(self):
        self.bot.config.clear()
        self.assertIn("试吃奖励已到账", await self.bind(group="other"))

    async def test_old_group_configuration_does_not_restrict_binding(self):
        self.assertIn("试吃奖励已到账", await self.bind(group="other"))

    async def test_raw_group_at_command_reaches_plugin_and_suppresses_model_fallback(self):
        event = group_message('<@!123456> /绑定 Alice  张')
        self.assertTrue(self.bot.bind.matches_message(event.message_str))

        response = [part async for part in self.bot.bind(event)]

        self.assertIn("试吃奖励已到账", response[0])
        self.bot.client.lookup_binding_user.assert_awaited_once_with("Alice  张")
        event.should_call_llm.assert_called_once_with(True)

    async def test_qq_at_markup_replies_with_usage_without_using_the_model(self):
        event = group_message('<qqbot-at-user id="bot-openid"/> /绑定')
        self.assertTrue(self.bot.bind.matches_message(event.message_str))

        response = [part async for part in self.bot.bind(event)]

        self.assertIn("用法", response[0])
        self.bot.client.lookup_binding_user.assert_not_awaited()
        event.should_call_llm.assert_called_once_with(True)

    async def test_normalized_group_at_command_matches_registered_filter(self):
        event = group_message('绑定 Alice  张', platform="qq_official")
        self.assertTrue(self.bot.bind.matches_message(event.message_str))
        self.assertIn("试吃奖励已到账", await self.bind(event.message_str, platform="qq_official"))

    async def test_non_group_or_unaddressed_events_never_reach_lookup(self):
        for source in (
            {"group": ""}, {"channel": True}, {"platform": "aiocqhttp"},
            {"sender": ""}, {"addressed": False},
        ):
            with self.subTest(source=source):
                self.assertEqual("", await self.bind(**source))
        self.bot.client.lookup_binding_user.assert_not_awaited()

    async def test_missing_or_long_username_never_reaches_lookup(self):
        for text in ("/绑定", f"/绑定 {'a' * 21}"):
            self.assertIn("用法", await self.bind(text))
        self.bot.client.lookup_binding_user.assert_not_awaited()

    async def test_admin_disabled_and_nonmatching_users_are_not_bound(self):
        self.assertIn("用户名错误", await self.bind("/绑定 alice"))
        self.user["role"] = 10
        self.assertIn("管理员账号", await self.bind())
        self.user["role"] = 1
        self.user["status"] = 2
        self.assertIn("当前不可绑定", await self.bind())
        self.assertIsNone(await self.bot.store.get_binding("test-sender"))
        self.bot.client.add_quota.assert_not_awaited()

    async def test_historical_onebot_binding_is_kept(self):
        await self.bot.store.create_binding("12345678", 8353, "Alice  张")
        self.assertIn("已被绑定", await self.bind())
        self.assertEqual((await self.bot.store.get_binding("12345678"))["newapi_user_id"], 8353)
        self.bot.client.add_quota.assert_not_awaited()

    async def test_legacy_grant_blocks_new_official_identity_for_same_account(self):
        await self.bot.store.complete_gift("12345678", 8353, 250000, "first_bind")
        self.assertIn("试吃奖励已经领取过了", await self.bind())
        self.bot.client.add_quota.assert_not_awaited()

    async def test_legacy_official_grant_blocks_same_openid_on_another_account(self):
        await self.bot.store.complete_gift("test-sender", 8354, 250000, "first_bind")
        self.assertIn("该QQ已经领取过试吃奖励", await self.bind())
        self.bot.client.add_quota.assert_not_awaited()

    async def test_same_command_resumes_after_definite_failure(self):
        self.bot.client.add_quota.side_effect = NewAPIError("rejected", 403)
        self.assertIn("发放失败", await self.bind())
        self.bot.client.add_quota.side_effect = None

        self.assertIn("试吃奖励已到账", await self.bind())
        self.assertEqual(2, self.bot.client.add_quota.await_count)

    async def test_unknown_result_does_not_retry_the_quota_write(self):
        self.bot.client.add_quota.side_effect = NewAPIError("connection dropped")
        self.assertIn("发放结果未知", await self.bind())
        self.assertIn("你已绑定", await self.bind())
        self.bot.client.add_quota.assert_awaited_once()

    async def test_concurrent_commands_make_at_most_one_quota_write(self):
        started = asyncio.Event()
        finish = asyncio.Event()

        async def add_quota(*args):
            started.set()
            await finish.wait()

        self.bot.client.add_quota.side_effect = add_quota
        first = asyncio.create_task(self.bind())
        try:
            await started.wait()
            self.assertIn("发放已暂停", await self.bind())
        finally:
            finish.set()
            await first
        self.bot.client.add_quota.assert_awaited_once()
