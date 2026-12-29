# hermes-plugins

我（wwyywzh）给 [Hermes Agent](https://github.com/NousResearch/hermes-agent) 写的插件合集。
一个仓库放 4 个插件，每个插件各自是独立的 Hermes 插件目录，用 `#子目录` 单独安装。

| 插件 | 形态 | 一句话 | 主要依赖 |
|---|---|---|---|
| [`usage`](plugins/usage/) | agent + dashboard API + 桌面端 | token / web 工具用量统计（日/周/月/历史，右侧 pane + 状态栏 chip），只读打开 state.db，零核心侵入 | Hermes 自带 `state.db` |
| [`system-monitor`](plugins/system-monitor/) | dashboard API + 桌面端 | macOS 资源监控：CPU/GPU/内存/磁盘/网络/温度/进程 Top5，sparkline 与历史环形缓冲 | `psutil`、`macmon`（可选）、`ioreg` |
| [`lid-awake`](plugins/lid-awake/) | dashboard API + 桌面端 | 状态栏一键开关「合盖不睡」（`sudo pmset -a disablesleep`） | macOS、免密 `sudo pmset` |
| [`mistral-vibe-acp`](plugins/mistral-vibe-acp/) | model provider | 走本地 Mistral Vibe CLI 的 ACP provider：Hermes 持有对话/工具调用/审批，Vibe 只做推理 | Hermes ≥ 0.23.4、`uv tool install mistral-vibe` |

## 安装

单个插件装（`--enable` 顺手启用）：

```bash
hermes plugins install wwyywzh/hermes-plugins#plugins/usage --enable
hermes plugins install wwyywzh/hermes-plugins#plugins/system-monitor --enable
hermes plugins install wwyywzh/hermes-plugins#plugins/mistral-vibe-acp --enable

# lid-awake 会调 `sudo pmset`，安装扫描判 CAUTION 并拦下，需自己确认后加 --force：
hermes plugins install wwyywzh/hermes-plugins#plugins/lid-awake --enable --force
```

> Hermes 的 `install` 会按 manifest 的 `name:` 放进 `$HERMES_HOME/plugins/<name>`，桌面端半（`desktop/plugin.js`）由 Hermes 自己同步到 `desktop-plugins/`。

装完重启 Hermes（网关 / 桌面端）生效。

Python 依赖装进 Hermes 自己的运行环境里（哪个 python 跑网关就装到哪个）：

```bash
pip install psutil                       # system-monitor
# 其余插件只用 Hermes 自带依赖（fastapi 等），不用另装
```

## 仓库结构

```
plugins/
  usage/                plugin.yaml · dashboard/（FastAPI APIRouter）· desktop/ · tests/ · scripts/
  system-monitor/       plugin.yaml · dashboard/ · desktop/
  lid-awake/            dashboard/ · desktop/
  mistral-vibe-acp/     plugin.yaml · 各 provider 模块 · 自带单测
```

每个插件的 README 在各自目录里。

## 测试

```bash
# usage 后端 30 例 pytest（合成 fixture + 真实 state.db 只读冒烟）
python -m pytest plugins/usage/tests -q
# usage 桌面端 SSR 冒烟（需本机 Hermes 桌面端 node_modules）
node plugins/usage/scripts/smoke-desktop.mjs
# mistral-vibe-acp 单测
cd plugins/mistral-vibe-acp && PYTHONPATH=$HOME/.hermes/hermes-agent python -m unittest discover -p 'test_*.py'
# 单插件校验（manifest/扫描/桌面面）
hermes plugins validate plugins/usage
```

## 约定与边界

- 这些插件都是**个人自用**的，按 Hermes 的插件约定写，不修改 Hermes 核心文件；升级免疫靠
  `plugin_api.py`（dashboard 路由）。
- 面向 macOS（`system-monitor` 用 `ioreg`/`macmon`，`lid-awake` 用 `pmset`）；`usage`
  纯 sqlite 可跨平台。
- 数据都在 `$HERMES_HOME` 下，不进仓库：`plugins/*/data/`、`conversations/`、`config.json`
  等运行时状态已 gitignore。
- 仓库里的代码做过脱敏：本机用户名/家目录路径改成 `$HOME`/`$HERMES_HOME` 表达式，内网网关地址
  改成 `127.0.0.1` 占位。功能等价，你装到自己机器上按需在 `config.yaml` / 插件 config 里填真实地址。
- 许可证：MIT（见 `LICENSE`）。`plugins/mistral-vibe-acp/` 目录保留其自带的 `LICENSE`
  （Copyright (c) 2025 Nous Research）。
