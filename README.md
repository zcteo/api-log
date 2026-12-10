# api-log

透明代理式的 LLM API 请求采集与会话查看服务。

`api-log` 是一个**完全独立**的项目：可以单独部署成客户端与上游之间的
透明代理，也可以作为 Python 包被其他服务在进程内集成。

```
客户端 ──> api-log ──> 上游（vLLM / NewAPI / 任意 OpenAI 兼容服务）
              └──────> /api-log  会话记录页面与接口
```

## 特性

- **透明转发**：方法、路径、查询串、请求体、鉴权头和流式响应原样透传，
  不解压、不聚合，不影响 SSE。
- **按路径采集**：默认采集 `/v1/chat/completions`、`/v1/completions`、
  `/v1/messages`、`/v1/responses`；`/v1/models` 等只转发不记录。
- **用户名查询**：内置 NewAPI 只读查询，支持 SQLite / PostgreSQL；
  查库失败不影响转发。
- **独立标题生成**：默认 `auto` 模式，使用当前会话最近一次请求的模型、
  路径和 API key 调用**同协议**的上游接口；也可以配置 `fixed` 模式，
  统一指定模型、端点和 key。不需要额外配置标题模型时保持默认即可。
  API key 只保存在内存，不落库。
- **可配置路由前缀**：页面、API 与静态资源统一挂在 `route_prefix` 下，
  默认 `/api-log`。
- **可进程内集成**：构造 `SessionConfig` 后交给 `ApiLog` 即可嵌入任意
  FastAPI 应用。
- **独立部署可重启**：页面提供“重启服务”按钮，优雅退出后原样重新执行
  当前命令行；集成部署自动禁用该功能，避免误重启宿主进程。

## 安装

运行需要 Python 3.8 及以上版本。

从 PyPI 安装（推荐）：

```bash
python3 -m pip install api-log
```

Python 3.8 仅支持安装预构建的 wheel，**不支持从源码构建**（构建后端
`setuptools>=77` 需要 Python 3.9+）。3.8 上建议显式限定为 wheel，
避免 pip 回退去构建 sdist：

```bash
python3 -m pip install --only-binary=:all: api-log
```

从源码或可编辑安装需要 Python 3.9 及以上：

```bash
cd /path/to/api-log
pip install -e . --break-system-packages
```

使用 NewAPI PostgreSQL 时额外安装：

```bash
pip install "psycopg[binary]" --break-system-packages
```

## 独立运行

所有配置都有包内默认值，可以直接启动：

```bash
python3 -m api_log
# 或
api-log
```

需要修改默认值时，从包内示例生成配置：

```bash
python3 -m api_log --print-example-config > config.json
python3 -m api_log --config config.json
```

查看版本号：

```bash
api-log --version
# 或
python3 -m api_log --version
```

默认监听 `0.0.0.0:8001`，把客户端原本指向上游的地址改到本服务即可。
如果希望客户端零改动，可以交换端口：api-log 监听原上游端口，
上游改到另一个端口。

作为 pip 包安装后，默认数据目录跟随操作系统，与当前工作目录和包的
安装位置无关，不会写进 `site-packages`，也不会因为从 `/` 启动而落到
根目录：

- Linux：`$XDG_DATA_HOME/api-log/sessions`，未设置时为
  `~/.local/share/api-log/sessions`；
- macOS：`~/Library/Application Support/api-log/sessions`；
- Windows：`%LOCALAPPDATA%\api-log\sessions`；
- 容器等场景：设置环境变量 `API_LOG_DATA_DIR` 可替换数据根目录，
  会话库仍位于其下的 `sessions/`。

需要放到别处时，在配置里把 `dir` 改成绝对路径即可。

打开 `http://<host>:<port>/api-log` 查看会话记录。`access_key` 为空时
允许匿名访问；非空时页面会要求输入密钥。

独立运行时，如果配置了非空 `access_key`，页面右上角会显示“重启服务”
按钮。确认后会等待进行中的请求最多 30 秒，然后由命令行入口原样重新
执行当前进程（保留解释器参数、脚本参数、环境变量和工作目录），
不会重启上游服务。
`access_key` 为空时不提供重启入口，避免匿名用户重启服务。

健康检查在 `<route_prefix>/healthz`，默认 `GET /api-log/healthz`；
根路径 `/healthz` 会和其他普通路径一样转发给上游。

