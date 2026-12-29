# lid-awake

macOS 合盖不睡开关。状态栏右侧一个 emoji 按钮，点一下切换
`sudo pmset -a disablesleep 1|0`，`☕` = 阻止休眠（合盖也跑），`💤` = 正常休眠。

## 后端（`dashboard/plugin_api.py`）

挂载为 `/api/plugins/lid-awake/*`，复用本地服务端口，不新开监听。

| 路由 | 作用 |
|---|---|
| `GET /status` | 读 `pmset -g` 的 `SleepDisabled`，返回 `{"enabled": bool}` |
| `GET /toggle?enabled=true\|false` | 设置 `disablesleep`，返回新状态 |

## 前端（`desktop/plugin.js`）

在 `statusBar.right` 注册一个 chip（`order: 110`，排 system-monitor 左边）。
挂载时拉 `/status` 取初值；点按乐观更新，失败回滚并 `host.notify` 报错。

## 依赖 / 前提

- macOS `pmset`。
- **免密 sudo**：后端以 `sudo /usr/bin/pmset ...` 调用，需要给运行 Hermes 的用户配
  `/etc/sudoers.d` 里针对 `/usr/bin/pmset` 的 `NOPASSWD`，否则切换会失败（前端会报错回滚，不会静默）。

## 安装

```bash
hermes plugins install wwyywzh/hermes-plugins#plugins/lid-awake --enable --force
```

`--force` 是必须的：这个插件调 `sudo pmset`，安装时的安全扫描会判 CAUTION 并拦下，确认过
代码再加 `--force`。
