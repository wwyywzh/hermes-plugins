/**
 * System Monitor — Hermes desktop plugin (unified agent-plugin package, desktop half).
 *
 * 右侧 pane（CPU/内存/磁盘/网络/温度/进程 Top5 + 趋势 sparkline）
 * + 状态栏 chip（CPU / 内存两个数字，颜色区分）。
 *
 * 数据层：本插件自带的 Python 后端，挂载于本地服务 /api/plugins/system-monitor/*。
 * pane 用 ctx.rest('/snapshot')（3s，全量历史）；chip 用 ctx.rest('/summary')
 * （10s，仅 CPU/GPU 短历史，旧后端上自动回退 /snapshot）。后端 macOS 专用：
 * 快采样 2s（psutil），慢线程 macmon 5s / ioreg 电池 30s，只读、不写盘。
 *
 * UI 纪律（desktop-plugins skill）：只用主题变量着色，绝不硬编码背景色；
 * 趋势线用内联 SVG（preserveAspectRatio: none + vectorEffect 防拉伸变形）。
 */

import {
  cn,
  haptic,
  useQuery,
  Separator,
  Codicon,
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'system-monitor'

// ── Polling ─────────────────────────────────────────────────────────
const PANE_POLL_MS = 3_000
const CHIP_POLL_MS = 10_000

// ── Formatting helpers ──────────────────────────────────────────────

function fmtBytes(b) {
  if (b == null || isNaN(b)) return '—'
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
  let v = Number(b)
  let i = 0
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024
    i++
  }
  return `${i === 0 ? v : v.toFixed(1)} ${units[i]}`
}

function fmtRate(bps) {
  if (bps == null) return '—'
  return `${fmtBytes(bps)}/s`
}

function fmtUptime(s) {
  if (!s || s <= 0) return '—'
  const d = Math.floor(s / 86400)
  const h = Math.floor((s % 86400) / 3600)
  const m = Math.floor((s % 3600) / 60)
  return d > 0 ? `${d}d ${h}h ${m}m` : h > 0 ? `${h}h ${m}m` : `${m}m`
}

function formatDegradedText(health) {
  return (
    health.macmon_error ||
    health.battery_temp_error ||
    (health.macmon_stale ? 'macmon 数据过期' : null) ||
    (health.slow_running === false ? '慢指标线程未运行' : '慢指标异常')
  )
}

function fmtDurationMin(m) {
  if (m == null || m <= 0) return null
  const h = Math.floor(m / 60)
  const mm = m % 60
  return h > 0 ? `${h}h ${mm}m` : `${mm}m`
}

function batteryStatusText(power, batt) {
  const pct = batt.percent ?? power.battery_pct
  if (pct == null) return null
  const charging = batt.charging ?? power.battery_charging
  const plugged = batt.plugged ?? power.battery_plugged
  const fullyCharged = batt.fully_charged
  const eta = fmtDurationMin(batt.time_remaining_min)
  let state = ''
  if (charging) {
    state = eta ? `充电中 · 约 ${eta} 充满` : '充电中'
  } else if (fullyCharged && plugged) {
    state = '已充满'
  } else if (plugged) {
    state = '已接电源'
  } else if (eta) {
    state = `约剩 ${eta}`
  }
  return state ? `${pct}%（${state}）` : `${pct}%`
}

// 磁盘：'/' 这种裸挂载点对人不友好，给个可读名字；悬停时给全量文字明细
// （已用 / 共 / 剩余 / 设备 / 文件系统），status bar 那种只用百分比的场景也能交代清楚。
function diskLabel(mount) {
  return mount === '/' ? '根卷 /' : mount
}

function diskTitle(dk) {
  const free = Math.max(0, (dk.total || 0) - (dk.used || 0))
  return `${diskLabel(dk.mount)} · 已用 ${fmtBytes(dk.used)} / 共 ${fmtBytes(dk.total)}（剩余 ${fmtBytes(free)}）· ${dk.dev || '—'}（${dk.fs || '—'}）`
}

// ── Small UI primitives ─────────────────────────────────────────────

function Bar({ pct, colorPct }) {
  const p = Math.max(0, Math.min(100, pct || 0))
  const alertPct = colorPct ?? p
  const color =
    alertPct >= 90
      ? 'var(--ui-red)'
      : alertPct >= 70
        ? 'var(--ui-orange)'
        : 'var(--ui-accent)'
  return jsx('div', {
    className: 'h-1.5 w-full overflow-hidden rounded-full',
    style: { background: 'var(--ui-stroke-secondary)' },
    children: jsx('div', {
      className: 'h-full rounded-full',
      style: { width: `${p.toFixed(1)}%`, background: color },
    }),
  })
}

