# codexmr

`codexmr` 让全局 Codex 通过本地滤网连接 ModelRouter。它沿用 `agymr` 的方式，仅打包 Magpie 的脱敏和还原组件。每个会话使用独立的本机回环端口和通过标准输入输出通信的滤网进程，退出时一并关闭。无需安装 `agymr` 或启动完整的 Magpie 网关。

## 安装与升级

支持 Linux x86-64 和 Python 3.11 及以上版本。先运行 `codex --version` 确认全局 Codex 可用。若 `dist/` 下只有一个 codexmr wheel，可用以下命令覆盖安装。若有多个，请指定要安装的 wheel 文件。

```sh
python3 -m pip install --force-reinstall ./dist/codexmr-*.whl
python3 -m pip show codexmr
codexmr --codexmr-check-filter
```

升级后重新启动 `codexmr` 即可。已有会话可用 `codexmr resume` 恢复。旧网关的文件与运行中的进程会保留，新会话不会启动或连接它。新版已将仓库地址清理和内容安全日志处理移到本地代理，不再加载旧网关的 JavaScript 插件。

## 使用

```sh
codexmr
codexmr --key "$MR_KEY" exec "解释这个项目"
codexmr --key="$MR_KEY" resume
codexmr --help
```

- 默认沿用已保存的密钥。首次初始化时读取 `MODELROUTER_API_KEY`，或在交互终端提示输入并保存为默认密钥。
- `--key` 仅覆盖本次会话的上游密钥，可并发使用不同的账号，也可在首次使用时直接传入。示例中的 `MR_KEY` 是预先设置的 shell 变量。命令行明文可能保留在历史记录里，变量展开后的值也可能出现在进程列表中。
- 每次启动从 `PATH` 查找全局 Codex，并从其内置模型目录同步模型与推理档位。输入 `/model` 可切换。上游能否使用所选模型取决于账号权限。其他参数、子命令和交互快捷键沿用 Codex，`--` 后的参数原样传递。
- 默认数据目录为 `~/.local/share/codexmr`，遵循 `XDG_DATA_HOME`，也可通过 `CODEXMR_PREFIX` 指定。保留原有 `config/magpie/providers.json`、`config/magpie/settings.json` 和 Codex 配置中的 `magpie_mr` 标识。代理用本地令牌与 Codex 通信，在向上游发送请求时填入 ModelRouter 密钥。

## 滤网

默认在发出 Responses 普通请求和上下文压缩请求前处理文本。登记词按不区分大小写的子串匹配，识别已知域名、指定短语和密钥标识。日志把域名后缀截成 `.c`、`.co`、`.ne` 等片段时，仅在文本末尾、换行、引号或省略号等边界匹配。回复和工具参数交给 Codex 前，按请求还原占位符。

历史消息与工具日志里若出现内容安全报错，代理将“命中内容”后的原文替换为 `[REDACTED]`，保留错误码与追踪 ID。移除的原文不会还原。代理不改写本地会话记录。

- 旧默认规则在内存中更新，自定义规则、例外、动作和脱敏开关继续生效。已有设置 `"redact": false` 会关闭文本滤网。仓库的远程地址仍会从 Codex 的回合元数据中移除。
- 默认启用可选的 AstrLink Guard。优先使用数据目录下 `cache/magpie` 的已校验模型，无缓存时首次请求可触发模型下载。每个请求的模型识别预算约两秒，规则对完整文本继续生效。运行 `CODEXMR_GUARD=0 codexmr` 可仅用规则并关闭模型下载。
- 域名主体被截断时可能漏检。请求头、模型 ID、图片、音频和签名等字段不在文本规则的覆盖范围内。滤网无法保证检出所有敏感信息。请求解码或本地滤网失败时，代理会在本地拒绝请求。
- 离线自检使用内置规则，不读取上游密钥，也不调用 Codex 或下载模型。可传入 A814401 格式的登记表，C 列是词条，D 列是入库状态。

```sh
codexmr --codexmr-check-filter
codexmr --codexmr-check-filter /path/to/A814401.xlsx
```

## 重试与取消

普通生成、上下文压缩和输入计数请求每次尝试最多等待 **900 秒**，从请求上游开始计时，覆盖连接、等待响应头和读取完整响应。建连仍有 30 秒的独立限制。持续收到 SSE 片段不会重置总时限。超时后代理关闭本次上游请求，丢弃尚未交付的内容，复用同一份脱敏请求重试。

超时、断流、缺失结束事件、HTTP 408、429、500、502、503、504、`credit_balance_exhausted` 和已识别的临时服务错误均可无限重试。默认间隔为 1 秒，上游指定更长的 `Retry-After` 时按其要求等待。普通参数错误、鉴权失败和内容安全拦截会返回客户端。脱敏提示作为独立的 `developer` 消息放在受影响的回合前，保留工具调用和结果的原有顺序。

等待和重试期间，代理每 5 秒向同一个流式客户端发送心跳，收到结束事件后才交付该次响应，避免重复交付工具调用。可按 Esc 取消当前轮或按 Ctrl+C 中断命令。客户端断开后代理停止重试。

设置 `CODEXMR_ATTEMPT_TIMEOUT` 和 `CODEXMR_RETRY_INTERVAL` 可分别调整单次总时限和重试间隔，单位为秒，均须为正数。设置在新启动的 `codexmr` 进程生效。

默认日志位于 `${XDG_STATE_HOME:-$HOME/.local/state}/codexmr/retry.jsonl`。设置 `CODEXMR_RETRY_LOG` 可指定路径，设为 `0` 可关闭文件日志。每次尝试、重试、结束和取消都有记录，等待期间每 30 秒记录一次进度。按 `request` 可关联同一请求的尝试次数、阶段、耗时、HTTP 状态和重试原因。日志不写入请求地址、请求头、密钥或正文。

```sh
tail -f "${XDG_STATE_HOME:-$HOME/.local/state}/codexmr/retry.jsonl"
```

## 开发与验证

源码包自带 Linux x86-64 滤网。需要重建时，使用 Go 1.26.8 运行 `python3 native/build.py`。脚本校验固定版本 Magpie v0.1.6009 源码，构建独立滤网并生成依赖声明，也可传入已下载的源码 ZIP 路径。

```sh
python3 -m pip install .
PYTHONPATH=src python3 -m unittest discover -s tests
python3 -m pip wheel --no-deps -w dist .
```
