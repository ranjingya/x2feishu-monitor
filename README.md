# X2Feishu Monitor

服务独立监控 X 用户动态和 Did Codex Reset 公告，向飞书机器人列表分发中文与原文卡片。Python 3.13+，SQLite 持久化，无需开放入站端口。

## 通知

| 来源 | 周期 | 卡片 |
|---|---|---|
| X 用户时间线 | 60 秒 | 蓝色推文卡片，含原文链接 |
| Did 状态 | 90 秒 | 紫色预告、绿色完成，含详情链接；有推文时附原文按钮 |
| Did 分类历史 | 900 秒 | 分别核对预告和完成，补发状态快照间遗漏的事件 |

X 默认监控 Tibo，排除回复与纯转发。设置 `include_replies` 或 `include_retweets` 可调整范围。X 使用 `since_id` 分页读取，支持长推文和回复上下文。Did 每次查询 `/status`，定期分别读取 `/records?kind=reset_scheduled` 与 `/records?kind=reset_completed`，常规约 48 次请求/小时，分页会增加用量。收到 429 时遵守 Retry-After。两路进度独立，一条推文同时属于重置事件时会收到两类通知。

卡片先显示中文，再显示灰色原文。X 使用 DeepSeek 翻译，Did 优先使用接口简体中文译文，缺失时调用 DeepSeek。翻译失败时保留原文。长消息按字节预算分卡。时间使用配置的 UTC 偏移，默认 +08:00。重置时间与公告时间分别显示，人工确认记录可能仅有生效时间。

## 配置

首次部署时，复制 [config.example.toml](config.example.toml) 为 `config.toml`，复制 [.env.example](.env.example) 为 `.env`。两个本地文件都含敏感信息，Git 忽略这两个文件。Dockerfile 只复制构建依赖和包内 Python 源码，运行镜像只从构建阶段复制已安装的虚拟环境。使用受信任的本地构建器，配置文件在运行时加载。换机器部署时单独安全传输这两个文件。

`.env` 保存 X 和翻译服务的密钥，以及默认飞书安全关键词。含空格的值请加双引号。

```dotenv
X_BEARER_TOKEN=
TRANSLATION_API_KEY=
FEISHU_KEYWORD="X 更新"
```

在 `config.toml` 中设置监控周期、目标账号和翻译模型。在 `[feishu]` 的列表里粘贴真实 Webhook，至少启用一个机器人。

```toml
[feishu]
message_max_length = 19000
robots = [
    { webhook = "https://open.feishu.cn/open-apis/bot/v2/hook/机器人一", x_alerts = true },  # 群一
    "https://open.feishu.cn/open-apis/bot/v2/hook/机器人二",  # 群二
]
```

加群时直接追加一行地址。各群共用 `FEISHU_KEYWORD`，需要独立关键词时，该行可写成 `{ webhook = "https://…", keyword = "群关键词" },`。关键词用于通知标题，请与飞书安全设置保持一致。

队列按地址的摘要识别机器人，调整顺序或修改注释不影响进度。注释整行可暂停投递，恢复相同地址时继续发送待发消息。新地址只接收加入后采集的事件。更新后按下方命令重新创建容器。

## X 接口告警

在一个机器人的配置中设置 `x_alerts = true`，该群同时接收日常通知与红色故障卡片。普通 URL 只接收日常通知。未设置告警目标时关闭告警。

首次建基线及日常轮询均按一次完整采集计数。最近滚动一小时内连续失败 10 次触发告警。单轮分页和内部重试只计一次，成功读取（含零条推文）即清零。翻译、飞书和 Did 异常分别处理。

按 `display_utc_offset` 对应的自然日每天最多生成一条告警，默认北京时间。连续故障跨日时，次日仍满足条件的首轮失败会触发当天告警。SQLite 保存失败时间和通知进度。飞书发送失败时当天继续重试，过期消息自动跳过。

## Docker Compose 部署

在项目根目录执行。容器通过只读挂载加载配置，SQLite 数据存放在命名卷 `monitor-data`。首次部署和更新代码时使用以下命令。

```bash
docker compose up -d --build
docker compose logs -f --tail=100 monitor
```

修改配置或密钥后执行 `docker compose up -d --force-recreate`。停止使用 `docker compose down`，保留数据卷。每个数据库只运行一个服务实例。

- `docker compose run --rm monitor --test-feishu` 向所有启用的群发送测试卡片。
- `docker compose run --rm monitor --once` 执行各来源一轮，可能发送新消息，请先停止常驻服务。
- `docker compose ps` 查看服务状态。健康检查按来源核对心跳。

首次启动各自建立基线，跳过历史内容。已有 SQLite 的 X 进度会继续使用。消息与采集进度在同一事务中保存，机器人并行投递，每张成功后独立确认。失败队列在下个周期重试，已确认的群无需重发。飞书已接收但响应丢失时，重试可能导致重复通知。

## 本地验证

```bash
uv sync --locked
uv run python -m unittest discover -s tests -v
uv run --env-file .env x2feishu-monitor --help
```

本地常驻运行时将 `monitor.state_db_path` 设为可写路径（如 `data/state.db`），执行 `uv run --env-file .env x2feishu-monitor`。容器部署使用 `/data/state.db`。
