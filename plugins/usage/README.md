# usage — 统一包插件（token 用量统计）

`~/.hermes/desktop-plugins/token-usage` 的路径2重构版：agent 插件 + desktop UI
合成**一个可整体安装/卸载的功能包**，不再依赖注入核心文件的 RPC，hermes 升级免疫。

## 结构

```
~/.hermes/plugins/usage/
├── plugin.yaml              # agent 插件 manifest（hermes plugins enable/disable 管理）
├── dashboard/
│   ├── manifest.json        # dashboard 后端声明 {"name":"usage","api":"plugin_api.py"}
│   └── plugin_api.py        # FastAPI router → 挂载到本地服务 /api/plugins/usage/*
├── desktop/
│   └── plugin.js            # 桌面 UI 半（右侧 pane + 状态栏 chip），Settings→Plugins 开关
├── scripts/
│   └── smoke-desktop.mjs    # 前端冒烟测试（SSR 渲染 + 数据门断言）
└── tests/
    └── test_plugin_api.py   # 后端测试（29 例：合成 fixture + 真实库冒烟）
```

## 与 token-usage 的差异

| | token-usage | usage |
|---|---|---|
| 后端 | 注入 `tui_gateway/methods_session.py` 的 managed block（升级即失效，靠 restore 脚本救） | 自带 `plugin_api.py`，只读打开 state.db，零核心侵入 |
| 数据门 | `host.request('usage.*')` RPC | `ctx.rest('/daily'|'/weekly'|'/monthly'|'/history'|'/stats'|'/web')` |
| web 统计 | 依赖的 `usage.web` RPC 核心里未安装（restore 未跑）= **实际不可用** | 内置 `/web` 端点，真正可用 |
| context 窗口 | `session.context_breakdown` RPC | 同左（核心自带、升级安全，保持 host.request） |
| 端口 | 无 | 无（router 挂进现有本地服务进程，零新监听） |

## 统计语义（与原版逐位一致）

- **活动归因**：跨窗口会话按 `(active=1 OR compacted=1)` 消息份额切分到各时间窗；
  无消息时按时间比例回退。绝不 first_seen 桶分（2026-08-04 修复语义）。
  **压缩(compaction)只是把历史消息标成 active=0+compacted=1，它们仍属于本会话**——
  只数 active=1 会让分母塌缩成压缩后的尾巴，把整段历史 token 挤到最近一天
  （2026-11-28 修复，核心 170d9637eab 后台空闲压缩上线后暴露；勿回退）。
- **消息行按 `message_uid` 去重**：压缩会给同一个 uid 重复插入归档行（真实库实测同
  uid 最多 5 行、48 个跨时间戳），逐行计数等于把一句话算成多次活动。无该列的旧库退回
  逐行统计。
- **单点用量行**（`first_seen == last_seen` 且区间内无消息）整行归入 `first_seen`
  所在日：`/weekly` 本来就是 `frac=1.0`，`/history` 以前直接丢弃，导致 7 日求和
  对不上 weekly（实测差 3.7M token / 77 calls，2026-11-28 补齐，现差 0）。
- **日界**：系统本地时区零点。
- input = input_tokens + cache_read + cache_write（全 prompt 含缓存）；
  reasoning 单列不叠加。
- `/stats`：DB 直查单会话聚合（GUI 重启后依然准确），`from_db: true`。
- `/web`：`role='tool' AND (active=1 OR compacted=1)`，排除 rewind/undo 行。
- fail-open：库缺失/查询异常一律返回零结构，前端显示 0 不报错。

## 测试

```bash
# 后端（29 例）
cd ~/.hermes/plugins/usage && ~/.hermes/hermes-agent/venv/bin/python -m pytest tests/ -q

# 前端冒烟（数据门 + SSR 渲染断言）
node ~/.hermes/plugins/usage/scripts/smoke-desktop.mjs
```

后端支持 `USAGE_TEST_DB` 环境变量覆盖库路径（仅测试用；生产只读
`$HERMES_HOME/state.db`，`mode=ro` 打开，绝不写入）。

## 启用状态

- Python 半：`plugins.enabled` 已含 `usage`（2026-08-22 `hermes plugins enable usage`）。
  后端路由在**本地服务进程启动时**挂载——桌面 app 重启后生效。
- Desktop 半：首次出现在 Settings → Plugins 里是**关闭**状态，需手动打开
  （统一包的默认姿态：装了 ≠ 开）。
- 旧 token-usage / web-usage 插件保留未动；确认新插件无误后可在
  Settings → Plugins 关闭它们（或直接删 `~/.hermes/desktop-plugins/{token,web}-usage`，
  连同各自的 restore 三件套一起退役）。

## 升级后需要做什么？

什么都不用做。这就是本插件存在的意义。
