# system-monitor

Hermes 桌面端右侧的资源监控面板（macOS 专用）。只读采样，不写任何文件。

## 前端（`desktop/plugin.js`）

- 右侧 pane（`panes`，`placement: right`，宽 260px）：CPU（总/每核）、内存/交换、磁盘、网卡吞吐、
  GPU、温度、进程 CPU Top5，配内联 SVG sparkline（`preserveAspectRatio: none` + `vectorEffect`）
  和最近 6 分钟趋势。
- 状态栏 chip（`statusBar.right`，`order: 120`）：CPU / 内存两个数字，按阈值着色。
- 数据层只走 `ctx.rest('/snapshot')`（3s）和 `ctx.rest('/summary')`（10s），旧后端没有
  `/summary` 时自动回退 `/snapshot`。着色全用主题变量，不硬编码颜色。

## 后端（`dashboard/plugin_api.py`）

由本地 web 服务挂载为 `/api/plugins/system-monitor/*`，复用现有端口，不新开监听。

| 路由 | 内容 |
|---|---|
| `GET /snapshot` | 全量快照 + 最近 180 拍历史（约 6 分钟，pane 用） |
| `GET /summary` | 轻量快照 + 最近 60 拍 CPU/GPU 历史（chip 用） |
| `GET /health` | 存活探针：快/慢线程、stale/degraded、探针错误 |
| `GET /stats` | 旧版扁平结构，保留兼容 |

设计要点：
- 后台采样线程 2s 一拍，首请求才惰性启动；速率类指标靠相邻两拍差分，首拍为 `None`（前端显示 `—`）。
- 快慢分离：`macmon`（一次 ~1.1s）和 `ioreg` 电池（30s 一次，免 sudo）在独立的慢速线程刷新共享快照，
  主循环只读内存缓存，避免 2s 节奏漂移。
- 环形历史保留最近 600 拍（~20 分钟）。
- 温度：`macmon pipe --samples 1`（Apple Silicon，免 sudo）+ `ioreg` 电池温度兜底。

## 依赖

- Python：`psutil`（Hermes 运行环境里没有的话 `pip install psutil`）。
- 可选 CLI：`macmon`（Apple Silicon 的 GPU 使用率/频率/温度；没有就降级，GPU 部分显示 `—`）。
- `ioreg`（macOS 自带）。

## 安装

```bash
hermes plugins install wwyywzh/hermes-plugins#plugins/system-monitor --enable
```
