# agymr

`agymr` 是一个无需额外 Python 依赖的 pip 包，用于将本机已安装的 Google Antigravity CLI（`agy`）连接到 ModelRouter。默认使用原生 Vertex 协议，也可切换到 OpenAI 兼容协议。

## 特性

- **与 `agy` 版本完全解耦**：不打包、不写死 `agy` 版本号；每次运行动态定位本机 `agy` 原生二进制（自动跳过 `launch-agy` 等包装脚本、跟随 `current` 软链）。无论通过 `agy update` 还是 `agymr update` 升级本机 `agy`，`agymr` 会自动使用升级后的新版本。
- **与原生 `agy` 行为等价**：严格对齐 `agy` 的命令行选项与子命令语法，本地帮助、版本查询和会话/插件/MCP 管理命令无需提前配置 API Key，直接透传给原生 `agy`。
- 没有已保存的模型选择时，默认使用 **Gemini 4 Carbon (High)**。原生 `agy` 负责显示 `/model`、处理按键和保存选择。两种 Carbon 使用独立路由。
- 代理会**按模型选择 API Key**，Carbon 优先读取 `MODELROUTER_API_KEY_OMNI`，Neon 优先读取 `MODELROUTER_API_KEY_CUA`。在 TUI 中切换模型时，代理自动切换对应的 Key。传入 `--key` 可为本次运行的所有模型指定同一个 Key。
- **本地滤网默认开启**。Linux x86-64 版使用内置的 Magpie 脱敏引擎，发给模型前用占位符替换命中的文本，回复和工具参数交给 `agy` 前在本地还原。
- **无限重试、单次限时**。上游超时、断连、HTTP 408、429、500、502、503、504、账号或配额问题、`failover: non_2xx_status` 和指定的模型末轮错误会自动重试。代理在同一条客户端 SSE 流上保持心跳，只交付成功尝试的输出。每次尝试的阶段、耗时和重试原因可在本地查看。

## 安装

```bash
# 本地开发/可编辑安装
python3 -m pip install --no-build-isolation -e /root/agymr

# 从 dist 目录选择最新的兼容 wheel 覆盖安装
python3 -m pip install --force-reinstall --no-deps --no-index --find-links=./dist --only-binary=:all: agymr
```

## 使用

### 启动与调用

如果当前环境中缺少模型专用的 Key，启动时会尝试从 Bash 或 Zsh 的启动配置中读取。

```bash
# 默认按模型分流环境变量配置
export MODELROUTER_API_KEY_OMNI="sk-..."   # 两种 Carbon 路由默认读取
export MODELROUTER_API_KEY_CUA="sk-..."    # Neon (gemini-4-neon) 默认读取

# 直接启动交互式 TUI（默认 Carbon High 使用 OMNI，TUI 内 /model 切到 Neon 自动改用 CUA）
agymr

# 单次非交互调用
agymr -p "Reply with just OK."
agymr --model gemini-4-carbon -p "Reply with just OK."
agymr --model vertex_ai.gemini-4-carbon --effort high -p "Reply with just OK."
# 交互模式中用 /model 选中 Vertex AI Gemini 4 Carbon，按 ← / → 调节档位，再按 Enter 确认
agymr --model vertex_ai.gemini-4-carbon
agymr --model gemini-4-neon-xhigh -p "你好"

# 传入 --key 时，覆盖本次运行的默认环境变量
agymr --key "sk-..."
agymr --key="sk-..." --model gemini-4-neon -p "Reply with just OK."
```

### 模型选择

在 `/model` 中输入名称搜索，用 **↑ / ↓** 选择模型，**← / →** 切换档位，**Enter** 确认，**Esc** 取消。三款模型各占一行，`agy` 自带的 Orchestrator 仍由原生菜单管理。

