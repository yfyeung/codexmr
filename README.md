# codexmr

codexmr 通过 Magpie 把全局 Codex 接到 ModelRouter。适用于 Linux x86_64 和 Python 3.11 及以上版本。本包带有 Magpie 0.1.6009。

## 安装与启动

在 wheel 文件所在目录执行：

```sh
python -m pip install ./codexmr-1.0.0-py3-none-linux_x86_64.whl
codexmr
```

首次使用时按提示输入 ModelRouter 密钥。已有安装会沿用原来的密钥、滤网、插件、端口和 Codex 配置。正在处理请求的旧网关会在空闲时切换到新版。自定义安装目录可通过 `CODEXMR_PREFIX` 指定。

每次启动都会从 `PATH` 查找全局 `codex`，读取它的模型列表和推理档位。用 `/model` 切换模型和档位。全局 Codex 更新后，重开 `codexmr` 即可使用新版。通过 npm 安装或更新全局 Codex 的命令是 `npm install -g @openai/codex@latest`。

遇到 `credit_balance_exhausted` 时，codexmr 持续重试当前请求，直到成功或取消。按 Esc 取消当前轮，按 Ctrl+C 可中断命令。为避免重复交付工具调用，每次模型响应完成后再显示这一批内容。

## 常用命令

| 命令 | 用途 |
| --- | --- |
| `codexmr --version` | 查看绑定的 Codex 版本 |
| `codexmr-ctl status` | 查看 Magpie 版本和运行状态 |
| `codexmr-ctl sync` | 立即同步模型列表和推理档位 |
| `codexmr-ctl check --all-words` | 检查模型目录和完整滤网词表 |
| `codexmr-ctl set-key` | 更新 ModelRouter 密钥 |

自动化安装可设置 `MODELROUTER_API_KEY`，也可运行 `codexmr-ctl init --key-file /path/to/key`。用 `codexmr-ctl init --help` 查看端口和上游地址选项。
