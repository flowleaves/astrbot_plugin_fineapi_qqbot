# 星芽 QQ 助手

AstrBot 插件，支持 QQ 群和私聊中的星芽账号绑定、试吃奖励和每日签到。适配 QQ 官方机器人、QQ 官方 Webhook 和 OneBot v11（aiocqhttp）。

| 命令 | 说明 |
|---|---|
| `/绑定 <用户名> <ID>` | 绑定星芽账号，例如 `/绑定 Alice 123` |
| `/解绑` | 解除当前会话使用的平台身份与星芽账号的绑定 |
| `/试吃奖励` | 领取或重试首次绑定的试吃奖励，兼容旧命令 `/领取首绑礼` |
| `/签到` | 绑定后直接领取星芽专属签到额度 |
| `/星芽帮助` | 查看命令 |

管理员可在私聊使用 `/绑定查询 <平台用户ID或星芽ID>`、`/强制解绑 <平台用户ID>` 和 `/补发试吃奖励 <平台用户ID> [force]`。使用 `force` 前请先在星芽后台核对到账情况。

## 绑定

用户名和 ID 必须属于同一个星芽账号，用户名按原样匹配，区分大小写。命令容忍首尾及分隔处的多余空白、ID 的全角数字和前导零，也兼容旧的 `/绑定 123 Alice` 写法。用户名内部的字符和空格需要原样输入。两项都是数字时按「用户名在前、ID 在后」解析。

参数缺失或 ID 格式不合法时提示命令用法。格式正确但账号找不到或用户名不匹配时统一提示「ID 或用户名错误」。绑定、重复绑定和解绑的回复均省略星芽账号名和 ID。建议用私聊发送绑定命令，群友可以看到你自己发在群里的命令内容。

QQ 官方机器人使用平台 OpenID，同一个人在不同群或私聊中可能有不同的 OpenID。插件以当前平台身份查询绑定，每个星芽账号只能绑定到一个平台身份。OneBot 使用 QQ 号。

## 试吃奖励

奖励在首次绑定时尝试发放到星芽普通余额，保留原首绑礼的资格规则、金额配置及发放台账。默认发放 100 芽点（1 美元），限星芽 ID 大于 8352 的用户。原先已领过首绑礼的用户继续使用同一条发放记录，解绑再绑也不会重复领取。发放结果不确定时，由管理员核对后处理。

## 签到

群内直签启用后，当前会话绑定成功即可直接发送 `/签到`。旧绑定也可直接使用。NewAPI 核对账号和签到资格，把奖励发到星芽专属签到钱包。网页与机器人共用同一领取轮次。

更新 NewAPI 和插件后，用 `openssl rand -hex 32` 生成一份独立密钥。把同一份密钥分别写入 NewAPI 环境变量 `XINGYA_QQ_BOT_CHECKIN_SECRET` 和插件配置 `checkin.direct_secret`，并将 `site.base_url` 设为 HTTPS 地址。插件通过认证加密请求专用领取接口，服务端校验时间并防止重放。多实例 NewAPI 使用同一个 Redis 保存请求重放状态。未配置直签时，插件返回网页签到入口。

## 安装与配置

在 AstrBot WebUI → 插件 → 从仓库 URL 安装，填入：

```text
https://github.com/flowleaves/astrbot_plugin_fineapi_qqbot
```

在插件配置中填写 `site.base_url`（默认 `https://xingya.site`）和管理员 PAT `site.access_token`。`user:read` 用于绑定校验，`user:write` 用于发放试吃奖励。当前星芽版本可将 `site.admin_user_id` 留为 0。旧版需要 `New-Api-User` 头时填写管理员用户 ID。

可通过 `binding.allow_group`、`binding.allow_private` 和 `access.whitelist_groups` 限制可用会话。管理员权限来自 AstrBot 或 `access.admin_qqs`，QQ 官方机器人建议填管理员私聊时的 C2C OpenID。

升级时继续使用原来的 `AstrBot/data/plugin_data/astrbot_plugin_fineapi_qqbot/fineapi.db`，其中的绑定和奖励记录可直接读取。