## 配置

所有字段都有包内默认值，配置文件是可选的。包内自带
`config.example.json`，列出了主要字段和默认值，可以用
`--print-example-config` 输出后修改。

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `listen_host` | `0.0.0.0` | 监听地址 |
| `listen_port` | `8001` | 监听端口 |
| `upstream` | `http://127.0.0.1:8002` | 上游基础地址 |
| `route_prefix` | `/api-log` | 页面与接口前缀，静态资源在 `<prefix>/assets` |
| `home_url` | `/` | 页面“返回首页”按钮的地址；空字符串表示不显示该按钮 |
| `access_key` | `""` | 会话页鉴权密钥；空表示匿名 |
| `capture_paths` | 四类对话接口 | 需要采集的完整接口路径，见下方说明 |
| `backend_name` | `upstream` | 写入会话记录的来源名称 |
| `forward_client_ip` | `true` | 是否补写 `X-Forwarded-For` / `X-Real-IP` |
| `request_timeout_seconds` | `600` | 上游请求超时 |
| `connect_timeout_seconds` | `10` | 上游连接超时 |
| `newapi.dsn` | `""` | NewAPI 数据库 DSN；空表示不查用户名 |
| `newapi.miss_ttl_seconds` | `60` | 未命中负缓存时长 |
| `newapi.connect_timeout_seconds` | `3` | 查库连接超时 |
| `dir` | 平台数据目录 | 持久化目录；留空使用平台默认，支持 `~` 和环境变量，相对路径基于配置文件所在目录 |
| `runtime_dir` | `""` | 运行时 SQLite 与临时文件目录；为空时直接写 `dir`，不做定时备份 |
| `backup_interval_seconds` | `300` | 配置 `runtime_dir` 时的备份间隔 |
| `max_request_bytes` / `max_response_bytes` | `64 MiB` | 单轮内容保存阈值 |
| `max_capture_bytes` | `256 MiB` | 响应采集硬上限 |
| `queue_max_bytes` | `256 MiB` | 后台写盘队列上限 |
| `session_window_seconds` | `21600` | 会话聚合时间窗 |
| `retention_days` / `max_total_bytes` | `14` / `100 GiB` | 清理策略，`0` 表示不限制 |
| `auth_ttl_seconds` | `43200` | 页面 Cookie 有效期 |
| `open_files` | `64` | 同时保持的采集临时文件句柄上限 |
| `trust_proxy_headers` | `false` | 是否信任入站 `X-Real-IP` / `X-Forwarded-For` |
| `title.enabled` | `true` | 是否自动生成标题 |
| `title.mode` | `auto` | `auto`：沿用当前会话的模型/路径/key；`fixed`：使用下面三项 |
| `title.model` | `""` | `fixed` 模式必填，标题模型 |
| `title.endpoint` | `""` | `fixed` 模式必填，完整标题接口 URL |
| `title.key` | `""` | `fixed` 模式的 API key；可留空表示无鉴权 |
| `title.timeout_seconds` | `30` | 标题生成超时 |

`runtime_dir` 默认关闭（直接写 `dir`）。Linux 上想用内存盘降低磁盘 IO 时，
可以设为 `/dev/shm/api-log-sessions`；其他平台请换成对应的临时目录。
路径同样支持 `~` 和环境变量，相对路径基于配置文件所在目录解析。
Windows 上可以写 `C:/api-log/sessions` 或 `%LOCALAPPDATA%/api-log/sessions`。

采集参数全部在配置文件顶层；独立运行就是“必须记录”，因此没有
`enabled` 开关，存储始终启用。

`capture_paths` 默认只包含支持的对话接口：

```json
[
  "/v1/chat/completions",
  "/v1/completions",
  "/v1/messages",
  "/v1/responses"
]
```

- 不带结尾 `/` 的条目按**精确路径**匹配；
- 以 `/` 结尾的条目按前缀匹配（例如配置 `/v1/` 会采集全部 `/v1/*`）；
- `/v1/models`、`/v1/embeddings` 等未列出的接口只转发、不采集。

### 标题生成

默认 `auto` 模式沿用客户端最近一次请求的模型、路径和 API key，调用
同协议的接口：

```json
"title": { "enabled": true, "mode": "auto" }
```

