# 星芽 QQ 助手

AstrBot 插件，使用 QQ 官方机器人处理新用户群绑定和首次绑定的试吃奖励。支持 QQ 官方 Webhook 和 WebSocket 适配器。

## 群内绑定

1. 登录星芽控制台，在「星芽首页」复制 `/绑定 用户名`。
2. 加入新用户 QQ 群，@星芽机器人并发送复制的命令。
3. 绑定成功时，机器人自动给符合条件的新用户发放一次试吃奖励。

按原样填写星芽用户名，区分大小写。每个星芽账号和群成员 OpenID 各只能绑定一次。绑定用于记录试吃资格。群内发送的命令对群成员可见，试吃发放到该用户名所对应的星芽站内普通余额。

默认发放 100 芽点，限星芽平台 ID 大于 8352 的用户。以上两项可以在插件配置中调整。沿用原有 SQLite 台账，按星芽账号和平台身份去重。确认未发放时，可在原群重发绑定命令。结果未知时由管理员核对到账情况。

## 安装与配置

1. 在 AstrBot 中安装 [星芽 QQ 助手](https://github.com/flowleaves/astrbot_plugin_fineapi_qqbot)，并给新用户群接入 [QQ 官方 Webhook](https://github.com/AstrBotDevs/AstrBot/wiki/zh-platform-qqofficial-webhook) 或 [QQ 官方 WebSocket](https://github.com/AstrBotDevs/AstrBot/wiki/en-platform-qqofficial-websockets)。
2. 更新 NewAPI 与插件。在插件里填写 `site.base_url` 和管理员 PAT `site.access_token`。查询精确用户名使用 `user:read`，发放试吃使用 `user:write`。
3. 把新用户群的 `group_openid` 填到 `access.group_openid`。QQ 群号用于邀请用户入群，机器人通过事件里的 `group_openid` 判断是否是配置的群。保持 AstrBot 的 `/` 唤醒前缀，确保官方适配器能接收群 @ 消息。
4. 继续使用原来的 `AstrBot/data/plugin_data/astrbot_plugin_fineapi_qqbot/fineapi.db`，原有绑定及发放记录会继续用于去重。

官方机器人只能取得 OpenID。旧 OneBot 的 QQ 号和官方 OpenID 无法直接换算。跨适配器仍按同一星芽账号去重。
