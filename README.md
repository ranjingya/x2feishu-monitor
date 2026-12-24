# X2Feishu Monitor

监控 Tibo 的 X 动态和 Codex 额度重置，向多个飞书群发送双语卡片。

| 来源 | 默认周期 | 通知 |
|---|---|---|
| X | 60 秒 | 蓝色推文卡片，默认排除回复和纯转发 |
| Did Codex Reset | 90 秒 | 紫色重置预告、绿色完成通知，每 15 分钟补查分类历史 |

两路独立推送，首次启动跳过历史记录。Did 优先使用自带译文，缺少译文时和 X 一样调用 DeepSeek。翻译失败保留原文。SQLite 保存进度，各群独立重试。

X 配图和视频、GIF 封面按原顺序显示在正文下方。在 `.env` 填写 `FEISHU_APP_ID_A` 和 `FEISHU_APP_SECRET_A`，应用需有图片上传权限。每条推文的图片由应用 A 上传一次，各群共用。失败时保留正文和成功上传的图片。

## 配置

- [config.toml 模板](config.example.toml) 包含账号、轮询周期、翻译模型及飞书群列表。
- [.env 模板](.env.example) 包含 X 和 DeepSeek 密钥、默认飞书关键词。两个本地配置文件均含敏感信息，请勿提交。

在 `[feishu]` 下每行填写一个 Webhook。可给一个群设置 `x_alerts = true`，单独指定群关键词用 `keyword`。

```toml
robots = [
    { webhook = "https://…", x_alerts = true },
    "https://…",
]
```

X 在一小时内连续获取失败 10 轮时发送红色告警，每个自然日最多一次，默认按北京时间计算。成功获取即清零，包括没有新推文的情况。

## 日志

`monitor.log_level` 默认为 `INFO`，记录启动、投递结果、异常恢复和每小时汇总。同一故障首次和每连续失败 10 轮记录一次详情，包括耗时、接口错误原因和可用的请求 ID。排查每轮请求、分页或重试时可设为 `DEBUG`。