| 面板名称 | 命令行模型 ID | 推理档位 |
| --- | --- | --- |
| Gemini 4 Carbon | `gemini-4-carbon` | Low、Medium、High |
| Vertex AI Gemini 4 Carbon | `vertex_ai.gemini-4-carbon` | Low、Medium、High |
| Gemini 4 Neon | `gemini-4-neon` | Low、Medium、High、XHigh |

用 `--model` 或 `--effort` 指定的选择只影响本次启动。直接指定 `--model vertex_ai.gemini-4-carbon` 时默认 Medium。也可以用完整 ID，例如 `vertex_ai.gemini-4-carbon-low`。自定义 `AGYMR_MODELS` 时，上表中的基础 ID 会展开为各自的档位并去重。

本地代理通过模型列表接口提供 Vertex AI 的显示名，保留请求中的 `vertex_ai.` 前缀。旧版保存的 Vertex AI 档位 ID 仍可用。代理将所选档位传给 Vertex 的 `thinkingLevel` 或 OpenAI 的 `reasoning_effort`。在 `agy` 1.6.4 中，Neon 仅在 XHigh 档省略 OpenAI 流式请求的档位字段，代理会在启用该档位时补上 `xhigh`。

本机装有 `agy` 和 `tmux` 时，可运行 `AGYMR_TEST_TUI=1 PYTHONPATH=src python3 -m unittest discover -s tests`。面板测试使用临时主目录和本地回环地址，覆盖搜索、切档、取消、确认及重启恢复。

### 本地滤网