如果希望统一用另一个模型/上游服务生成标题，使用 `fixed` 模式：

```json
"title": {
  "enabled": true,
  "mode": "fixed",
  "model": "glm-5.2",
  "endpoint": "https://api.example.com/v1/chat/completions",
  "key": "sk-xxx",
  "timeout_seconds": 30
}
```

`fixed` 模式会按 `endpoint` 的路径推断协议（`/v1/chat/completions`、
`/v1/messages`、`/v1/responses`、`/v1/completions`），无法识别时按
chat 处理。`key` 默认作为 `Authorization: Bearer <key>` 发送；Anthropic
端点则放进 `x-api-key`。模型和端点都是必填项。

`newapi.dsn` 支持：

```text
sqlite:///data/new-api/one-api.db
postgresql://user:password@127.0.0.1:5432/new-api
```

相对 SQLite 路径基于配置文件所在目录解析。

### 会话存储

- 运行库默认直接写在 `dir`；配置了 `runtime_dir` 时才写到运行时目录
  （通常是内存盘），并按 `backup_interval_seconds` 定期备份到 `dir`。
  `runtime_dir` 为空时不会启动备份定时器。
- 消息按内容哈希去重，请求只保存相对上一条请求的增量，重建时沿
  `base_request` 链拼接。
- `title.enabled` 控制是否用会话模型自动生成标题。
- 磁盘上的消息仍是明文（gzip 压缩），请按合规要求配置保留期和目录权限。

## 作为包集成

宿主只需要构造一个 `SessionConfig`，其余对象都由 `ApiLog` 创建：

```python
from api_log import ApiLog, SessionConfig

cfg = SessionConfig.from_mapping(
    {"enabled": True},            # 只解析这个字典，其余字段用默认值
)
cfg.access_key = "secret"         # 宿主字段：页面鉴权，解析后赋值
cfg.base_dir = "/srv/myapp"       # 宿主字段：相对路径基准，解析后赋值
session_log = ApiLog(cfg, log=print)
await session_log.start()
session_log.install(app)          # 页面、API、静态资源一起安装

# 每次转发请求：
rec = await session_log.begin(
    request,
    body,
    model,
    backend_name,
    upstream_url=backend_base_url,               # 标题生成使用
    auth_headers={"Authorization": "Bearer upstream-key"},
)
rec.feed(chunk)
rec.finish(status, content_type, content_encoding)
```

`ApiLog` 内部会创建：

- `SessionRecorder` 和 SQLite 存储；
- NewAPI 用户名查询（使用 `SessionConfig` 里的 `newapi_*` 字段）；
- 标题生成客户端与自动/固定模式逻辑；
- 会话页、API、静态资源和 gzip 中间件。

`SessionConfig.from_mapping` 只接受一个配置字典，不做额外的关键字
覆盖；`access_key`、`base_dir` 这类宿主上下文在解析完成后直接给
返回对象赋值即可（必须在 `ApiLog(...)` 之前完成）。

集成部署不会绑定 Uvicorn Server，页面不会显示“重启服务”，
`<route_prefix>/restart` 在未绑定 Server 时返回 503；宿主进程的生命
周期仍由宿主自行管理。

`begin()` 会自动：

- 判断 `capture_paths`，不需要采集的路径直接返回零开销占位对象；
- 未传 `username` 时用请求头查 NewAPI；
- 复用请求路径、查询串和协议头；
- 未传 `auth_headers` 时沿用客户端原始鉴权头；宿主替换上游凭据
  （例如宿主使用上游 `api_key`）时传入 `auth_headers`。

如果宿主已经自行解析用户名，把结果作为 `username=` 传入即可，避免重复查询。

`SessionCapture` / `install_session_api` 仍然保留，供需要更细粒度控制的
宿主直接使用。
如果宿主已经自行生成标题，也可以继续通过
`capture.set_title_generator(callback)` 注入回调。

## 测试

```bash
python3 -m pytest -q
```

### Ubuntu 20.04 容器兼容测试

```bash
docker build -f Dockerfile.ubuntu2004 -t api-log-ubuntu2004-test .
docker run --rm api-log-ubuntu2004-test
```

容器镜像基于 `ubuntu:20.04`（系统 Python 3.8.10），apt 与 pip 都使用
华为云镜像。宿主机测试仍使用当前 Python 版本。
