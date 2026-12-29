/**
 * Usage — Hermes desktop plugin (unified agent-plugin package, desktop half).
 *
 * 功能与 ~/.hermes/desktop-plugins/token-usage 完全一致：
 * 右侧 pane（模型徽章、context 窗口条、token 明细、7 天 sparkline、
 * 今日/周/月分区）+ 状态栏 chip（当前会话 context 占用 + 缓存命中率
 * + 完整 popover）。
 *
 * 与 token-usage 的差异（数据层）：
 *  - token 统计改走本插件自带的 Python 后端 ctx.rest('/daily'|'/weekly'|
 *    '/monthly'|'/history'|'/stats'|'/web')，挂载于本地服务
 *    /api/plugins/usage/* —— 复用现有端口，零新监听；后端只读打开
 *    state.db，不依赖注入核心文件的 RPC，hermes 升级不再失效。
 *  - usage.web 后端同样内置（旧版依赖的 usage.web RPC 核心里并未安装，
 *    本插件把这块也搬了进来，功能比旧版完整）。
 *  - session.context_breakdown 是核心自带 RPC（升级安全），保持
 *    host.request 直连以获得实时 context 窗口占用。
 *
 * 事件驱动失效 + 慢速兜底轮询策略与 token-usage v2 相同。
 */

