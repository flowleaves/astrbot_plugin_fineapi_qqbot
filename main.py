"""星芽 QQ 助手：群内账号绑定和试吃奖励。"""

from __future__ import annotations

import asyncio
import math
import re
import sys
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

# AstrBot 有的版本以包方式加载 main，有的版本把插件目录加入 sys.path 后加载 main。
# 这里同时兼容两种方式，并使用带前缀的包名避免与其他插件的 core 冲突。
_PLUGIN_DIR = str(Path(__file__).resolve().parent)
if _PLUGIN_DIR not in sys.path:
    sys.path.append(_PLUGIN_DIR)

try:
    from .fineapi_core.client import NewAPIClient, NewAPIError
    from .fineapi_core.quota import format_usd, format_yadian, usd_to_quota
    from .fineapi_core.store import Store
except ImportError:  # pragma: no cover
    from fineapi_core.client import NewAPIClient, NewAPIError
    from fineapi_core.quota import format_usd, format_yadian, usd_to_quota
    from fineapi_core.store import Store

PLUGIN_NAME = "astrbot_plugin_fineapi_qqbot"
OFFICIAL_PLATFORMS = {"qq_official", "qq_official_webhook"}
BIND_CMD_RE = re.compile(
    r'\A(?:(?:<@!?[\w-]+>|<qqbot-at-user\s+id="[\w-]+"\s*/>)\s*)?'
    r'/?绑定(?:\s+(.+))?\Z'
)
ALREADY_BOUND = "你已绑定星芽账号。"
FIRST_BIND_GIFT = "official_group_first_bind"


