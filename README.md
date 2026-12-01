# 星芽 QQ 助手

AstrBot 插件，支持 QQ 群和私聊中的星芽账号绑定、试吃奖励和站内签到入口。适配 QQ 官方机器人、QQ 官方 Webhook 和 OneBot v11（aiocqhttp）。

| 命令 | 说明 |
|---|---|
| `/绑定 <用户名>` | 绑定星芽账号，例如 `/绑定 Alice` |
| `/解绑` | 解除当前会话使用的平台身份与星芽账号的绑定 |
| `/试吃奖励` | 领取或重试首次绑定的试吃奖励，兼容旧命令 `/领取首绑礼` |
| `/签到` | 获取站内签到链接 |
| `/星芽帮助` | 查看命令 |

管理员可在私聊使用 `/绑定查询 <平台用户ID或星芽ID>`、`/强制解绑 <平台用户ID>` 和 `/补发试吃奖励 <平台用户ID> [force]`。使用 `force` 前请先在星芽后台核对到账情况。

## 绑定

在星芽首页复制 `/绑定 用户名`。用户名区分大小写，内部字符和空格需要原样输入。站点按精确用户名查询账号。绑定、重复绑定和解绑的回复均省略星芽账号名和 ID。建议用私聊发送绑定命令，群友可以看到你自己发在群里的命令内容。

QQ 官方机器人使用平台 OpenID，同一个人在不同群或私聊中可能有不同的 OpenID。插件以当前平台身份查询绑定，每个星芽账号只能绑定到一个平台身份。OneBot 使用 QQ 号。

## 试吃奖励

奖励在首次绑定时尝试发放到星芽普通余额，保留原首绑礼的资格规则、金额配置及发放台账。默认发放 100 芽点（1 美元），限星芽 ID 大于 8352 的用户。原先已领过首绑礼的用户继续使用同一条发放记录，解绑再绑也不会重复领取。发放结果不确定时，由管理员核对后处理。

## 签到

发送 `/签到` 时，机器人回复站内签到链接。用户登录星芽网站后完成每日签到。

## 安装与配置

在 AstrBot WebUI → 插件 → 从仓库 URL 安装，填入：

```text
https://github.com/flowleaves/astrbot_plugin_fineapi_qqbot
```

绑定需要支持 `GET /api/xingya/qq-binding/user` 的 NewAPI 版本。在插件配置中填写 `site.base_url`（默认 `https://xingya.site`）和管理员 PAT `site.access_token`。`user:read` 用于绑定校验，`user:write` 用于发放试吃奖励。当前星芽版本可将 `site.admin_user_id` 留为 0。旧版需要 `New-Api-User` 头时填写管理员用户 ID。

可通过 `binding.allow_group`、`binding.allow_private` 和 `access.whitelist_groups` 限制可用会话。管理员权限来自 AstrBot 或 `access.admin_qqs`，QQ 官方机器人建议填管理员私聊时的 C2C OpenID。

升级时继续使用原来的 `AstrBot/data/plugin_data/astrbot_plugin_fineapi_qqbot/fineapi.db`，其中的绑定和奖励记录可直接读取。