import {
  cn,
  host,
  haptic,
  useValue,
  useQuery,
  queryClient,
  Separator,
  Codicon,
  compactNumber,
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'
import { useState } from 'react'

const ID = 'usage'

// ── Polling: events drive real updates; these are idle fallbacks only ─────
const SESSION_POLL_MS = 60_000
const WINDOW_POLL_MS = 300_000

// ── Helpers ──────────────────────────────────────────────────────────

function pct(used, max) {
  if (!max || max <= 0) return 0
  return Math.min(100, Math.round((used / max) * 100))
}

const MODEL_PALETTE = ['#4da6ff', '#34d399', '#f5a623', '#f472b6', '#a78bfa', '#22d3ee', '#fb923c', '#e879f9']
function modelColor(name) {
  const s = String(name || 'unknown')
  let h = 0
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0
  return MODEL_PALETTE[h % MODEL_PALETTE.length]
}

function hitRateColor(rate) {
  if (rate >= 80) return '#34d399'
  if (rate >= 50) return '#f5a623'
  return '#f87171'
}

// Exact number for tooltips/aria; compactNumber for display.
function exactNum(n) {
  return (n ?? 0).toLocaleString('en-US')
}

// Cache breakdown fragment shared by pane and chip: `(X cached · Y% hit ·
// Z write)`. Pure so it's directly testable.
function CacheInfo({ cacheRead, cacheWrite, hitRate }) {
  if (!cacheRead && !cacheWrite) return null
  return jsxs('span', {
    className: 'text-(--ui-text-quaternary) ml-1',
    children: [
      '(',
      ...(cacheRead > 0
        ? [
            jsx(
              'span',
              {
                className: 'text-(--ui-accent)',
                children: `${compactNumber(cacheRead)} cached`,
              },
              'cached'
            ),
            ' · ',
            jsx('span', { style: { color: hitRateColor(hitRate) }, children: `${hitRate}%` }, 'hit'),
            ' hit',
          ]
        : []),
      ...(cacheWrite > 0
        ? [
            cacheRead > 0 ? ' · ' : '',
            `${compactNumber(cacheWrite)} write`,
          ]
        : []),
      ')',
    ],
  })
}

// ── Context bar color by fill level ─────────────────────────────────

function barColor(p) {
  if (p >= 85) return 'var(--ui-destructive, #e5484d)'
  if (p >= 60) return 'var(--ui-warning, #f5a623)'
  return 'var(--ui-accent)'
}

// ── Stat row ─────────────────────────────────────────────────────────

function StatRow({ label, value, sub, color }) {
  return jsxs('div', {
    className: 'flex items-center justify-between py-0.5',
    children: [
      jsx('span', {
        className: 'text-(--ui-text-tertiary) text-xs',
        children: label,
      }),
      jsxs('span', {
        className: 'text-xs font-medium tabular-nums',
        style: color ? { color } : undefined,
        children: sub
          ? [value, jsx('span', { className: 'text-(--ui-text-quaternary) ml-1', children: sub })]
          : [value],
      }),
    ],
  })
}

// ── Context bar ──────────────────────────────────────────────────────
// `estimated` marks a local current-window estimate. It is still occupancy,
// so it gets a normal fill and percentage, prefixed with ~ like Hermes core.

function ContextBar({ used, max, label, estimated = false }) {
  const hasMax = max > 0
  const p = hasMax ? pct(used, max) : null
  const prefix = estimated ? '~' : ''
  return jsxs('div', {
    className: 'flex flex-col gap-1',
    children: [
      jsxs('div', {
        className: 'flex items-center justify-between text-xs',
        children: [
          jsx('span', {
            className: 'text-(--ui-text-tertiary)',
            children: label || 'Context Window',
          }),
          jsx('span', {
            className: 'tabular-nums font-medium',
            title: hasMax
              ? `${prefix}${exactNum(used)} / ${exactNum(max)}${estimated ? ' (estimated current-window occupancy)' : ''}`
              : `${prefix}${exactNum(used)} (estimated current-window occupancy; window limit unknown)`,
            children: hasMax
              ? `${prefix}${compactNumber(used)} / ${compactNumber(max)}`
              : `${prefix}${compactNumber(used)}`,
          }),
        ],
      }),
      hasMax
        ? jsx('div', {
            className: 'h-2 w-full rounded-full overflow-hidden',
            style: { background: 'var(--ui-stroke-secondary)' },
            children: jsx('div', {
              className: 'h-full rounded-full transition-all duration-300',
              style: { width: `${p}%`, background: barColor(p) },
            }),
          })
        : null,
      jsx('div', {
        className: 'text-right text-[0.625rem] text-(--ui-text-quaternary) tabular-nums',
        children: hasMax ? `${prefix}${p}% used` : `${estimated ? '估算 · ' : ''}窗口上限未知`,
      }),
    ],
  })
}

// One source of truth for pane + chip. `estimated_total` is the backend's
// estimate of the CURRENT context window (prompt + tools + transcript), not
// lifetime token throughput. Never substitute /stats session totals here.
// While busy, prefer the focused session's streamed usage; otherwise prefer
// the fresher breakdown RPC, then fall back to whichever source has occupancy.
// When an agentless breakdown omits `context_max`, `fallbackMax` supplies the
// model's advertised/configured window resolved offline from session metadata.
function deriveContextState(cbd = {}, liveUsage = null, busy = false, fallbackMax = 0) {
  const read = (source = {}, extraMax = 0) => {
    const max = source.context_max || extraMax || 0
    const measured = source.context_used || 0
    const estimatedTotal = source.estimated_total || 0
    const rawUsed = measured > 0 ? measured : estimatedTotal
    if (rawUsed <= 0) return { used: 0, max, pct: null, estimated: false, available: false }

    const estimated = measured > 0 ? !!source.context_estimated : true
    // After restart/reap, core can return a valid current-window estimate with
    // no known capacity. Keep that estimate; only the ratio is unavailable.
    if (max <= 0) return { used: rawUsed, max: 0, pct: null, estimated: true, available: true }

    // Match core: a single prompt cannot exceed its model window; clamp local
    // estimate drift before deriving the percentage.
    const used = Math.min(rawUsed, max)
    return { used, max, pct: pct(used, max), estimated, available: true }
  }

  const live = read(liveUsage || {})
  const stored = read(cbd || {}, fallbackMax)
  const primary = busy ? live : stored
  const secondary = busy ? stored : live
  // A reading with a known window is more informative than an estimate-only
  // fallback, regardless of which source supplied it.
  if (primary.available && primary.max > 0) return primary
  if (secondary.available && secondary.max > 0) return secondary
  if (primary.available) return primary
  if (secondary.available) return secondary
  return primary.max > 0 ? primary : secondary
}

// ── Per-model row (expandable list) ──────────────────────────────────

function ModelRow({ m, dim }) {
  const safeModel = m.model || 'unknown'
  const modelName = safeModel.length > 24 ? safeModel.slice(0, 21) + '...' : safeModel
  const cacheShare = m.input > 0 && m.cache_read > 0 ? Math.round((m.cache_read / m.input) * 100) : 0
  return jsxs('div', {
    className:
      'flex items-center justify-between py-0.5 text-[0.6875rem] text-(--ui-text-tertiary) opacity-90',
    title: `${safeModel} — in ${exactNum(m.input)} (cache ${exactNum(m.cache_read || 0)} · ${cacheShare}%), out ${exactNum(m.output)}, ${m.api_calls ?? 0} calls`,
    children: [
      jsxs('span', {
        className: 'truncate min-w-0',
        children: [
          jsx('span', {
            style: { color: modelColor(safeModel) },
            children: modelName,
          }),
          jsx('span', {
            className: 'ml-1.5 text-(--ui-text-quaternary)',
            children: `· ${m.api_calls ?? 0} calls`,
          }),
          cacheShare > 0
            ? jsx('span', {
                className: 'ml-1.5 text-(--ui-text-quaternary)',
                children: `· ${cacheShare}% cache`,
              })
            : null,
        ],
      }),
      jsxs('span', {
        className: 'tabular-nums shrink-0',
        children: [
          compactNumber(m.input),
          jsx('span', { className: 'text-(--ui-text-quaternary) mx-0.5', children: '/' }),
          compactNumber(m.output),
        ],
      }),
    ],
  })
}

// ── Period Section ───────────────────────────────────────────────────

function PeriodSection({ title, data, dotColor }) {
  const [expanded, setExpanded] = useState(false)
  if (!data) return null
  const models = data.by_model || []
  const shown = expanded ? models : models.slice(0, 3)
  return jsxs('div', {
    className: 'flex flex-col gap-3',
    children: [
      jsxs('div', {
        className: 'flex items-center gap-1.5 text-[0.6875rem] font-semibold uppercase tracking-wide text-(--ui-text-quaternary)',
        children: [
          dotColor ? jsx('span', { style: { width: 6, height: 6, borderRadius: '50%', background: dotColor, flexShrink: 0 } }) : null,
          title,
        ],
      }),
      jsxs('div', {
        className: 'flex flex-col gap-0.5',
        children: [
          jsx(StatRow, { label: 'Input', value: compactNumber(data.input), sub: '(含 cache)' }),
          jsx(StatRow, { label: 'Output', value: compactNumber(data.output) }),
          jsx(StatRow, { label: 'API Calls', value: compactNumber(data.api_calls || 0) }),
          jsx(StatRow, { label: 'Sessions', value: compactNumber(data.sessions || 0) }),
          ...(models.length > 0
            ? [
                jsx(Separator, { key: 'sep' }),
                ...shown.map(m => jsx(ModelRow, { m, key: m.model || 'unknown' })),
                models.length > 3
                  ? jsx(
                      'button',
                      {
                        type: 'button',
                        className:
                          'mt-0.5 self-start text-[0.6875rem] text-(--ui-accent) hover:underline',
                        onClick: () => setExpanded(v => !v),
                        children: expanded ? '收起模型' : `全部 ${models.length} 个模型`,
                      },
                      'expand'
                    )
                  : null,
              ]
            : []),
        ],
      }),
    ],
  })
}

// Pin-toggle: clicking the pinned bar unpins it, clicking another bar moves
// the pin, clicking nothing pinned pins the bar. Pure so it's testable.
function togglePin(pinned, i) {
  return pinned === i ? null : i
}

// The panel (max ~170px) is far wider than a column (~28px), so plain
// centering clips at the pane edge for the outer bars (e.g. bar 1's panel
// spilled past the left edge). Center on the bar but CLAMP the left edge
// into [0, chartWidth - TIP_W]: outer bars hug the near edge, middle bars
// truly center — every position stays fully visible.
const TIP_W = 170
const TIP_HALF = TIP_W / 2
function tipAnchor(active, n) {
  return {
    left: `clamp(0px, calc(${((active + 0.5) / n) * 100}% - ${TIP_HALF}px), calc(100% - ${TIP_W}px))`,
  }
}

// ── 7-day stacked sparkline ──────────────────────────────────────────
// Each day bar is hoverable — a floating panel shows that day's exact
// numbers — and clickable to PIN the panel (click the bar again to unpin).
// The panel is positioned/colored with INLINE styles: runtime desktop
// plugins can't rely on Tailwind classes that exist only in plugin.js
// (the app build compiles classes from src/ only; verified 2026-08-07).

const WEEKDAYS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']

// 'YYYY-MM-DD' → 'MM-DD 周X'. Built from parts so the weekday is local
// (no UTC-shift surprises).
function fmtDay(dateStr) {
  const [y, m, d] = String(dateStr || '').split('-').map(Number)
  if (!y || !m || !d) return dateStr || ''
  const wd = WEEKDAYS[new Date(y, m - 1, d).getDay()]
  return `${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')} ${wd}`
}

// Floating per-day info panel. `pointerEvents: none` — open state is driven
// entirely by the bar's mouse events, so the panel can never trap the cursor.
function DayTip({ d, pinned }) {
  const cache = d.cache_read || 0
  const share = d.input > 0 ? Math.round((cache / d.input) * 100) : 0
  const total = (d.input || 0) + (d.output || 0)
  return jsxs('div', {
    style: {
      background: 'var(--ui-bg-elevated)',
      border: '1px solid var(--ui-stroke-secondary)',
      borderRadius: 8,
      boxShadow: '0 4px 12px rgba(0, 0, 0, 0.25)',
      padding: '6px 9px',
      maxWidth: TIP_W, // matches tipAnchor's clamp math so it never clips
      fontSize: 11,
      lineHeight: 1.55,
      pointerEvents: 'none',
      userSelect: 'none',
      color: 'var(--ui-text-primary)',
    },
    children: [
      jsxs('div', {
        style: { fontWeight: 600, marginBottom: 2, display: 'flex', alignItems: 'center', gap: 5, flexWrap: 'wrap' },
        children: [
          jsx('span', { children: fmtDay(d.date) }),
          d.is_today ? jsx('span', { style: { color: 'var(--ui-accent)' }, children: '今天' }) : null,
          pinned
            ? jsx('span', { style: { color: 'var(--ui-text-quaternary)', fontWeight: 400 }, children: '已固定 · 再点取消' })
            : null,
        ],
      }),
      jsxs('div', {
        style: { display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', gap: 8 },
        children: [
          jsx('span', { style: { color: '#4da6ff' }, children: 'Input' }),
          jsx('span', { style: { fontVariantNumeric: 'tabular-nums' }, children: exactNum(d.input) }),
        ],
      }),
      cache > 0
        ? jsxs('div', {
            style: {
              display: 'flex',
              alignItems: 'baseline',
              justifyContent: 'space-between',
              gap: 8,
              color: 'var(--ui-text-quaternary)',
              fontVariantNumeric: 'tabular-nums',
            },
            children: [
              jsx('span', { children: 'Cache' }),
              jsx('span', { children: `${share}%` }),
            ],
          })
        : null,
      jsxs('div', {
        style: { display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', gap: 8 },
        children: [
          jsx('span', { style: { color: '#34d399' }, children: 'Output' }),
          jsx('span', { style: { fontVariantNumeric: 'tabular-nums' }, children: exactNum(d.output) }),
        ],
      }),
      jsxs('div', {
        style: { display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', gap: 8 },
        children: [
          jsx('span', { style: { color: '#f5a623' }, children: 'Total' }),
          jsx('span', { style: { fontVariantNumeric: 'tabular-nums' }, children: exactNum(total) }),
        ],
      }),
      jsx('div', {
        style: { color: 'var(--ui-text-quaternary)', marginTop: 3, fontVariantNumeric: 'tabular-nums' },
        children: `${d.api_calls ?? 0} calls · ${d.sessions ?? 0} sessions`,
      }),
    ],
  })
}

function Sparkline({ data }) {
  const days = data || []
  const [hovered, setHovered] = useState(null) // index of the hovered bar
  const [pinned, setPinned] = useState(null) // index of the pinned bar (null = none)
  if (days.length === 0) return null
  const maxVal = Math.max(...days.map(d => (d.input || 0) + (d.output || 0)), 1)
  const n = days.length
  const active = pinned != null ? pinned : hovered

  // Tooltip panel: absolutely positioned over the active bar's column and
  // anchored inside the chart so it never clips at the pane edge (see
  // tipAnchor).
  const tip =
    active != null && days[active]
      ? jsx('div', {
          style: { position: 'absolute', bottom: 'calc(100% + 8px)', zIndex: 30, ...tipAnchor(active, n) },
          children: jsx(DayTip, { d: days[active], pinned: pinned != null && pinned === active }),
        })
      : null

  return jsxs('div', {
    className: 'flex flex-col gap-1',
    children: [
      jsxs('div', {
        className: 'flex items-center justify-between text-[0.6875rem] font-semibold uppercase tracking-wide text-(--ui-text-quaternary)',
        children: [
          jsx('span', { children: 'LAST 7 DAYS' }),
          jsx('span', {
            className: 'text-(--ui-text-tertiary) normal-case font-normal',
            children: `peak ${compactNumber(maxVal)}`,
          }),
        ],
      }),
      jsxs('div', {
        className: 'relative flex items-end h-10',
        style: { gap: 3 }, // inline: `gap-[3px]` is not in the app build
        children: [
          ...days.map((d, i) => {
            const inH = Math.max(1, Math.round(((d.input || 0) / maxVal) * 100))
            const outH = Math.round(((d.output || 0) / maxVal) * 100)
            const isToday = !!d.is_today
            const isActive = active === i
            return jsxs(
              'div',
              {
                className: 'relative flex-1 flex flex-col justify-end rounded-[2px] overflow-hidden',
                style: {
                  height: '100%',
                  background: 'var(--ui-stroke-secondary)',
                  outline: isActive
                    ? '1.5px solid var(--ui-accent)'
                    : isToday
                      ? '1px solid var(--ui-accent)'
                      : undefined,
                  cursor: 'pointer',
                },
                onMouseEnter: () => setHovered(i),
                onMouseLeave: () => setHovered(null),
                onClick: () => setPinned(pinned === i ? null : i),
                'aria-label': `${d.date} — in ${exactNum(d.input)} (cache ${exactNum(d.cache_read || 0)}), out ${exactNum(d.output)}, ${d.api_calls ?? 0} calls`,
                children: [
                  // input bar (blue) with output cap (green)
                  jsx(
                    'div',
                    {
                      className: 'w-full',
                      style: { height: `${inH}%`, background: '#4da6ff' },
                    },
                    'in'
                  ),
                  outH > 0
                    ? jsx(
                        'div',
                        {
                          className: 'w-full',
                          style: { height: `${outH}%`, background: '#34d399' },
                        },
                        'out'
                      )
                    : null,
                ],
              },
              d.date
            )
          }),
          tip,
        ],
      }),
    ],
  })
}

// ── Main pane ────────────────────────────────────────────────────────

function UsagePane({ ctx }) {
  const activeSessionId = useValue(host.state.activeSessionId)
  const sessionId = useValue(host.state.focusedSessionId) || activeSessionId
  const liveUsage = useValue(host.state.focusedUsage)
  const busy = useValue(host.state.busy)
  // DB 行以持久 (stored) session id 记账；运行时 id 只活在网关进程里。
  // 优先 stored id，无 stored id 时回落 runtime id（草稿/旧网关兼容）。
  const storedId = useValue(host.state.focusedStoredSessionId) || ''
  const statsKey = storedId || sessionId
  const model = useValue(host.state.model)

  // 本插件 Python 后端（/api/plugins/usage/*，只读 state.db）。
  const usageQ = useQuery({
    queryKey: [ID, 'stats', statsKey],
    queryFn: () => ctx.rest(`/stats?session_id=${encodeURIComponent(statsKey)}`),
    enabled: !!statsKey,
    refetchInterval: SESSION_POLL_MS,
  })

  // Event invalidation refreshes after turns/metadata changes; a 60s fallback
  // covers manual /compress. context_breakdown is the upgrade-safe core RPC.
  const ctxQ = useQuery({
    queryKey: [ID, 'context-breakdown', sessionId],
    queryFn: () => host.request('session.context_breakdown', { session_id: sessionId }),
    enabled: !!sessionId,
    // Manual /compress has no message.complete event; this is the bounded
    // fallback. focusedUsage covers live mid-turn updates without polling.
    refetchInterval: SESSION_POLL_MS,
  })

  const dailyQ = useQuery({
    queryKey: [ID, 'daily'],
    queryFn: () => ctx.rest('/daily'),
    refetchInterval: SESSION_POLL_MS,
  })

  const weeklyQ = useQuery({
    queryKey: [ID, 'weekly'],
    queryFn: () => ctx.rest('/weekly'),
    refetchInterval: WINDOW_POLL_MS,
  })

  const monthlyQ = useQuery({
    queryKey: [ID, 'monthly'],
    queryFn: () => ctx.rest('/monthly'),
    refetchInterval: WINDOW_POLL_MS,
  })

  const historyQ = useQuery({
    queryKey: [ID, 'history'],
    queryFn: () => ctx.rest('/history?days=7'),
    refetchInterval: WINDOW_POLL_MS,
  })

  const u = usageQ.data || {}
  const cbd = ctxQ.data?.result || ctxQ.data || {}
  const daily = dailyQ.data || {}
  const weekly = weeklyQ.data || {}
  const monthly = monthlyQ.data || {}
  const history = historyQ.data || {}

  const input = u.input || 0
  const output = u.output || 0
  const cacheRead = u.cache_read || u.cache_read_tokens || 0
  const cacheWrite = u.cache_write || u.cache_write_tokens || 0
  const reasoning = u.reasoning || u.reasoning_tokens || 0
  const calls = u.calls || 0
  const total = u.total || (input + output + cacheRead + cacheWrite)
  const fromDb = !!u.from_db
  const promptTotal = u.prompt || (input + cacheRead + cacheWrite)
  const cacheHitRate = promptTotal > 0 ? Math.max(0, Math.min(100, Math.round((cacheRead / promptTotal) * 100))) : 0

  const contextState = deriveContextState(cbd, liveUsage, busy, u.model_context_max || 0)
  const ctxModel = cbd.model || u.model || model || ''
  const ctxProvider = cbd.provider || ''

  // Mark today in the history series (dates are local YYYY-MM-DD strings).
  const todayDate = daily.date || ''
  const series = (history.days || []).map(d => ({ ...d, is_today: d.date === todayDate }))

  if (!sessionId) {
    return jsx('div', {
      className: 'flex h-full items-center justify-center p-4 text-sm text-(--ui-text-quaternary)',
      children: 'No active session',
    })
  }

  return jsxs('div', {
    className: 'flex h-full flex-col gap-3 overflow-y-auto p-3 text-sm',
    children: [
      // Model badge
      ctxModel
        ? jsxs('div', {
            className: 'flex flex-col gap-0.5 text-xs text-(--ui-text-secondary)',
            children: [
              jsxs('div', {
                className: 'flex items-center gap-1.5',
                children: [
                  jsx(Codicon, { icon: 'hubot', className: 'text-(--ui-accent)' }),
                  jsx('span', {
                    className: 'truncate font-medium',
                    children: ctxModel,
                  }),
                  fromDb
                    ? jsx('span', {
                        className: 'ml-auto shrink-0 rounded px-1 py-px text-[0.5625rem] uppercase tracking-wide',
                        style: { background: 'var(--ui-stroke-secondary)', color: 'var(--ui-text-quaternary)' },
                        children: 'live',
                      })
                    : null,
                ],
              }),
              ctxProvider
                ? jsxs('div', {
                    className: 'flex items-center gap-1 pl-4',
                    children: [
                      jsx('span', {
                        className: 'shrink-0 rounded px-1 py-px text-[0.5625rem]',
                        style: { background: 'var(--ui-stroke-secondary)', color: 'var(--ui-text-quaternary)' },
                        title: `provider: ${ctxProvider}`,
                        children: ctxProvider,
                      }),
                    ],
                  })
                : null,
            ],
          })
        : null,

      // Context window bar (measured or explicitly ~estimated)
      contextState.available
        ? jsx(ContextBar, {
            used: contextState.used,
            max: contextState.max,
            estimated: contextState.estimated,
          })
        : null,

      jsx(Separator, {}),

      // Token breakdown
      jsx('div', {
        className: 'text-[0.6875rem] font-semibold uppercase tracking-wide text-(--ui-text-quaternary)',
        children: 'Tokens',
      }),
      jsxs('div', {
        className: 'flex flex-col gap-0.5',
        children: [
          // Input with cache breakdown
          jsxs('div', {
            className: 'flex items-center justify-between py-0.5',
            children: [
              jsx('span', { className: 'text-(--ui-text-tertiary) text-xs', children: 'Input' }),
              jsxs('span', {
                className: 'text-xs font-medium tabular-nums',
                style: { color: '#4da6ff' },
                title: `prompt ${exactNum(promptTotal)} = new ${exactNum(input)} + cache read ${exactNum(cacheRead)} + cache write ${exactNum(cacheWrite)}`,
                children: [
                  compactNumber(promptTotal),
                  jsx(CacheInfo, { cacheRead, cacheWrite, hitRate: cacheHitRate }),
                ],
              }),
            ],
          }),
          jsx(StatRow, { label: 'Output', value: compactNumber(output), color: '#34d399' }),

          reasoning > 0
            ? jsx(StatRow, { label: 'Reasoning', value: compactNumber(reasoning), color: '#a78bfa' })
            : null,
          jsx(StatRow, { label: 'Total', value: compactNumber(total), color: '#f5a623' }),
          jsx(StatRow, { label: 'API Calls', value: String(calls) }),
        ],
      }),

      jsx(Separator, {}),

      // 7-day trend
      jsx(Sparkline, { data: series }),

      jsx(Separator, {}),

      // Today's total usage
      jsx(PeriodSection, { title: 'TODAY', data: daily, dotColor: '#34d399' }),

      // Weekly total usage
      jsx(PeriodSection, { title: 'PAST 7 DAYS', data: weekly, dotColor: '#4da6ff' }),

      // Monthly total usage
      jsx(PeriodSection, { title: 'PAST 30 DAYS', data: monthly, dotColor: '#a78bfa' }),

      // Loading / error states
      usageQ.isLoading
        ? jsx('div', {
            className: 'text-xs text-(--ui-text-quaternary) animate-pulse',
            children: 'Loading…',
          })
        : null,
      usageQ.isError
        ? jsx('div', {
            className: 'text-xs text-(--ui-destructive, #e5484d)',
            children: 'Failed to load usage',
          })
        : null,
    ],
  })
}

// ── Status bar chip ──────────────────────────────────────────────────
// The chip mirrors the focused session's context-window occupancy and, after
// the used/max pair, its cache hit rate (cache read / whole prompt) — the
// context-fill percentage lives only in the tooltip and the popover bar. The
// popover keeps the daily/session token breakdown and adds the same
// ContextBar used by the right pane. Local current-window estimates carry
// a ~ prefix; unavailable occupancy renders CTX —, never lifetime throughput.

function UsageChip({ ctx }) {
  const activeSessionId = useValue(host.state.activeSessionId)
  const sessionId = useValue(host.state.focusedSessionId) || activeSessionId
  const liveUsage = useValue(host.state.focusedUsage)
  const busy = useValue(host.state.busy)
  // 与 pane 相同：/stats 用持久 id 查 DB（见 UsagePane 注释）。
  const storedId = useValue(host.state.focusedStoredSessionId) || ''
  const statsKey = storedId || sessionId

  const { data } = useQuery({
    queryKey: [ID, 'stats', statsKey],
    // DB-backed（本插件后端），GUI 重启后依然准确 —— 与 pane 相同数据源。
    queryFn: () => ctx.rest(`/stats?session_id=${encodeURIComponent(statsKey)}`),
    enabled: !!statsKey,
    refetchInterval: SESSION_POLL_MS,
  })

  // Same core RPC and query key as UsagePane: React Query shares/dedupes the
  // live context data, and message.complete/session.info invalidation refreshes
  // both views without another polling loop.
  const ctxQ = useQuery({
    queryKey: [ID, 'context-breakdown', sessionId],
    queryFn: () => host.request('session.context_breakdown', { session_id: sessionId }),
    enabled: !!sessionId,
    // Manual /compress has no message.complete event; this is the bounded
    // fallback. focusedUsage covers live mid-turn updates without polling.
    refetchInterval: SESSION_POLL_MS,
  })

  const dailyQ = useQuery({
    queryKey: [ID, 'daily'],
    queryFn: () => ctx.rest('/daily'),
    refetchInterval: SESSION_POLL_MS,
  })

  const weeklyQ = useQuery({
    queryKey: [ID, 'weekly'],
    queryFn: () => ctx.rest('/weekly'),
    refetchInterval: WINDOW_POLL_MS,
  })

  // 今日 web_search / web_extract 计数来自本插件后端 /web。
  const webQ = useQuery({
    queryKey: [ID, 'web'],
    queryFn: () => ctx.rest('/web?days=7'),
    refetchInterval: SESSION_POLL_MS,
  })

  // 7-day series for the popover sparkline.
  const historyQ = useQuery({
    queryKey: [ID, 'history'],
    queryFn: () => ctx.rest('/history?days=7'),
    refetchInterval: WINDOW_POLL_MS,
  })

  const u = data || {}
  const cbd = ctxQ.data?.result || ctxQ.data || {}
  const daily = dailyQ.data || {}
  const weekly = weeklyQ.data || {}
  const webToday = webQ.data?.today || {}
  const history = historyQ.data || {}

  const input = u.input || 0
  const output = u.output || 0
  const cacheRead = u.cache_read || u.cache_read_tokens || 0
  const cacheWrite = u.cache_write || u.cache_write_tokens || 0

  const promptTotal = u.prompt || (input + cacheRead + cacheWrite)
  const sessionTotal = u.total || (input + output + cacheRead + cacheWrite)
  // usage.daily has no `total` field — input already includes cache.
  const dailyTotal = (daily.input || 0) + (daily.output || 0)

  const cacheHitRate = promptTotal > 0
    ? Math.max(0, Math.min(100, Math.round((cacheRead / promptTotal) * 100)))
    : 0

  const contextState = deriveContextState(cbd, liveUsage, busy, u.model_context_max || 0)
  const hasDaily = daily && (daily.input > 0 || daily.output > 0)
  const hasPrompt = promptTotal > 0
  const estimatePrefix = contextState.estimated ? '~' : ''
  // Chip 上的百分数展示缓存命中率（不是 context 占用率）；占用率只在 tooltip 里给。
  const contextLabel = contextState.available
    ? contextState.max > 0
      ? `${estimatePrefix}${compactNumber(contextState.used)}/${compactNumber(contextState.max)}`
      : `${estimatePrefix}${compactNumber(contextState.used)}`
    : '—'
  const contextTitle = contextState.available
    ? contextState.max > 0
      ? `Current session context${contextState.estimated ? ' (estimated)' : ''}: ${estimatePrefix}${exactNum(contextState.used)} / ${exactNum(contextState.max)} (${estimatePrefix}${contextState.pct}% used)`
      : `Current session context (estimated): ${estimatePrefix}${exactNum(contextState.used)}; window limit unknown`
    : 'Current session context is unavailable'
  const chipTitle = hasPrompt
    ? `${contextTitle}; cache hit rate ${cacheHitRate}% (cache read ${exactNum(cacheRead)} of prompt ${exactNum(promptTotal)})`
    : contextTitle

  const trigger = jsxs('button', {
    type: 'button',
    className: cn(
      'inline-flex h-full items-center gap-1 px-1.5 text-[0.6875rem] transition-colors',
      'text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground',
      'tabular-nums'
    ),
    onClick: () => haptic('tap'),
    'aria-label': `Context usage — ${chipTitle}; open token breakdown`,
    title: chipTitle,
    children: [
      jsx(Codicon, { icon: 'symbol-number', className: 'text-[0.75rem]' }),
      jsx('span', {
        style: {
          color: contextState.available
            ? contextState.max > 0 ? barColor(contextState.pct) : 'var(--ui-accent)'
            : undefined,
        },
        children: `CTX ${contextLabel}`,
      }),
      hasPrompt
        ? jsxs('span', {
            className: 'text-(--ui-text-quaternary)',
            children: [
              '· ',
              jsx('span', { style: { color: hitRateColor(cacheHitRate) }, children: `${cacheHitRate}%` }),
              ' hit',
            ],
          })
        : null,
    ],
  })

  if (!sessionId && !hasDaily) return null

  return jsxs(Popover, {
    children: [
      jsx(PopoverTrigger, { asChild: true, children: trigger }),
      jsx(PopoverContent, {
        className: 'w-80 p-3 text-xs',
        side: 'top',
        align: 'end',
        children: jsxs('div', {
          className: 'flex flex-col gap-2.5',
          children: [
            jsxs('div', {
              className: 'flex items-center gap-1.5',
              children: [
                jsx(Codicon, { icon: 'symbol-number', className: 'text-(--ui-accent)' }),
                jsx('span', { className: 'font-semibold', children: 'Token Usage' }),
              ],
            }),
            contextState.available
              ? jsxs('div', {
                  className: 'flex flex-col gap-2.5',
                  children: [
                    jsx(ContextBar, {
                      used: contextState.used,
                      max: contextState.max,
                      label: '本会话 Context',
                      estimated: contextState.estimated,
                    }),
                    jsx(Separator, {}),
                  ],
                })
              : null,
            jsxs('div', {
              className: 'flex flex-col gap-0.5',
              children: [
                jsx(StatRow, { label: '今日 Input (含 cache)', value: compactNumber(daily.input || 0), color: '#4da6ff' }),
                jsx(StatRow, { label: '今日 Output', value: compactNumber(daily.output || 0), color: '#34d399' }),
                jsx(StatRow, { label: '今日 Total', value: compactNumber(dailyTotal), color: '#f5a623' }),
                jsx(StatRow, { label: '今日 Sessions', value: compactNumber(daily.sessions || 0) }),
                jsx(StatRow, { label: '今日 API Calls', value: compactNumber(daily.api_calls || 0) }),
                // Web tool counts come from usage.web (same source as the
                // web-usage plugin chip); colors match that plugin's scheme.
                jsx(StatRow, { label: '今日 Web Search', value: compactNumber(webToday.web_search || 0), color: '#4da6ff' }),
                jsx(StatRow, { label: '今日 Web Extract', value: compactNumber(webToday.web_extract || 0), color: '#34d399' }),
              ],
            }),
            jsx(Separator, {}),
            jsxs('div', {
              className: 'flex flex-col gap-0.5',
              children: [
                jsxs('div', {
                  className: 'flex items-center justify-between py-0.5',
                  children: [
                    jsx('span', { className: 'text-(--ui-text-tertiary)', children: '本会话 Input' }),
                    jsxs('span', {
                      className: 'tabular-nums font-medium',
                      style: { color: '#4da6ff' },
                      title: `prompt ${exactNum(promptTotal)} = new ${exactNum(input)} + cache read ${exactNum(cacheRead)} + cache write ${exactNum(cacheWrite)}`,
                      children: [
                        compactNumber(promptTotal),
                        jsx(CacheInfo, { cacheRead, cacheWrite, hitRate: cacheHitRate }),
                      ],
                    }),
                  ],
                }),
                jsx(StatRow, { label: '本会话 Output', value: compactNumber(output), color: '#34d399' }),
                jsx(StatRow, { label: '本会话 Total', value: compactNumber(sessionTotal), color: '#f5a623' }),
                jsx(StatRow, { label: '本会话 API Calls', value: String(u.calls || 0) }),
              ],
            }),
            jsx(Separator, {}),
            jsx('div', {
              className: 'text-[0.6875rem] text-(--ui-text-quaternary)',
              children: `近 7 天 ${compactNumber(weekly.input || 0)} in · ${compactNumber(weekly.output || 0)} out`,
            }),
            // 7-day stacked sparkline (same component the side pane uses).
            // Wrapped in a relative container so its hover/pin tooltip anchors
            // inside the popover and never clips at the popover edge.
            jsx('div', { style: { position: 'relative' }, children: jsx(Sparkline, { data: (history.days || []).map(d => ({ ...d, is_today: d.date === daily.date })) }) }),
          ],
        }),
      }),
    ],
  })
}

// ── Plugin export ────────────────────────────────────────────────────

export default {
  id: ID,
  name: 'Usage',
  register(ctx) {
    // Event-driven invalidation: refresh usage queries when a turn completes
    // or session metadata changes. host.onEvent returns disposers; we clean
    // them up on plugin unload/reload so a hot-reload doesn't leak listeners.
    const invalidate = () => queryClient.invalidateQueries({ queryKey: [ID] })
    const disposers = [
      host.onEvent('message.complete', invalidate),
      host.onEvent('session.info', invalidate),
      host.onEvent('session.reclaimed', invalidate),
    ]
    ctx.onDispose(() => disposers.forEach(d => d && d()))

    // Right-side pane
    ctx.register({
      id: 'pane',
      area: 'panes',
      title: 'Usage',
      data: { placement: 'right', width: '240px' },
      render: () => jsx(UsagePane, { ctx }),
    })

    // Status bar chip
    ctx.register({
      id: 'chip',
      area: 'statusBar.right',
      order: 110,
      render: () => jsx(UsageChip, { ctx }),
    })
  },
}