class FineAPIQQBot(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config or {}
        self.data_dir = self._resolve_data_dir()
        self.store = Store(self.data_dir / "fineapi.db")
        self.client = NewAPIClient(
            str(self._cfg("site.base_url", "https://xingya.site")),
            str(self._cfg("site.access_token", "")),
            admin_user_id=int(self._cfg("site.admin_user_id", 0) or 0),
            timeout_seconds=int(self._cfg("site.timeout_seconds", 10) or 10),
            max_concurrent_requests=int(
                self._cfg("site.max_concurrent_requests", 12) or 12
            ),
        )
        self._ready = False
        self._ready_lock = asyncio.Lock()

    async def initialize(self):
        await self._ensure_ready()

    async def terminate(self):
        await self.client.close()
        await self.store.close()

    async def _ensure_ready(self):
        if self._ready:
            return
        async with self._ready_lock:
            if self._ready:
                return
            await self.store.connect()
            try:
                stale = await self.store.mark_stale_pending_unknown(600)
                if stale:
                    logger.warning(
                        "[fineapi] %s 条试吃奖励记录停留在 pending，已标记为 unknown", stale
                    )
            except Exception as exc:  # 不阻塞插件启动
                logger.warning("[fineapi] 清理 pending 记录失败: %s", exc)
            self._ready = True
            if not self.client.configured():
                logger.warning(
                    "[fineapi] 尚未配置站点地址或管理员 PAT，绑定与发放奖励可能失败"
                )
            else:
                logger.info("[fineapi] 星芽助手已就绪")

    # ---------- 配置与工具 ----------

    @staticmethod
    def _resolve_data_dir() -> Path:
        name = PLUGIN_NAME
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            base = Path(get_astrbot_data_path()) / "plugin_data" / name
        except Exception:
            try:
                from astrbot.api.star import StarTools

                base = Path(StarTools.get_data_dir(name))
            except Exception:
                base = Path("data") / "plugin_data" / name
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _cfg(self, path: str, default: Any = None) -> Any:
        node: Any = self.config
        for part in str(path).split("."):
            if node is None:
                return default
            try:
                node = node.get(part)
            except AttributeError:
                return default
        return default if node is None else node

    def _gift_new_user_id_after(self) -> int:
        try:
            value = int(self._cfg("gift.new_user_id_after", 8352) or 0)
        except (TypeError, ValueError):
            value = 8352
        return max(0, value)

    def _is_old_gift_user(self, user_id: int) -> bool:
        threshold = self._gift_new_user_id_after()
        return threshold > 0 and int(user_id) <= threshold

    def _gift_amount_usd(self) -> float:
        try:
            amount = float(self._cfg("gift.amount_usd", 1.0) or 0)
        except (TypeError, ValueError):
            return 0
        return amount if math.isfinite(amount) and amount > 0 else 0

    def _quota_per_unit(self) -> int:
        try:
            value = int(self._cfg("site.quota_per_unit", 500000) or 500000)
        except (TypeError, ValueError):
            value = 500000
        return value if value > 0 else 500000

    @filter.regex(BIND_CMD_RE.pattern)
    async def bind(self, event: AstrMessageEvent):
        if (
            event.get_platform_name() not in OFFICIAL_PLATFORMS
            or not event.is_at_or_wake_command
        ):
            return
        group_id = event.get_group_id()
        raw_message = event.message_obj.raw_message
        # The official adapters also give QQ channel events a group_id.
        if not group_id or getattr(raw_message, "group_openid", None) != group_id:
            return

        match = BIND_CMD_RE.fullmatch(event.message_str.strip())
        if match is None:
            return
        # AstrBot's default model runs only while call_llm is false.
        event.should_call_llm(True)
        username = (match[1] or "").strip()
        if not username or len(username) > 20:
            yield event.plain_result("用法：/绑定 <星芽用户名>。")
            return
        openid = event.get_sender_id()
        if not openid:
            return

        try:
            await self._ensure_ready()
            binding = await self.store.get_binding(openid)
            if binding is not None:
                # The same command may resume a first binding after a definite
                # issuance failure or a restart before the grant was reserved.
                if (binding["username"] != username
                    or binding["gift_reason"] != FIRST_BIND_GIFT
                    or binding["gift_state"] not in {"none", "failed"}):
                    yield event.plain_result(ALREADY_BOUND)
                    return
                user_id = binding["newapi_user_id"]

            try:
                user = await self.client.lookup_binding_user(username)
            except NewAPIError as exc:
                if exc.status == 404:
                    yield event.plain_result("绑定失败：用户名错误。")
                else:
                    logger.warning("[fineapi] 无法查询绑定目标，站点状态码=%s", exc.status)
                    yield event.plain_result("绑定失败：暂时无法查询星芽账号，请稍后重试。")
                return
            if user["username"] != username or (binding is not None and user["id"] != user_id):
                yield event.plain_result("绑定失败：用户名错误。")
                return
            if user["role"] >= 10:
                yield event.plain_result("该账号为管理员账号，已禁止绑定。")
                return
            if user["status"] != 1:
                yield event.plain_result("该账号当前不可绑定。")
                return

            user_id = user["id"]
            if binding is None:
                created, reason = await self.store.create_binding(
                    openid, user_id, username, gift_reason=FIRST_BIND_GIFT
                )
                if not created:
                    yield event.plain_result({
                        "qq_bound": ALREADY_BOUND,
                        "user_bound": "该星芽账号已被绑定。",
                    }.get(reason, "绑定失败：数据写入冲突，请稍后重试。"))
                    return
        except Exception:
            logger.exception("[fineapi] 绑定异常")
            yield event.plain_result("绑定失败：插件内部错误，请稍后重试。")
            return

        message = "✅ 绑定成功。" if binding is None else ALREADY_BOUND
        try:
            gift_text = await self._try_gift(openid, user_id)
        except Exception:
            logger.exception("[fineapi] 绑定成功后处理试吃奖励异常")
            gift_text = "试吃奖励处理遇到异常，请联系管理员核对。"
        yield event.plain_result(f"{message}\n{gift_text}" if gift_text else message)

    async def _try_gift(self, openid: str, user_id: int) -> str:
        if not bool(self._cfg("gift.enabled", True)):
            return "🎁 试吃奖励未开启。"

        if self._is_old_gift_user(user_id):
            await self.store.set_gift_state(
                openid, "skipped", reason=f"old_user<={self._gift_new_user_id_after()}",
                user_id=user_id,
            )
            return ""

        amount_usd = self._gift_amount_usd()
        quota = usd_to_quota(amount_usd, self._quota_per_unit())
        if quota <= 0:
            return "🎁 试吃奖励金额为 0，未发放。"

        reserved, state = await self.store.reserve_gift(
            openid, user_id, quota, "first_bind", require_binding=True
        )
        if not reserved:
            if state == "granted":
                grant = await self.store.get_gift_grant(openid, user_id)
                await self.store.set_gift_state(
                    openid, "granted", quota=grant["quota"],
                    reason="previously_granted", user_id=user_id,
                )
                if grant["platform_id"] == openid:
                    return "🎁 该QQ已经领取过试吃奖励。"
                return "🎁 试吃奖励已经领取过了。"
            if state in {"pending", "unknown"}:
                return "⚠️ 试吃奖励状态待核对，为避免重复发放已暂停自动领取。"
            return "⚠️ 试吃奖励发放状态冲突，请联系管理员核对。"

        try:
            await self.client.add_quota(user_id, quota)
        except NewAPIError as exc:
            # Only release the reservation when NewAPI returned a definite rejection.
            if exc.status == 0 or exc.status >= 500 or exc.code == "RESPONSE_INVALID":
                await self.store.mark_gift_unknown(openid, user_id, quota, "unconfirmed_response")
                await self.store.set_gift_state(
                    openid, "unknown", quota=quota, reason="unconfirmed_response", user_id=user_id
                )
                logger.warning("[fineapi] 试吃奖励结果未知 uid=%s status=%s", user_id, exc.status)
                return "⚠️ 试吃奖励发放结果未知（请求超时），请联系管理员核对后再补发。"

            await self.store.set_gift_state(
                openid, "failed", quota=quota, reason=FIRST_BIND_GIFT, user_id=user_id
            )
            await self.store.release_gift(openid)
            logger.warning("[fineapi] 试吃奖励发放失败 uid=%s status=%s", user_id, exc.status)
            return "⚠️ 试吃奖励发放失败，请稍后重试或联系管理员。"
        except Exception:
            await self.store.mark_gift_unknown(openid, user_id, quota, "unexpected_error")
            await self.store.set_gift_state(
                openid, "unknown", quota=quota, reason="unexpected_error", user_id=user_id
            )
            logger.exception("[fineapi] 试吃奖励发放异常 uid=%s", user_id)
            return "⚠️ 试吃奖励发放出现异常，请联系管理员核对。"

        if not await self.store.complete_gift(openid, user_id, quota, "first_bind"):
            logger.warning("[fineapi] 试吃奖励到账，但台账更新失败 uid=%s", user_id)
        await self.store.set_gift_state(
            openid, "granted", quota=quota, reason="first_bind", user_id=user_id
        )
        return (
            f"🎁 试吃奖励已到账：{format_usd(amount_usd)}"
            f"（{format_yadian(amount_usd * 100)}）"
        )
