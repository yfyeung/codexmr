# codexmr

codexmr 通过 Magpie 将全局 Codex 接入 ModelRouter。**codexmr 和 codex 用法一样**，只需把命令开头的 `codex` 换成 `codexmr`。子命令、参数和交互快捷键都沿用 Codex。

## 安装

支持 Linux x86_64 和 Python 3.11 及以上版本。先用 `codex --version` 确认全局 Codex 可用。首次安装 Codex 可运行 `npm install -g @openai/codex@latest`。

```sh
pip install codexmr
```

## 使用

```sh
codexmr                       # 开始交互会话
codexmr exec "解释这个项目"   # 直接运行任务
codexmr resume                # 继续已有会话
codexmr --help                # 查看 Codex 命令和参数
```

首次启动时按提示输入 ModelRouter 密钥，也可以提前设置 `MODELROUTER_API_KEY`。已有配置会沿用当前密钥、滤网和模型偏好。

每次启动都会从 `PATH` 查找全局 Codex，并同步模型列表和推理档位。更新全局 Codex 后，重新启动 `codexmr` 即可使用新版。在会话中输入 `/model` 可切换模型和档位。

遇到 `credit_balance_exhausted` 时，codexmr 会持续重试当前请求，直到成功或取消。按 Esc 取消当前轮，按 Ctrl+C 中断命令。模型响应完成后统一显示输出，避免重复执行工具调用。

## 管理命令

| 命令 | 用途 |
| --- | --- |
| `codexmr --version` | 查看当前使用的 Codex 版本 |
| `codexmr-ctl status` | 查看 Magpie 运行状态 |
| `codexmr-ctl sync` | 同步模型列表和推理档位 |
| `codexmr-ctl check --all-words` | 检查模型目录和滤网词表 |
| `codexmr-ctl set-key` | 更新 ModelRouter 密钥 |

自动化配置可使用 `codexmr-ctl init --key-file /path/to/key`。用 `codexmr-ctl init --help` 查看端口和上游地址选项。