// Sparkline：保留原始采样位置，缺样处断线而不是把前后点直接连起来。
// points 里 null/undefined 表示该拍无数据（首拍速率、采样失败）。
function Spark({ points, max, height = 32, stroke = 'var(--ui-accent)' }) {
  const pts = points || []
  if (pts.length < 2) {
    return jsx('div', { style: { height }, className: 'w-full' })
  }
  const W = 100
  const H = height
  const valid = pts.filter(v => v != null)
  if (valid.length < 2) {
    return jsx('div', { style: { height }, className: 'w-full' })
  }
  const mx = max || Math.max(...valid, 1e-9)
  const step = W / (pts.length - 1)
  // 按原始索引分段：连续非 null 段画 polyline，null 处断开
  const segments = []
  let cur = []
  pts.forEach((v, i) => {
    if (v == null) {
      if (cur.length >= 2) segments.push(cur)
      cur = []
      return
    }
    const x = i * step
    const y = H - (Math.min(v, mx) / mx) * (H - 2) - 1
    cur.push(`${x.toFixed(2)},${y.toFixed(2)}`)
  })
  if (cur.length >= 2) segments.push(cur)
  if (segments.length === 0) {
    return jsx('div', { style: { height }, className: 'w-full' })
  }
  return jsx('svg', {
    viewBox: `0 0 ${W} ${H}`,
    preserveAspectRatio: 'none',
    style: { width: '100%', height, display: 'block' },
    children: segments.map((ptsStr, i) =>
      jsx('polyline', {
        points: ptsStr.join(' '),
        fill: 'none',
        stroke,
        strokeWidth: 1.2,
        vectorEffect: 'non-scaling-stroke',
      }, i)
    ),
  })
}

function SectionLabel({ children }) {
  return jsx('div', {
    className: 'text-[0.6875rem] font-semibold uppercase tracking-wide text-(--ui-text-quaternary)',
    children,
  })
}

function Row({ label, value, title, valueColor }) {
  return jsxs('div', {
    className: 'flex items-center justify-between py-0.5 gap-2',
    children: [
      jsx('span', { className: 'text-(--ui-text-tertiary) text-xs truncate', title, children: label }),
      jsx('span', {
        className: 'text-xs font-medium tabular-nums shrink-0',
        title,
        style: valueColor ? { color: valueColor } : undefined,
        children: value,
      }),
    ],
  })
}

function pctColor(p) {
  return p >= 90
    ? 'var(--ui-red)'
    : p >= 70
      ? 'var(--ui-orange)'
      : undefined
}

// 温度告警阈值按部件区分：锂电池 50°C 才算告警（日常 30–45°C 都正常），
// CPU/GPU die 温度 80°C 才算高。统一用 80 会让电池那行永远不告警。
function tempColor(kind, v) {
  if (v == null) return undefined
  return v >= (kind === 'Battery' ? 50 : 80) ? 'var(--ui-red)' : undefined
}

function tempLabel(kind) {
  return kind === 'CPU' ? 'CPU 温度' : kind === 'GPU' ? 'GPU 温度' : kind === 'Battery' ? '电池温度' : kind
}

// ── Main pane ───────────────────────────────────────────────────────

