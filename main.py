"""星芽 QQ 助手：账号绑定、试吃奖励和站内签到入口。"""

from __future__ import annotations

import asyncio
import math
import re
import sys
import time
from pathlib import Path
from typing import Any

from aiohttp import web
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
    from .fineapi_core.quota import format_quota, format_usd, format_yadian, usd_to_quota
    from .fineapi_core.store import Store
    from .fineapi_core.web_bridge import QQ_NUMBER, WebBindingBridge
except ImportError:  # pragma: no cover
    from fineapi_core.client import NewAPIClient, NewAPIError
    from fineapi_core.quota import format_quota, format_usd, format_yadian, usd_to_quota
    from fineapi_core.store import Store
    from fineapi_core.web_bridge import QQ_NUMBER, WebBindingBridge

PLUGIN_NAME = "astrbot_plugin_fineapi_qqbot"
BIND_CMD_RE = re.compile(r"/?(?:绑定ID|绑定|bind)(?:\s+(.*))?", re.IGNORECASE | re.DOTALL)
BIND_USAGE = "用法：/绑定 <用户名> <ID>，例如 /绑定 Alice 123。ID 必须为正整数。"
BIND_REQUIRED = "请先发送 /绑定 <用户名> <ID>。"
BIND_MISMATCH = "绑定失败：ID 或用户名错误。"
ALREADY_BOUND = "你已绑定星芽账号。更换账号前请先发送 /解绑。"
FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
MAX_USER_ID = 2**63 - 1