Linux x86-64 安装包内的 `filter-linux-amd64` 直接调用 [Magpie v0.1.6009](https://github.com/yetone/magpie/tree/v0.1.6009) 的 `masking.Masker` 和 `redact.Writer`。它通过私有管道与本机代理通信，支持 Vertex 和 OpenAI Chat Completions，无需另装 Codex、codexmr、Go 或启动 Magpie 网关。其他平台使用 Python 规则，缺少 Magpie 的内置识别器和本地模型。

本地规则按 12 月 28 日的 A814401 词包更新。云服务端点、业务域名、包名前缀、模型描述、服务名和路径片段均按子串匹配，英文字母忽略大小写。同一起点优先选取较长词条。词表共 4,085 条入库记录，按大小写合并去重后为 4,079 项。`qoder` 移除后已重新入库，其余 29 项单独出现时保留，例如 `Qwen`、`阿里云` 和 `u.aliyuncs.com`。凭证由独立规则检查。

本地版本随安装包更新。平台端的内容检查始终独立生效，可能先于本地规则更新。收到 `MTEE_CONTENT_BLOCKED` 或“内容安全检测不通过”时，代理会直接返回错误，不自动重试。请检查并调整请求内容后再提交。

- 如果工具日志把上述域名的后缀截成 `.c`、`.co`、`.ne` 等片段，滤网会在行尾、文本末尾、引号或省略号等边界替换它们。还原时保留截断处的原文和换行。域名主体也被截断时仍可能漏检。更新滤网后，请重新启动 `agymr`，已有会话可以用 `--conversation` 恢复。
- 代理检查系统指令、对话、工具描述、工具参数和返回结果。OpenAI 工具参数中的嵌套 JSON 会先解码，工具名和调用 ID 保持不变。命中后，代理提示模型在回复和工具调用里原样使用占位符。Vertex 协议下，这段说明只写入系统指令，避免在工具结果所在的轮次中额外插入文本。Magpie 负责还原普通回复和跨流式事件的占位符。重试会复用已经过滤的请求。
- 如果工具日志或历史消息引用了 ModelRouter 内容安全报错，代理会在调用脱敏引擎前把报错中“命中内容”后的原文替换为 `[REDACTED]`，保留错误码和追踪 ID。这部分原文不会还原到回复和工具参数中。处理只影响发出的请求，恢复旧会话时也生效，本地会话记录保持不变。
- 同一次启动中，Magpie 会记住已经识别的值，后续消息中单独出现的凭证也能命中。原文与占位符的映射只在进程内存中保存。代理限制每条回复只能还原对应请求命中的值。
- 默认使用 `~/.cache/agymr/magpie`（遵循 `XDG_CACHE_HOME`）保存占位符密钥、模型、文本摘要和识别位置。首次使用时会校验并复制本机 codexmr 已缓存的三个 AstrLink Guard 模型文件。没有缓存时，Magpie 在实际请求时尝试从 Hugging Face 下载约 39 MB 的模型并校验。下载完成前仅使用规则。
- 与 Magpie 默认设置一致，每个请求等待模型最多约两秒。代理优先识别 `agy` 包装的当前用户输入，其余未及时读完的文本仍由规则检查。滤网无法保证识别所有敏感信息。请求头、模型 ID、图片、音频及签名本身不参与脱敏。为保留签名有效性，Magpie 对已签名的模型回复只重新替换已知值，无法保证其中首次出现的词条被遮盖。启用时，遇到无效 JSON、不支持的请求压缩或滤网进程故障，代理会在本地阻止该请求。

恢复会话时，`agy` 可能再次发送之前读过的图片。若某张图片不应发送，可用 `AGYMR_OMIT_IMAGE_SHA256` 指定原始文件的完整 SHA-256。代理只在出站请求中移除字节完全匹配的内嵌图片，并标明图片不可用。工具文本、其他图片和本地会话记录保留。这个选项独立于文本脱敏开关，适用于 Vertex 的内嵌图片（包括工具返回的图片）和 OpenAI 的 base64 图片数据 URL，不会下载外部链接或检查普通文本中的编码数据。默认不排除任何图片。

```bash
# 检查当前引擎和模型缓存状态
agymr --agymr-info

# 离线验证脱敏与还原，包含截断域名和安全报错回显。有缓存时额外检查模型识别，无需 agy 或 API Key
agymr --agymr-check-filter

# 直接用 A814401 原始登记表校验两套规则、例外和域名截断样例
agymr --agymr-check-filter --all-words /path/to/A814401.xlsx

# 兼容旧用法，使用本机 codexmr 自带的词表和本版新增词条
# 覆盖范围取决于本机的 codexmr 版本
agymr --agymr-check-filter --all-words

# 仅用规则，不下载或加载模型
AGYMR_GUARD=0 agymr

# 仅为本次启动关闭滤网
AGYMR_REDACT=0 agymr

# 仅在这次启动中排除指定图片。先确认 sha256sum 输出的文件和摘要
sha256sum /path/to/image.png
AGYMR_OMIT_IMAGE_SHA256='<完整的 64 位十六进制摘要>' agymr --conversation='<会话ID>'
```

Excel 校验只在本地读取第一张工作表的 C 列（词包入库数据）和 D 列（是否入库）。自检只报告统计结果，原始工作簿不会上传或写入安装包。校验不修改运行时规则。Linux x86-64 会分别检查 Python 和 Magpie，其他平台只检查 Python。

维护者在 `src/agymr/rules.py` 统一维护两套引擎的词条和模式。修改后可用 Go 1.26.8 和 `python3 native/build.py` 从固定版本的 Magpie 源码重建内置程序和第三方许可清单。脚本先校验源码包的 SHA-256，再按上游 `go.sum` 构建。若已有该版本的 GitHub 源码 ZIP，可作为第一个参数传入。运行 `PYTHONPATH=src python3 -m unittest discover -s tests` 验证。

### 重试与诊断

启用自动重试时，**每次上游尝试默认最多 900 秒（15 分钟），整轮没有时间上限或次数上限**。计时从发起上游请求到读完这次回复，包括连接、等响应头和读 SSE 的时间。持续收到注释或零星字节也不会重置计时。正常生成也受单次时限约束，长推理可调大 `AGYMR_ATTEMPT_TIMEOUT`。

代理在等待上游和退避期间每 5 秒向 `agy` 发送一条 SSE 注释。单次超时后，代理中止该次读取，丢弃暂存的文本和工具调用，复用已脱敏的请求重试。旧尝试迟到的结果无法写入客户端。每次失败后默认固定等待 **1 秒**，连续失败也保持这个间隔。可用 `AGYMR_RETRY_INTERVAL` 设置小数秒。若上游发来更长的 `Retry-After`，仅本次等待按该值执行，下一次失败重新使用配置的间隔。缩短间隔会提高持续故障时的请求频率。退避不计入下一次尝试的时限，此时查看套接字可能只有本地连接。

代理在提交流式回复前检查 SSE 数据。只有心跳、推理、角色信息或单独的 `[DONE]` 会触发 `empty_stream`。损坏的 JSON 触发 `malformed_stream`，流中断且缺少结束信号时触发 `incomplete_stream`。这些情况沿用原请求无限重试，丢弃失败尝试的输出。兼容部分省略 `finishReason` 的 Vertex 文本回复时，代理要求 HTTP 消息有完整的长度或分块边界。工具调用必须有结束信号。上游明确返回的内容拦截等终止错误仍会传给客户端。

HTTP 400 提示 `Requests ending with a model turn are not supported.` 时也会一直重试。若上游持续拒绝同一请求，后续排队消息仍会等待。取消请求、退出客户端或收到不可重试错误（如内容拦截、未匹配的参数错误）会结束本次处理。已经开始交付实际输出后，代理不会重放该请求。

```bash
# 在另一终端查看进展，可用 agymr --agymr-info 确认日志位置
tail -F "${XDG_STATE_HOME:-$HOME/.local/state}/agymr/retry.jsonl"

# 本次启动中，每次失败后等 0.5 秒再重试
AGYMR_RETRY_INTERVAL=0.5 agymr

# 为长推理将本次启动的单次时限放宽至 20 分钟，并指定日志路径
AGYMR_ATTEMPT_TIMEOUT=1200 AGYMR_RETRY_LOG="$HOME/agymr-retry.jsonl" agymr
```

日志使用 UTC 时间。用 `port`、`pid` 定位代理，用 `request` 关联同一请求的各次尝试。`elapsed_s` 表示整轮总耗时，`backoff_s` 表示其中实际花在退避上的秒数。日志不写入请求路径、密钥、对话、工具参数或上游错误原文。

| 事件 | 含义 |
| --- | --- |
| `attempt` | 新尝试开始，`attempt` 从 1 递增，`timeout_s` 是单次时限 |
| `waiting` | 每 30 秒记录当前阶段 `headers`（连接或等响应头）、`body` 或 `sse`、本次耗时 `duration_s`、已解析的生成事件数 `sse_events` 和距上次事件的秒数 `idle_s`。尚未收到事件时 `idle_s` 为空 |
| `retry` | 失败原因 `reason`、HTTP 状态 `status`、同一原因的连续失败次数 `consecutive` 和计划等待秒数 `wait_s`。`model_turn` 还记录可识别的末尾角色、最近一轮工具调用数和结果数。计数无法证明 ID 配对正确。末条消息有 `parts` 时，`mixed_tool_text` 标记其中是否同时含有工具结果和文本，只记录布尔值 |
| `backoff` | 长时间退避时每 30 秒记录剩余等待秒数 `remaining_s` |
| `complete`、`cancelled`、`terminal_error`、`transport_error` | 已转发回复、取消、不可重试的 HTTP 或 SSE 错误、传输失败 |

`retry` 事件的 `wait_source` 标明等待时长的来源。使用本地固定间隔时为 `interval`，因上游要求而延长时为 `retry_after`。

### 独立运行本地后台任务

在 POSIX 系统上，可显式用 `agymr --agymr-detach 日志文件 -- 命令 参数...` 启动需要跨会话运行的前台程序。命令直接执行，保留工作目录，去掉会话专属的 `AGY_LLM_GATEWAY_*` 变量。它使用独立会话和进程组，关闭交互输入，把标准输出和错误追加到指定日志。启动器输出 PID 后退出。

```bash
# 在项目目录执行，将 worker.py 换成自己的前台程序
agymr --agymr-detach ./worker.log -- python3 -u worker.py
tail -F ./worker.log
```

每个任务使用独立的本地日志文件。只要任务仍持有日志描述符，同一文件锁会阻止重复启动。请用日志和 PID 检查实际运行状态。此命令不接管已有进程，不会在程序崩溃或宿主机重启后自动拉起任务。普通 `agy` 后台命令仍由原生会话管理。

### 常用命令

```bash
# 查看可用模型 / 会话 / 版本 / 升级本机 agy
agymr models
agymr conversations list
agymr --version
agymr update

# agymr 自身诊断命令（不与 agy 参数冲突）
agymr --agymr-info
agymr --agymr-check
AGYMR_CHECK_MODEL=gemini-4-carbon agymr --agymr-check
AGYMR_CHECK_MODEL=vertex_ai.gemini-4-carbon agymr --agymr-check
AGYMR_CHECK_MODEL=gemini-4-neon agymr --agymr-check
AGYMR_CHECK_MODEL=gemini-4-neon-xhigh AGYMR_WIRE_PROTOCOL=openai agymr --agymr-check
agymr --agymr-help
```

## 可选环境变量

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `MODELROUTER_API_KEY_OMNI` | （自动查找） | 两种 Carbon 路由默认读取的 API Key；可用 `--key` 单次覆盖 |
| `MODELROUTER_API_KEY_CUA` | （自动查找） | ModelRouter 下 `gemini-4-neon`（Neon）默认读取的 API Key |
| `MODELROUTER_API_KEY` | （自动查找） | ModelRouter 通用回退 API Key（当专属变量未设置时回退读取，兼容其他 `MODELROUTER_API_KEY*`） |
| `AGYMR_API_KEY_ENV` | （未设置） | 未传 `--key` 时，指定统一只读取该环境变量名 |
| `AGYMR_BASE_URL` | `https://mr-gateway-pub.alibaba-inc.com/protocol/vertex` | ModelRouter 网关地址（OpenAI 模式下默认为 `/protocol/openai`） |
| `AGYMR_MODELS` | Carbon 三档 + Vertex AI Carbon 三档 + Neon 四档 | 逗号分隔的 `agy` 模型 ID；完整保留模型名前缀 |
| `AGYMR_CHECK_MODEL` | `vertex_ai.gemini-4-carbon` | `--agymr-check` 检查的模型 ID |
| `AGYMR_WIRE_PROTOCOL` | `vertex` | ModelRouter 网关协议，可设为 `openai` |
| `AGYMR_REDACT` | `1` | 设为 `0` 关闭本地滤网，查看当前状态用 `agymr --agymr-info` |
| `AGYMR_OMIT_IMAGE_SHA256` | （未设置） | 本次启动排除的内嵌图片 SHA-256，多个摘要用逗号分隔。摘要格式错误时拒绝启动代理 |
| `AGYMR_GUARD` | `1` | 设为 `0` 仅使用脱敏规则，关闭 AstrLink Guard |
| `AGYMR_ACCOUNT_RETRY` | `1` | 设为 `0` 关闭自动重试并逐事件转发流式回复，滤网仍按独立开关生效 |
| `AGYMR_ATTEMPT_TIMEOUT` | `900` | 自动重试模式下单次上游尝试的总时限，单位为秒，必须为正数 |
| `AGYMR_RETRY_INTERVAL` | `1` | 每次失败后等待的秒数，支持正小数。仅在自动重试开启时生效 |
| `AGYMR_RETRY_LOG` | `~/.local/state/agymr/retry.jsonl` | 自动重试日志的路径，遵循 `XDG_STATE_HOME`，设为 `0` 关闭日志 |
| `AGYMR_AGY_BIN` | （自动发现） | 手动指定本机 `agy` 二进制路径 |