function SysPane({ ctx }) {
  const q = useQuery({
    queryKey: [ID, 'snapshot'],
    queryFn: () => ctx.rest('/snapshot'),
    refetchInterval: PANE_POLL_MS,
  })

  const d = q.data || {}
  const s = d.latest || {}
  const hist = d.history || {}
  const host = d.host || {}
  const health = d.health || {}
  const mem = s.mem || {}
  const memPressure = s.mem_pressure || {}
  const power = s.power || {}
  const batt = s.battery || {}
  const cpuFreqs = s.cpu_freqs || {}
  const gpu = s.gpu || {}
  const disks = s.disks || []
  const net = s.net || []
  const temps = s.temps || {}
  const topCpu = s.top_cpu || []
  const topMem = s.top_mem || []
  const firstFrame = !!s.stale_first

  // 加载态：首次请求尚未返回时显示骨架，而不是一堆 "—"
  if (q.isLoading && !q.data) {
    return jsxs('div', {
      className: 'flex h-full flex-col gap-2.5 overflow-y-auto p-3 text-sm',
      children: [
        jsx('div', { className: 'h-3 w-2/5 animate-pulse rounded', style: { background: 'var(--ui-stroke-secondary)' } }),
        jsx('div', { className: 'h-6 w-3/5 animate-pulse rounded', style: { background: 'var(--ui-stroke-secondary)' } }),
        jsx('div', { className: 'h-1.5 w-full animate-pulse rounded', style: { background: 'var(--ui-stroke-secondary)' } }),
        jsx('div', { className: 'h-4 w-4/5 animate-pulse rounded', style: { background: 'var(--ui-stroke-secondary)' } }),
        jsx('div', { className: 'h-4 w-3/5 animate-pulse rounded', style: { background: 'var(--ui-stroke-secondary)' } }),
      ],
    })
  }

  // 错误态：无数据时显示错误 + 重试；有旧数据时继续显示但加横幅
  if (q.isError && !q.data) {
    return jsxs('div', {
      className: 'flex h-full flex-col items-center justify-center gap-2 p-4 text-xs',
      children: [
        jsx(Codicon, { name: 'warning', className: 'text-(--ui-red)' }),
        jsx('div', { className: 'text-(--ui-red)', children: 'system-monitor 后端不可用' }),
        jsx('div', { className: 'text-(--ui-text-quaternary) text-center', children: String(q.error?.message || q.error || '') }),
        jsx('button', {
          type: 'button',
          className: 'rounded px-2 py-1 text-(--ui-accent) hover:bg-(--chrome-action-hover)',
          onClick: () => q.refetch(),
          children: '重试',
        }),
      ],
    })
  }

  // 最后更新时间（展示用，来自 sample 的 time.time() 时间戳）
  const lastUpdate = s.ts ? new Date(s.ts * 1000) : null
  const lastUpdateStr = lastUpdate
    ? lastUpdate.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
    : null
  const stale = health.stale || false
  const degraded = health.degraded || false
  const degradedText = formatDegradedText(health)

  return jsxs('div', {
    className: 'flex h-full flex-col gap-2.5 overflow-y-auto p-3 text-sm',
    children: [
      // Stale / degraded / error banner
      (stale || degraded || (q.isError && q.data))
        ? jsxs('div', {
            className: 'flex items-center gap-1.5 rounded px-2 py-1 text-[0.6875rem]',
            style: {
              background: `color-mix(in srgb, ${stale || q.isError ? 'var(--ui-red)' : 'var(--ui-orange)'} 12%, transparent)`,
              color: stale || q.isError ? 'var(--ui-red)' : 'var(--ui-orange)',
            },
            children: [
              jsx(Codicon, { name: 'warning', className: 'shrink-0' }),
              jsx('span', {
                children: stale
                  ? `数据已停止更新（${health.sample_age_s != null ? `${Math.round(health.sample_age_s)}s` : '?'} 前）`
                  : q.isError
                    ? '刷新失败，显示的是旧数据'
                    : `慢指标异常：${degradedText}`,
              }),
            ],
          })
        : null,

      // Host header
      jsxs('div', {
        className: 'flex items-center gap-1.5',
        children: [
          jsx(Codicon, { name: 'server-process', className: 'text-(--ui-accent)' }),
          jsx('span', { className: 'truncate font-medium text-xs', children: host.hostname || '—' }),
          jsx('span', {
            className: 'ml-auto shrink-0 text-[0.625rem] text-(--ui-text-quaternary) tabular-nums',
            title: `kernel ${host.kernel || ''} · ${host.arch || ''}${lastUpdateStr ? ` · 更新 ${lastUpdateStr}` : ''}`,
            children: `up ${fmtUptime(s.uptime_s)}${lastUpdateStr ? ` · ${lastUpdateStr}` : ''}`,
          }),
        ],
      }),

      // CPU
      jsxs('div', {
        className: 'flex flex-col gap-1',
        children: [
          SectionLabel({ children: 'CPU' }),
          jsxs('div', {
            className: 'flex items-baseline justify-between',
            children: [
              jsx('span', {
                className: 'text-lg font-semibold tabular-nums',
                style: { color: pctColor(s.cpu_pct) || 'var(--ui-text-secondary)' },
                children: firstFrame || s.cpu_pct == null ? '—' : `${s.cpu_pct.toFixed(0)}%`,
              }),
              jsx('span', {
                className: 'text-[0.625rem] text-(--ui-text-quaternary) tabular-nums',
                title: [
                  s.freq_mhz ? `CPU ${s.freq_mhz} MHz` : null,
                  cpuFreqs.p_mhz && cpuFreqs.e_mhz ? `P ${cpuFreqs.p_mhz} · E ${cpuFreqs.e_mhz} MHz` : null,
                  power.cpu_w != null ? `CPU ${power.cpu_w} W` : null,
                ].filter(Boolean).join(' · ') || undefined,
                children: `${host.ncpu || ''} cores · load ${(s.load || [0, 0, 0]).map(v => (v ?? 0).toFixed(2)).join(' ')}`,
              }),
            ],
          }),
          jsx(Bar, { pct: s.cpu_pct }),
          jsx(Spark, { points: hist.cpu, max: 100, height: 28 }),
          // Per-core micro bars
          (s.cores || []).length > 0
            ? jsx('div', {
                className: 'flex gap-1',
                children: (s.cores || []).map((c, i) =>
                  jsxs(
                    'div',
                    {
                      className: 'flex-1 flex flex-col gap-0.5',
                      title: `core ${i}: ${c}%`,
                      children: [
                        jsx('div', {
                          className: 'h-6 flex items-end',
                          style: { background: 'var(--ui-stroke-secondary)', borderRadius: 2 },
                          children: jsx('div', {
                            style: {
                              height: `${Math.max(2, Math.min(100, c))}%`,
                              width: '100%',
                              background: pctColor(c) || 'var(--ui-accent)',
                              borderRadius: 2,
                            },
                          }),
                        }),
                        jsx('div', {
                          className: 'text-center text-[0.5625rem] text-(--ui-text-quaternary) tabular-nums',
                          children: String(Math.round(c)),
                        }),
                      ],
                    },
                    i
                  )
                ),
              })
            : null,
        ],
      }),

      // GPU（与 CPU 同一套形式：大号百分比 + Bar + sparkline，右上角是频率）
      jsxs('div', {
        className: 'flex flex-col gap-1',
        children: [
          SectionLabel({ children: 'GPU' }),
          jsxs('div', {
            className: 'flex items-baseline justify-between',
            children: [
              jsx('span', {
                className: 'text-lg font-semibold tabular-nums',
                title: 'GPU 活跃占比（macmon 采自 GPU 性能计数器，非显存占用）',
                style: { color: pctColor(gpu.percent) || 'var(--ui-text-secondary)' },
                // GPU 占比是 macmon 的即时读数，不是两次采样的差值，首帧就有值，不用等 firstFrame
                children: gpu.percent == null ? '—' : `${gpu.percent.toFixed(0)}%`,
              }),
              jsx('span', {
                className: 'text-[0.625rem] text-(--ui-text-quaternary) tabular-nums',
                title: gpu.freq_mhz ? `GPU 频率 ${gpu.freq_mhz} MHz` : '暂无频率数据',
                children: gpu.freq_mhz ? `${gpu.freq_mhz} MHz` : '',
              }),
            ],
          }),
          jsx(Bar, { pct: gpu.percent }),
          jsx(Spark, { points: hist.gpu, max: 100, height: 24 }),
        ],
      }),

      jsx(Separator, {}),

      // Memory
      jsxs('div', {
        className: 'flex flex-col gap-1',
        children: [
          SectionLabel({ children: 'Memory' }),
          Row({
            label: 'used / total',
            value: `${fmtBytes(mem.used)} / ${fmtBytes(mem.total)}`,
          }),
          jsx(Bar, { pct: mem.pct, colorPct: memPressure.pressure_percent ?? mem.pct }),
          // Memory Pressure（Apple Silicon 比 used% 更能反映真实紧张程度）
          memPressure.pressure_percent != null
            ? jsxs('div', {
                className: 'flex items-center justify-between py-0.5 gap-2',
                children: [
                  jsx('span', { className: 'text-(--ui-text-tertiary) text-xs', children: 'pressure' }),
                  jsxs('span', {
                    className: 'text-xs font-medium tabular-nums shrink-0',
                    style: { color: pctColor(memPressure.pressure_percent) || 'var(--ui-text-secondary)' },
                    title: `Memory Pressure ${memPressure.pressure_percent}%（level ${memPressure.pressure_level}）`,
                    children: `${memPressure.pressure_percent}%`,
                  }),
                ],
              })
            : null,
          memPressure.pressure_percent != null
            ? jsx(Spark, { points: hist.mem_pressure, max: 100, height: 20, stroke: 'var(--ui-orange)' })
            : null,
          mem.swap_total > 0
            ? Row({
                label: 'swap',
                value: `${fmtBytes(mem.swap_used)} / ${fmtBytes(mem.swap_total)}`,
                valueColor: pctColor((mem.swap_used / mem.swap_total) * 100),
              })
            : null,
          jsx(Spark, { points: hist.mem, max: 100, height: 24 }),
        ],
      }),

      jsx(Separator, {}),

      // Disks
      jsxs('div', {
        className: 'flex flex-col gap-1',
        children: [
          SectionLabel({ children: 'Disk' }),
          ...disks.map((dk, i) =>
            jsxs(
              'div',
              {
                className: 'flex flex-col gap-0.5',
                children: [
                  jsxs('div', {
                    className: 'flex items-center justify-between gap-2',
                    children: [
                      jsx('span', {
                        className: 'text-xs text-(--ui-text-tertiary) truncate',
                        title: diskTitle(dk),
                        children: diskLabel(dk.mount),
                      }),
                      jsx('span', {
                        className: 'text-xs tabular-nums shrink-0',
                        title: diskTitle(dk),
                        style: { color: pctColor(dk.pct) || 'var(--ui-text-secondary)' },
                        children: `${dk.pct}%`,
                      }),
                    ],
                  }),
                  jsx(Bar, { pct: dk.pct }),
                  jsxs('div', {
                    className: 'flex items-center justify-between text-[0.625rem] text-(--ui-text-quaternary) tabular-nums',
                    children: [
                      jsx('span', { children: `${fmtBytes(dk.used)} / ${fmtBytes(dk.total)}` }),
                      jsx('span', { children: `剩余 ${fmtBytes(Math.max(0, (dk.total || 0) - (dk.used || 0)))}` }),
                    ],
                  }),
                ],
              },
              i
            )
          ),
          disks.length === 0
            ? jsx('div', { className: 'text-xs text-(--ui-text-quaternary)', children: '无挂载点' })
            : null,
          // 整机 Disk I/O（速率 + 读写双曲线，与 Network 同构；首帧就占位避免 2 秒后跳变）
          (firstFrame || s.io_read_bps != null || s.io_write_bps != null || (hist.io_r || []).length > 1)
            ? jsxs('div', {
                className: 'flex flex-col gap-1 pt-0.5',
                children: [
                  jsxs('div', {
                    className: 'flex items-center justify-between gap-2',
                    title: '整机磁盘读写速率（所有磁盘汇总，非单盘）',
                    children: [
                      jsx('span', {
                        className: 'text-xs text-(--ui-text-tertiary) tabular-nums',
                        children: `R ${fmtRate(s.io_read_bps)}`,
                      }),
                      jsx('span', {
                        className: 'text-xs text-(--ui-text-tertiary) tabular-nums',
                        children: `W ${fmtRate(s.io_write_bps)}`,
                      }),
                    ],
                  }),
                  jsx(Spark, { points: hist.io_r, height: 18 }),
                  jsx(Spark, { points: hist.io_w, height: 18, stroke: 'var(--ui-orange)' }),
                ],
              })
            : null,
        ],
      }),

      jsx(Separator, {}),

      // Network
      jsxs('div', {
        className: 'flex flex-col gap-1',
        children: [
          SectionLabel({ children: 'Network' }),
          jsxs('div', {
            className: 'flex items-center justify-between gap-2',
            children: [
              jsxs('span', {
                className: 'text-xs text-(--ui-text-tertiary) tabular-nums',
                children: ['↓ ', fmtRate(s.rx_bps)].join(''),
              }),
              jsxs('span', {
                className: 'text-xs text-(--ui-text-tertiary) tabular-nums',
                children: ['↑ ', fmtRate(s.tx_bps)].join(''),
              }),
            ],
          }),
          // RX + TX 双曲线
          jsx(Spark, { points: hist.rx, height: 20 }),
          jsx(Spark, { points: hist.tx, height: 20, stroke: 'var(--ui-orange)' }),
          // 活跃网卡明细（单个也显示名称）
          ...(net.length > 0
            ? net.slice(0, 4).map((n) =>
                jsx(
                  Row,
                  {
                    label: n.name,
                    title: `${n.name} 吞吐`,
                    value: `↓${fmtRate(n.rx_bps)} ↑${fmtRate(n.tx_bps)}`,
                  },
                  n.name
                )
              )
            : [null]),
        ],
      }),

      // Temps
      Object.keys(temps).length > 0
        ? jsxs('div', {
            className: 'flex flex-col gap-1',
            children: [
              jsx(Separator, {}),
              SectionLabel({ children: 'Temps' }),
              ...Object.entries(temps).map(([k, v]) =>
                jsx(Row, { label: tempLabel(k), value: `${v}°C`, valueColor: tempColor(k, v) }, k)
              ),
            ],
          })
        : null,

      // Power / Battery（有任意功耗/电池/适配器信息就显示）
      (power.cpu_w != null ||
        power.battery_pct != null ||
        batt.percent != null ||
        batt.cycle_count != null ||
        batt.health_pct != null ||
        batt.adapter?.watts != null ||
        batt.input_w != null ||
        batt.battery_w != null)
        ? jsxs('div', {
            className: 'flex flex-col gap-1',
            children: [
              jsx(Separator, {}),
              jsx(SectionLabel, { children: 'Power' }),
              power.cpu_w != null
                ? jsx(Row, {
                    label: 'CPU 功耗',
                    value: `${power.cpu_w} W`,
                    title: [
                      power.gpu_w != null ? `GPU ${power.gpu_w} W` : null,
                      power.chip_w != null ? `SoC ${power.chip_w} W` : null,
                      power.sys_w != null ? `整机 ${power.sys_w} W` : null,
                    ].filter(Boolean).join(' · ') || undefined,
                  })
                : null,
              batteryStatusText(power, batt)
                ? jsx(Row, {
                    label: '电池',
                    value: batteryStatusText(power, batt),
                    title: [
                      batt.voltage_v != null ? `${batt.voltage_v} V` : null,
                      batt.amperage_a != null ? `${batt.amperage_a > 0 ? `+${batt.amperage_a}` : batt.amperage_a} A` : null,
                      batt.full_mah && batt.design_mah ? `${batt.current_mah ?? '—'} / ${batt.full_mah} mAh（设计 ${batt.design_mah}）` : null,
                    ].filter(Boolean).join(' · ') || undefined,
                  })
                : null,
              (batt.cycle_count != null || batt.health_pct != null)
                ? jsx(Row, {
                    label: '健康 / 循环',
                    value: [
                      batt.health_pct != null ? `${batt.health_pct}%` : null,
                      batt.cycle_count != null ? `${batt.cycle_count} 次` : null,
                    ].filter(Boolean).join(' · '),
                    valueColor: batt.health_pct != null && batt.health_pct < 80 ? 'var(--ui-orange)' : undefined,
                    title: batt.design_cycle_count
                      ? `最大容量 ${batt.full_mah ?? '—'} / 设计 ${batt.design_mah ?? '—'} mAh · 设计循环上限 ${batt.design_cycle_count}`
                      : undefined,
                  })
                : null,
              (batt.adapter?.watts != null || batt.battery_w != null || batt.input_w != null)
                ? jsx(Row, {
                    label: batt.adapter?.watts != null ? '充电器' : '充放功率',
                    value: [
                      batt.adapter?.watts != null
                        ? `${batt.adapter.watts}W${batt.adapter.voltage_v ? ` (${batt.adapter.voltage_v}V)` : ''}`
                        : null,
                      batt.input_w != null ? `输入 ${batt.input_w}W` : null,
                      batt.battery_w != null && batt.battery_w !== 0
                        ? `${batt.battery_w > 0 ? '充' : '放'} ${Math.abs(batt.battery_w).toFixed(1)}W`
                        : (batt.plugged ? '旁路供电' : null),
                    ].filter(Boolean).join(' · '),
                    title: batt.adapter?.desc
                      ? `${batt.adapter.desc}${batt.adapter.current_a ? ` · 最高 ${batt.adapter.current_a}A` : ''}`
                      : undefined,
                  })
                : null,
              power.fan_rpm
                ? jsx(Row, {
                    label: '风扇',
                    value: power.fan_rpm.map(r => `${r} RPM`).join(' / '),
                  })
                : null,
            ],
          })
        : null,

      jsx(Separator, {}),

      // Processes
      jsxs('div', {
        className: 'flex flex-col gap-1',
        children: [
          SectionLabel({ children: 'Top CPU' }),
          ...topCpu.map(p =>
            jsx(
              Row,
              {
                label: `${p.name} (${p.pid})`,
                title: `pid ${p.pid} · RSS ${fmtBytes(p.rss)} · CPU ${p.cpu_pct}%（占整机）`,
                value: `${p.cpu_pct.toFixed(1)}%`,
                valueColor: pctColor(p.cpu_pct),
              },
              `c${p.pid}`
            )
          ),
          topCpu.length === 0
            ? jsx('div', { className: 'text-xs text-(--ui-text-quaternary)', children: firstFrame ? '采样中…' : '—' })
            : null,
          jsx('div', { className: 'pt-1' }),
          SectionLabel({ children: 'Top Memory' }),
          ...topMem.map(p =>
            jsx(
              Row,
              {
                label: `${p.name} (${p.pid})`,
                title: `pid ${p.pid} · RSS ${fmtBytes(p.rss)}${p.cpu_pct != null ? ` · CPU ${p.cpu_pct}%` : ''}`,
                value: fmtBytes(p.rss),
              },
              `m${p.pid}`
            )
          ),
          topMem.length === 0
            ? jsx('div', { className: 'text-xs text-(--ui-text-quaternary)', children: firstFrame ? '采样中…' : '—' })
            : null,
        ],
      }),

      // Footer
      jsx('div', {
        className: 'text-[0.5625rem] text-(--ui-text-quaternary)',
        title: `kernel ${host.kernel || ''} · ${host.arch || ''}`,
        children: `${host.kernel || ''} · ${host.arch || ''} · 采样 2s`,
      }),
    ],
  })
}