GIFT_STATE_LABELS = {
    "none": "未发放",
    "pending": "发放中",
    "granted": "已发放",
    "failed": "发放失败",
    "unknown": "状态待核对",
    "skipped": "不发放（老用户）",
}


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
            direct_checkin_secret=str(self._cfg("checkin.direct_secret", "")),
        )
        self._ready = False
        self._ready_lock = asyncio.Lock()
        self.web_bridge: WebBindingBridge | None = None
        self._web_runner: web.AppRunner | None = None

    # ---------- 生命周期 ----------

    async def initialize(self):
        await self._ensure_ready()
        if bool(self._cfg("web_binding.enabled", False)):
            runner = None
            try:
                bridge = WebBindingBridge(
                    self,
                    str(self._cfg("web_binding.secret", "")).strip(),
                    str(self._cfg("web_binding.group_id", "")).strip(),
                    str(self._cfg("web_binding.platform_id", "")).strip(),
                    str(self._cfg("web_binding.bot_qq", "")).strip(),
                )
                if not self._group_allowed(bridge.group_id):
                    raise ValueError("web binding group must permit group commands")
                runner = web.AppRunner(bridge.app(), access_log=None)
                await runner.setup()
                await web.TCPSite(
                    runner, str(self._cfg("web_binding.host", "127.0.0.1")),
                    int(self._cfg("web_binding.port", 8769)),
                ).start()
                self._web_runner = runner
                self.web_bridge = bridge
                logger.info("[fineapi] 网页 QQ 绑定接口已启动")
            except Exception:
                if runner is not None:
                    await runner.cleanup()
                logger.exception("[fineapi] 网页 QQ 绑定接口启动失败")

    async def terminate(self):
        if self._web_runner is not None:
            await self._web_runner.cleanup()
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

    def _is_group(self, event: AstrMessageEvent) -> bool:
        return bool(event.get_group_id())

    def _allowed(self, event: AstrMessageEvent) -> bool:
        if self._is_group(event):
            return self._group_allowed(str(event.get_group_id()))
        return bool(self._cfg("binding.allow_private", True))

    def _group_allowed(self, group_id: str) -> bool:
        whitelist = [
            str(item).strip()
            for item in (self._cfg("access.whitelist_groups", []) or [])
            if str(item).strip()
        ]
        return bool(self._cfg("binding.allow_group", True)) and (
            not whitelist or group_id in whitelist
        )

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        try:
            if event.is_admin():
                return True
        except Exception:
            pass
        qq = str(event.get_sender_id()).strip()
        admins = {
            str(item).strip()
            for item in (self._cfg("access.admin_qqs", []) or [])
            if str(item).strip()
        }
        return qq in admins

    def _gift_new_user_id_after(self) -> int:
        try:
            value = int(self._cfg("gift.new_user_id_after", 8352) or 0)
        except (TypeError, ValueError):
            value = 8352
        return max(0, value)

    def _is_old_gift_user(self, user_id: int) -> bool:
        threshold = self._gift_new_user_id_after()
        return threshold > 0 and int(user_id) <= threshold

    def _binding_help(self) -> str:
        if self._cfg("web_binding.enabled", False) and self.client.base_url:
            return f"请先在星芽控制台首页绑定 QQ：\n{self.client.base_url}/dashboard"
        return BIND_REQUIRED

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

    def _fmt_quota(self, quota: int | float | None) -> str:
        return format_quota(
            quota,
            self._quota_per_unit(),
            show_yadian=bool(self._cfg("ui.show_yadian", True)),
            show_cny=bool(self._cfg("ui.show_cny", False)),
            exchange_rate=float(self._cfg("ui.exchange_rate", 7.2) or 7.2),
        )

    @staticmethod
    def _parse_bind_args(
        event: AstrMessageEvent, username_arg: str, user_id_arg: str
    ) -> tuple[str, int, bool] | None:
        raw = str(getattr(event, "message_str", "") or "").strip()
        match = BIND_CMD_RE.fullmatch(raw)
        args = (match[1] or "") if match else f"{username_arg} {user_id_arg}".strip()
        parts = args.rsplit(None, 1)
        if len(parts) != 2:
            return None

        username, raw_id = parts
        digits = raw_id.translate(FULLWIDTH_DIGITS)
        legacy_order = False
        if not (digits.isascii() and digits.isdecimal()):
            raw_id, username = args.split(None, 1)
            digits = raw_id.translate(FULLWIDTH_DIGITS)
            legacy_order = True

        digits = digits.lstrip("0")
        if not (1 <= len(digits) <= 19 and digits.isascii() and digits.isdecimal()):
            return None
        user_id = int(digits)
        if user_id > MAX_USER_ID:
            return None
        return username, user_id, legacy_order

    def _admin_command_error(self, event: AstrMessageEvent) -> str | None:
        if not self._is_admin(event):
            return "该命令仅管理员可用。"
        if self._is_group(event):
            return "请私聊机器人执行该管理命令。"
        return None

    @staticmethod
    def _fmt_time(timestamp: Any) -> str:
        try:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(timestamp)))
        except (TypeError, ValueError, OSError):
            return "-"

    # ---------- 用户命令 ----------

    @filter.command("绑定", alias={"绑定ID", "bind"})
    async def bind(self, event: AstrMessageEvent, username: str = "", user_id: str = ""):
        if not self._allowed(event):
            return
        if bool(self._cfg("web_binding.enabled", False)):
            bridge = getattr(self, "web_bridge", None)
            if not bridge or not self.client.base_url:
                yield event.plain_result("网页绑定暂不可用，请稍后再试。")
                return
            raw = BIND_CMD_RE.fullmatch(str(getattr(event, "message_str", "") or "").strip())
            requested_name = (raw[1] or "").strip() if raw else username.strip()
            qq = str(event.get_sender_id()).strip()
            if not requested_name or len(requested_name) > 64:
                yield event.plain_result("用法：/绑定 <星芽用户名>。")
                return
            if (
                str(event.get_group_id()) == bridge.group_id
                and getattr(event, "get_platform_id", lambda: "")() == bridge.platform_id
                and QQ_NUMBER.fullmatch(qq)
            ):
                try:
                    await self._ensure_ready()
                    if await self.store.get_binding(qq):
                        yield event.plain_result(ALREADY_BOUND)
                        return
                    bridge.request_binding(requested_name, qq)
                except Exception:
                    logger.exception("[fineapi] 群内发起网页绑定失败")
                    yield event.plain_result("暂时无法发起绑定，请稍后重试。")
                    return
            yield event.plain_result(
                f"请登录星芽，在控制台首页绑定 QQ：\n{self.client.base_url}/dashboard"
            )
            return
        args = self._parse_bind_args(event, username, user_id)
        if args is None:
            yield event.plain_result(BIND_USAGE)
            return
        username, uid, legacy_order = args
        qq = str(event.get_sender_id()).strip()

        try:
            await self._ensure_ready()
            if await self.store.get_binding(qq):
                yield event.plain_result(ALREADY_BOUND)
                return

            try:
                user = await self.client.get_user(uid)
            except NewAPIError as exc:
                # NewAPI 的 GetUser 可能用 HTTP 200 返回 GORM 的记录不存在错误。
                if exc.status == 404 or (
                    exc.status == 200 and exc.message.strip().lower() in {
                        "record not found", "user does not exist", "用户不存在",
                    }
                ):
                    yield event.plain_result(BIND_MISMATCH)
                else:
                    logger.warning("[fineapi] 无法查询绑定目标，站点状态码=%s", exc.status)
                    yield event.plain_result("绑定失败：暂时无法查询星芽账号，请稍后重试。")
                return

            if str(user.get("id")) != str(uid) or user.get("username") != username:
                yield event.plain_result(BIND_MISMATCH)
                return
            if int(user.get("role") or 1) >= 10 and bool(self._cfg("binding.block_admin", True)):
                yield event.plain_result("该账号为管理员账号，已禁止绑定。")
                return
            if int(user.get("status", 1)) != 1:
                yield event.plain_result("该账号当前不可绑定。")
                return

            created, reason = await self.store.create_binding(qq, uid, username)
            if not created:
                message = {
                    "qq_bound": ALREADY_BOUND,
                    "user_bound": "该星芽账号已被绑定。",
                }.get(reason, "绑定失败：数据写入冲突，请稍后重试。")
                yield event.plain_result(message)
                return
        except Exception:
            logger.exception("[fineapi] 绑定异常")
            yield event.plain_result("绑定失败：插件内部错误，请稍后重试。")
            return

        lines = ["✅ 绑定成功。发送 /签到 领取每日签到奖励。"]
        if legacy_order:
            lines.append("下次可使用 /绑定 <用户名> <ID>。")
        try:
            gift_text = await self._try_gift(qq, uid)
            if gift_text:
                lines.append(gift_text)
        except Exception:
            logger.exception("[fineapi] 绑定成功后处理试吃奖励异常")
            lines.append("试吃奖励处理遇到异常，可发送 /试吃奖励 查询或重试。")
        yield event.plain_result("\n".join(lines))

    @filter.command("解绑", alias={"取消绑定", "unbind"})
    async def unbind(self, event: AstrMessageEvent):
        if not self._allowed(event):
            return
        try:
            await self._ensure_ready()
            if await self.store.delete_binding(str(event.get_sender_id()).strip()):
                yield event.plain_result("✅ 已解除绑定。")
            else:
                yield event.plain_result("你还没有绑定星芽账号。")
        except Exception:
            logger.exception("[fineapi] 解绑异常")
            yield event.plain_result("解绑失败：插件内部错误，请稍后重试。")

    @filter.command("试吃奖励", alias={"领取试吃奖励", "领取首绑礼", "首绑礼", "领取礼物"})
    async def claim_gift(self, event: AstrMessageEvent):
        if not self._allowed(event):
            return
        qq = str(event.get_sender_id()).strip()
        try:
            await self._ensure_ready()
            binding = await self.store.get_binding(qq)
            if not binding:
                yield event.plain_result(self._binding_help())
                return
            text = await self._try_gift(qq, int(binding["newapi_user_id"]))
            yield event.plain_result(text or "当前没有可领取的试吃奖励。")
        except Exception:
            logger.exception("[fineapi] 领取试吃奖励异常")
            yield event.plain_result("领取失败：插件内部错误，请稍后重试。")

    @filter.command("签到")
    async def checkin(self, event: AstrMessageEvent):
        if not self._allowed(event):
            return
        try:
            await self._ensure_ready()
            binding = await self.store.get_binding(str(event.get_sender_id()).strip())
        except Exception:
            logger.exception("[fineapi] 查询签到所需的绑定记录失败")
            yield event.plain_result("暂时无法查询绑定状态，请稍后重试。")
            return

        if not binding:
            yield event.plain_result(self._binding_help())
            return
        if not self.client.checkin_configured():
            if str(self._cfg("checkin.direct_secret", "")).strip():
                yield event.plain_result("群内直签配置无效，请联系管理员。")
                return
            if not self.client.base_url:
                yield event.plain_result("签到入口暂未配置，请联系管理员。")
                return
            yield event.plain_result(
                "群内直签尚未启用，可使用站内签到：\n"
                f"{self.client.base_url}/checkin"
            )
            return

        try:
            already, quota = await self.client.claim_checkin(
                int(binding["newapi_user_id"]), str(binding["username"])
            )
        except NewAPIError as exc:
            messages = {
                "XINGYA_QQ_CHECKIN_BINDING_INVALID": "绑定信息已失效，请解绑后重新绑定。",
                "XINGYA_QQ_CHECKIN_PAUSED": "星芽签到暂时停止领取。",
                "XINGYA_QQ_CHECKIN_GROUP_UNAVAILABLE": "当前账号暂不能使用签到分组。",
                "XINGYA_QQ_CHECKIN_AUTH_FAILED": "签到请求验证失败，请联系管理员。",
                "XINGYA_QQ_CHECKIN_DISABLED": "群内直签尚未启用，请联系管理员。",
                "CHECKIN_CRYPTO_UNAVAILABLE": "机器人签到组件缺失，请联系管理员。",
            }
            message = messages.get(exc.code)
            if message is None:
                message = (
                    "请求过于频繁，请稍后再试。" if exc.status == 429
                    else "暂时无法确认签到结果，请稍后重试。"
                )
            yield event.plain_result(message)
            return
        except Exception:
            logger.exception("[fineapi] QQ 签到异常")
            yield event.plain_result("暂时无法确认签到结果，请稍后重试。")
            return
        result = "本轮已签到" if already else "✅ 签到成功"
        yield event.plain_result(f"{result}，签到额度：{self._fmt_quota(quota)}。")

    @filter.command("星芽帮助", alias={"芽点帮助", "帮助", "用户命令", "管理命令"})
    async def help_cmd(self, event: AstrMessageEvent):
        if not self._allowed(event):
            return
        lines = [
            "🌱 星芽助手",
            (
                "/绑定 <用户名>  在官方群发起网页绑定"
                if self._cfg("web_binding.enabled", False)
                else "/绑定 <用户名> <ID>  绑定星芽账号"
            ),
            "/解绑  解除绑定",
            "/试吃奖励  领取首次绑定的试吃奖励",
            "/签到  领取星芽每日签到奖励",
        ]
        if self._is_admin(event):
            lines.extend([
                "管理员请在私聊使用：",
                "/强制解绑 <平台用户ID>",
                "/绑定查询 <平台用户ID或星芽ID>",
                "/补发试吃奖励 <平台用户ID> [force]",
            ])
        yield event.plain_result("\n".join(lines))

    # ---------- 管理命令 ----------

    @filter.command("强制解绑", alias={"管理员解绑"})
    async def admin_unbind(self, event: AstrMessageEvent, target_id: str = ""):
        """管理员：强制解除某个平台用户的绑定。"""
        if not self._allowed(event):
            return
        error = self._admin_command_error(event)
        if error:
            yield event.plain_result(error)
            return
        await self._ensure_ready()
        target = str(target_id or "").strip()
        if not target:
            yield event.plain_result("用法：/强制解绑 <平台用户ID>")
            return
        try:
            binding = await self.store.get_binding(target)
            if not binding:
                yield event.plain_result(f"平台用户 {target} 没有绑定记录。")
                return
            await self.store.delete_binding(target)
            yield event.plain_result("✅ 已强制解绑。")
        except Exception:
            logger.exception("[fineapi] 强制解绑异常 target=%s", target)
            yield event.plain_result("操作失败：插件内部错误。")

    @filter.command("绑定查询", alias={"查询绑定"})
    async def admin_lookup(self, event: AstrMessageEvent, keyword: str = ""):
        """管理员：按平台用户 ID 或星芽用户 ID 查询绑定。"""
        if not self._allowed(event):
            return
        error = self._admin_command_error(event)
        if error:
            yield event.plain_result(error)
            return
        await self._ensure_ready()
        keyword = str(keyword or "").strip()
        if not keyword:
            yield event.plain_result("用法：/绑定查询 <平台用户ID或星芽用户ID>")
            return
        try:
            binding = await self.store.find_binding(keyword)
            if not binding:
                if keyword.isdigit():
                    grant = await self.store.get_gift_grant(user_id=int(keyword))
                    if grant:
                        state = GIFT_STATE_LABELS.get(
                            str(grant.get("state")), str(grant.get("state"))
                        )
                        yield event.plain_result(
                            "未找到当前绑定记录，但存在发放台账：\n"
                            f"平台用户：{grant['platform_id']}\n"
                            f"星芽用户 ID：{grant['newapi_user_id']}\n"
                            f"状态：{state}\n"
                            f"额度：{self._fmt_quota(grant.get('quota'))}"
                        )
                        return
                yield event.plain_result(f"未找到与 {keyword} 相关的绑定记录。")
                return
            state = GIFT_STATE_LABELS.get(
                str(binding.get("gift_state")), str(binding.get("gift_state"))
            )
            lines = [
                f"平台用户：{binding['qq']}",
                f"星芽账号：{binding['username']}（ID {binding['newapi_user_id']}）",
                f"绑定时间：{self._fmt_time(binding.get('bound_at'))}",
                f"试吃奖励：{state}",
            ]
            if binding.get("gift_quota"):
                lines.append(f"礼物额度：{self._fmt_quota(binding['gift_quota'])}")
            if binding.get("gift_reason"):
                lines.append(f"备注：{binding['gift_reason']}")
            yield event.plain_result("\n".join(lines))
        except Exception:
            logger.exception("[fineapi] 绑定查询异常 keyword=%s", keyword)
            yield event.plain_result("查询失败：插件内部错误。")

    @filter.command("补发试吃奖励", alias={"补发首绑礼", "补发礼物"})
    async def admin_regrant(
        self, event: AstrMessageEvent, target_id: str = "", force: str = ""
    ):
        """管理员：补发试吃奖励。状态异常时需加 force。"""
        if not self._allowed(event):
            return
        error = self._admin_command_error(event)
        if error:
            yield event.plain_result(error)
            return
        await self._ensure_ready()
        target = str(target_id or "").strip()
        if not target:
            yield event.plain_result("用法：/补发试吃奖励 <平台用户ID> [force]")
            return
        try:
            binding = await self.store.get_binding(target)
            if not binding:
                yield event.plain_result(f"平台用户 {target} 没有绑定记录。")
                return
            force_flag = str(force or "").strip().lower() in {"force", "强制", "1", "true"}
            uid = int(binding["newapi_user_id"])
            if not force_flag and self._is_old_gift_user(uid):
                yield event.plain_result(
                    f"该账号为老用户（ID {uid} ≤ {self._gift_new_user_id_after()}），"
                    "默认不发放；确需补发请加 force。"
                )
                return
            text = await self._try_gift(
                target, uid, force=force_flag, reason="manual"
            )
            yield event.plain_result(text or "未执行发放。")
        except Exception:
            logger.exception("[fineapi] 补发试吃奖励异常 target=%s", target)
            yield event.plain_result("操作失败：插件内部错误。")

    # ---------- 试吃奖励 ----------

    async def _try_gift(
        self, qq: str, user_id: int, *, force: bool = False, reason: str = "first_bind"
    ) -> str:
        if not bool(self._cfg("gift.enabled", True)):
            return "🎁 试吃奖励未开启。"

        binding = await self.store.get_binding(qq)
        if not binding or int(binding["newapi_user_id"]) != user_id:
            return "找不到绑定记录，请先绑定。"

        if not force and str(binding.get("gift_state") or "none") == "granted":
            return await self._gift_already_claimed(qq)

        # 老用户（ID <= 阈值）不发放试吃奖励，也不对用户提示；
        # 仍然记录 skipped 便于管理员查询。管理员 force 可人工补发。
        if not force and self._is_old_gift_user(int(user_id)):
            threshold = self._gift_new_user_id_after()
            if str(binding.get("gift_state") or "none") != "skipped":
                await self.store.set_gift_state(
                    qq, "skipped", quota=0, reason=f"old_user<={threshold}", user_id=user_id
                )
            return ""

        amount_usd = self._gift_amount_usd()
        quota = usd_to_quota(amount_usd, self._quota_per_unit())
        if quota <= 0:
            return "🎁 试吃奖励金额为 0，未发放。"

        # 发放台账独立于绑定关系：解绑/重绑后仍然有效，防止重复领取。
        grant = await self.store.get_gift_grant(qq, user_id)
        if not force and grant:
            grant_state = str(grant.get("state") or "")
            grant_quota = int(grant.get("quota") or quota)
            if grant_state == "granted":
                await self._sync_binding_gift(
                    qq, user_id, "granted", grant_quota, "previously_granted"
                )
                return await self._gift_already_claimed(qq)
            if grant_state in {"pending", "unknown"}:
                await self._sync_binding_gift(
                    qq, user_id, grant_state, grant_quota, "grant_exists"
                )
                return (
                    "⚠️ 试吃奖励状态待核对，为避免重复发放已暂停自动领取。\n"
                    "请联系管理员使用 /补发试吃奖励 处理。"
                )

        if force:
            await self.store.add_log(qq, "force_gift", f"uid={user_id} quota={quota}")
        else:
            reserved, reserve_state = await self.store.reserve_gift(
                qq, user_id, quota, reason, require_binding=True
            )
            if not reserved:
                if reserve_state == "granted":
                    await self._sync_binding_gift(
                        qq, user_id, "granted", quota, "previously_granted"
                    )
                    return await self._gift_already_claimed(qq)
                if reserve_state in {"pending", "unknown"}:
                    return (
                        "⚠️ 试吃奖励状态待核对，为避免重复发放已暂停自动领取。\n"
                        "请联系管理员使用 /补发试吃奖励 处理。"
                    )
                return "⚠️ 试吃奖励发放状态冲突，请联系管理员核对。"

        await self.store.set_gift_state(qq, "pending", quota=quota, reason=reason, user_id=user_id)
        try:
            await self.client.add_quota(int(user_id), quota)
        except NewAPIError as exc:
            # 连接中断、服务端异常与无法解析的响应可能发生在额度已到账后。
            if exc.status == 0 or exc.status >= 500 or (
                200 <= exc.status < 300 and exc.code == "RESPONSE_INVALID"
            ):
                if not force:
                    await self.store.mark_gift_unknown(
                        qq, user_id, quota, str(exc.message)[:200]
                    )
                await self.store.set_gift_state(
                    qq, "unknown", quota=quota, reason=str(exc.message)[:200], user_id=user_id
                )
                logger.warning(
                    "[fineapi] 试吃奖励结果未知 qq=%s uid=%s: %s", qq, user_id, exc.message
                )
                return "⚠️ 试吃奖励发放结果未知（请求超时），请联系管理员核对后再补发。"

            if not force:
                await self.store.release_gift(qq)
            await self.store.set_gift_state(
                qq, "failed", quota=quota, reason=str(exc.message)[:200], user_id=user_id
            )
            logger.warning(
                "[fineapi] 试吃奖励发放失败 qq=%s uid=%s status=%s: %s",
                qq,
                user_id,
                exc.status,
                exc.message,
            )
            return "⚠️ 试吃奖励发放失败，请稍后重试或联系管理员。"
        except Exception:
            # 未预期的异常同样不能确定是否已到账，标记 unknown 并禁止自动重试。
            if not force:
                await self.store.mark_gift_unknown(qq, user_id, quota, "unexpected_error")
            await self.store.set_gift_state(
                qq, "unknown", quota=quota, reason="unexpected_error", user_id=user_id
            )
            logger.exception("[fineapi] 试吃奖励发放异常 qq=%s uid=%s", qq, user_id)
            return "⚠️ 试吃奖励发放出现异常，请联系管理员核对。"

        completed = await self.store.complete_gift(qq, user_id, quota, reason)
        if not completed:
            logger.warning(
                "[fineapi] 发放台账写入冲突（可能已有其他账号的领取记录）qq=%s uid=%s",
                qq,
                user_id,
            )
        await self.store.set_gift_state(qq, "granted", quota=quota, reason=reason, user_id=user_id)
        return (
            f"🎁 试吃奖励已到账：{format_usd(amount_usd)}"
            f"（{format_yadian(amount_usd * 100)}）"
        )

    async def _gift_already_claimed(self, qq: str) -> str:
        grant = await self.store.get_gift_grant(platform_id=qq)
        if grant and grant["state"] == "granted":
            return "🎁 该QQ已经领取过试吃奖励。"
        return "🎁 试吃奖励已经领取过了。"

    async def _sync_binding_gift(
        self, qq: str, user_id: int, state: str, quota: int, reason: str
    ) -> None:
        binding = await self.store.get_binding(qq)
        if binding and str(binding.get("gift_state") or "none") != state:
            await self.store.set_gift_state(qq, state, quota=quota, reason=reason, user_id=user_id)