// ── Status bar chip ─────────────────────────────────────────────────

function SysChip({ ctx }) {
  const q = useQuery({
    queryKey: [ID, 'summary'],
    queryFn: async () => {
      try {
        return await ctx.rest('/summary')
      } catch {
        // 兼容尚未重启的旧后端；独立 queryKey 仍保证 chip 自己的 10s 节奏。
        return ctx.rest('/snapshot')
      }
    },
    refetchInterval: CHIP_POLL_MS,
  })

  const d = q.data || {}
  const s = d.latest || {}
  const hist = d.history || {}
  const health = d.health || {}
  const mem = s.mem || {}
  const memPressure = s.mem_pressure || {}
  const power = s.power || {}
  const batt = s.battery || {}
  const gpu = s.gpu || {}
  const temps = s.temps || {}
  const firstFrame = !!s.stale_first
  const stale = health.stale || false
  const degraded = health.degraded || false
  const degradedText = formatDegradedText(health)

  // chip 只显示两个数字：CPU 与内存占用，用颜色区分。只有 ≥90% 才转红告警
  // —— 不加 70% 那档，否则这台机器内存常年 80% 出头，颜色就失去区分作用。
  // 配色要"一眼分开"：CPU 蓝 / 内存暖橙红，冷暖对立；蓝配绿同属冷色、明度又都低，
  // 扫一眼分不出来。两种色都混 20% 前景色：浅色下压深保对比度，深色下提亮免得发黑。
  const tint = (hue) => `color-mix(in srgb, ${hue} 80%, var(--ui-base))`
  const cpuPct = firstFrame ? null : s.cpu_pct
  const memPct = mem.pct
  const memAlertPct = memPressure.pressure_percent ?? mem.pct
  const chipColor = (pct, base) => (pct != null && pct >= 90 ? 'var(--ui-red)' : base)
  const cpuColor = chipColor(cpuPct, tint('var(--ui-blue)'))
  const memColor = chipColor(memAlertPct, tint('color-mix(in srgb, var(--ui-orange) 78%, var(--ui-red))'))
  const errColor = 'var(--ui-red)'

  const trigger = jsxs('button', {
    type: 'button',
    className: cn(
      'inline-flex h-full items-center gap-1.5 px-1.5 text-[0.6875rem] transition-colors',
      'text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground',
      'tabular-nums'
    ),
    onClick: () => haptic('tap'),
    'aria-label': 'System monitor — open breakdown',
    title: [
      `CPU ${cpuPct == null ? '—' : `${cpuPct.toFixed(0)}%`} · 内存 ${memPct == null ? '—' : `${memPct.toFixed(0)}%`}`,
      stale ? `数据已停止更新（${health.sample_age_s != null ? `${Math.round(health.sample_age_s)}s` : '?'} 前）` : null,
      degraded ? `慢指标异常：${degradedText}` : null,
      q.isError ? '刷新失败' : null,
    ].filter(Boolean).join(' · '),
    children: [
      q.isError || stale || degraded
        ? jsx('span', { className: 'font-medium', style: { color: errColor }, children: '!' })
        : null,
      jsx('span', {
        className: 'font-medium',
        style: { color: cpuColor },
        children: cpuPct == null ? '—' : `${cpuPct.toFixed(0)}%`,
      }),
      jsx('span', {
        className: 'font-medium',
        style: { color: memColor },
        children: memPct == null ? '—' : `${memPct.toFixed(0)}%`,
      }),
    ],
  })

  return jsxs(Popover, {
    children: [
      jsx(PopoverTrigger, { asChild: true, children: trigger }),
      jsx(PopoverContent, {
        className: 'w-72 p-3 text-xs',
        side: 'top',
        align: 'end',
        children: jsxs('div', {
          className: 'flex flex-col gap-2',
          children: [
            (q.isError || stale || degraded)
              ? jsxs('div', {
                  className: 'flex items-center gap-1.5 rounded px-2 py-1 text-[0.6875rem]',
                  style: {
                    background: `color-mix(in srgb, ${stale || q.isError ? 'var(--ui-red)' : 'var(--ui-orange)'} 12%, transparent)`,
                    color: stale || q.isError ? 'var(--ui-red)' : 'var(--ui-orange)',
                  },
                  children: [
                    jsx(Codicon, { name: 'warning', className: 'shrink-0' }),
                    jsx('span', {
                      className: 'flex-1',
                      children: stale
                        ? `数据已停止更新（${health.sample_age_s != null ? `${Math.round(health.sample_age_s)}s` : '?'} 前）`
                        : q.isError
                          ? '刷新失败'
                          : `慢指标异常：${degradedText}`,
                    }),
                    q.isError
                      ? jsx('button', {
                          type: 'button',
                          className: 'rounded px-1 text-(--ui-accent)',
                          onClick: () => q.refetch(),
                          children: '重试',
                        })
                      : null,
                  ],
                })
              : null,
            jsxs('div', {
              className: 'flex items-center gap-1.5',
              children: [
                jsx(Codicon, { name: 'server-process', className: 'text-(--ui-accent)' }),
                jsx('span', { className: 'font-semibold', children: d.host?.hostname || 'System' }),
                jsx('span', {
                  className: 'ml-auto text-[0.625rem] text-(--ui-text-quaternary) tabular-nums',
                  children: `up ${fmtUptime(s.uptime_s)}`,
                }),
              ],
            }),
            Row({ label: 'CPU', value: firstFrame || s.cpu_pct == null ? '—' : `${s.cpu_pct.toFixed(0)}%`, valueColor: pctColor(s.cpu_pct) }),
            jsx(Spark, { points: hist.cpu, max: 100, height: 22 }),
            Row({
              label: 'GPU',
              value: gpu.percent == null ? '—' : `${gpu.percent.toFixed(0)}%${gpu.freq_mhz ? ` · ${gpu.freq_mhz} MHz` : ''}`,
              valueColor: pctColor(gpu.percent),
              title: gpu.freq_mhz ? `GPU 活跃占比 · 频率 ${gpu.freq_mhz} MHz` : 'GPU 活跃占比（macmon）',
            }),
            jsx(Spark, { points: hist.gpu, max: 100, height: 22 }),
            Row({
              label: 'Memory',
              value: `${fmtBytes(mem.used)} / ${fmtBytes(mem.total)}${mem.pct != null ? ` (${mem.pct}%)` : ''}`,
              valueColor: pctColor(memPressure.pressure_percent ?? mem.pct),
            }),
            memPressure.pressure_percent != null
              ? Row({
                  label: '  pressure',
                  value: `${memPressure.pressure_percent}%`,
                  valueColor: pctColor(memPressure.pressure_percent),
                  title: `Memory Pressure ${memPressure.pressure_percent}%`,
                })
              : null,
            jsx(Bar, { pct: mem.pct, colorPct: memPressure.pressure_percent ?? mem.pct }),
            ...(s.disks || []).slice(0, 2).map((dk, i) =>
              jsxs(
                'div',
                {
                  className: 'flex flex-col gap-0.5',
                  children: [
                    Row({
                      label: diskLabel(dk.mount),
                      value: `${dk.pct}%`,
                      valueColor: pctColor(dk.pct),
                      title: diskTitle(dk),
                    }),
                    jsx(Bar, { pct: dk.pct }),
                    jsx('div', {
                      className: 'text-[0.625rem] text-(--ui-text-quaternary) tabular-nums',
                      title: diskTitle(dk),
                      children: `${fmtBytes(dk.used)} / ${fmtBytes(dk.total)} · 剩余 ${fmtBytes(Math.max(0, (dk.total || 0) - (dk.used || 0)))}`,
                    }),
                  ],
                },
                i
              )
            ),
            Row({ label: 'Network', value: `↓${fmtRate(s.rx_bps)} ↑${fmtRate(s.tx_bps)}` }),
            Row({
              label: 'Disk I/O',
              value: `R ${fmtRate(s.io_read_bps)} · W ${fmtRate(s.io_write_bps)}`,
            }),
            ...(batteryStatusText(power, batt)
              ? [
                  Row({
                    label: 'Battery',
                    value: batteryStatusText(power, batt),
                    title: [
                      batt.health_pct != null ? `健康 ${batt.health_pct}%` : null,
                      batt.cycle_count != null ? `${batt.cycle_count} 次循环` : null,
                      batt.adapter?.watts != null ? `${batt.adapter.watts}W 适配器` : null,
                    ].filter(Boolean).join(' · ') || undefined,
                  }),
                ]
              : [null]),
            ...(Object.keys(temps).length > 0
              ? [
                  jsx(Separator, {}),
                  ...Object.entries(temps).map(([k, v]) =>
                    jsx(
                      Row,
                      {
                        label: tempLabel(k),
                        value: `${v}°C`,
                        valueColor: tempColor(k, v),
                      },
                      `t${k}`
                    )
                  ),
                ]
              : [null]),
          ],
        }),
      }),
    ],
  })
}

// ── Plugin export ───────────────────────────────────────────────────

export default {
  id: ID,
  name: 'System Monitor',
  register(ctx) {
    // Right-side pane
    ctx.register({
      id: 'pane',
      area: 'panes',
      title: 'System',
      data: { placement: 'right', width: '260px' },
      render: () => jsx(SysPane, { ctx }),
    })

    // Status bar chip
    ctx.register({
      id: 'chip',
      area: 'statusBar.right',
      order: 120,
      render: () => jsx(SysChip, { ctx }),
    })
  },
}
