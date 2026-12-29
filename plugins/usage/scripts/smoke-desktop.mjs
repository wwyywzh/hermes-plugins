#!/usr/bin/env node
/** SSR smoke test for the usage plugin's desktop half (unified package):
 *  rewrites bare specifiers like runtime-loader.ts, stubs @hermes/plugin-sdk,
 *  registers the real plugin, SSR-renders chip popover + right pane with
 *  per-queryKey mock/empty payloads, and asserts rendered markup/data doors.
 *  This is intentionally NOT described as a DOM-interaction test.
 *
 *  Token stats come from ctx.rest; context-breakdown flows through host.request.
 */
import { readFileSync, writeFileSync, mkdtempSync } from 'node:fs'
import { tmpdir, homedir } from 'node:os'
import { join, dirname } from 'node:path'
import { pathToFileURL } from 'node:url'
import { createRequire } from 'node:module'
import assert from 'node:assert'

const APP = process.env.HERMES_DESKTOP_APP
  || join(process.env.HERMES_HOME || join(homedir(), '.hermes'), 'hermes-agent', 'apps', 'desktop')
const PLUGIN = join(dirname(new URL(import.meta.url).pathname), '..', 'desktop', 'plugin.js')
const require = createRequire(join(APP, 'noop.js'))
const jsxRuntime = require.resolve('react/jsx-runtime')
const reactPath = require.resolve('react')
const { renderToStaticMarkup } = require('react-dom/server')
const React = require('react')

const MOCK = {
  stats: {
    input: 1000, output: 500, cache_read: 200, cache_write: 100,
    reasoning: 0, calls: 12, prompt: 1300, total: 1800, from_db: true,
    by_model: [{ model: 'm-a', input: 700, output: 300, api_calls: 8 }],
  },
  daily: {
    date: '2026-08-22', input: 1500, output: 600, cache_read: 300,
    sessions: 3, api_calls: 20, prompt: 1500, by_model: [],
  },
  weekly: { input: 9000, output: 4000, sessions: 21, api_calls: 150, by_model: [] },
  monthly: { input: 30000, output: 12000, sessions: 60, api_calls: 400, by_model: [] },
  web: {
    today: { web_search: 42, web_extract: 7, exa_fetch: 0, exa_search: 0, total: 49 },
    week: {}, month: {}, days: [],
  },
  'context-breakdown': {
    result: { context_used: 500, context_max: 10000, model: 'deepseek-v4-flash-free', provider: 'opencode-zen' },
  },
  history: {
    days: [
      { date: '2026-08-16', input: 800, output: 300, cache_read: 100, api_calls: 9, sessions: 2 },
      { date: '2026-08-17', input: 1200, output: 400, cache_read: 200, api_calls: 11, sessions: 3 },
      { date: '2026-08-18', input: 900, output: 250, cache_read: 150, api_calls: 8, sessions: 2 },
      { date: '2026-08-19', input: 1500, output: 500, cache_read: 300, api_calls: 13, sessions: 3 },
      { date: '2026-08-20', input: 700, output: 200, cache_read: 100, api_calls: 6, sessions: 1 },
      { date: '2026-08-21', input: 1100, output: 350, cache_read: 220, api_calls: 10, sessions: 2 },
      { date: '2026-08-22', input: 1500, output: 600, cache_read: 300, api_calls: 20, sessions: 3 },
    ],
  },
}
const EMPTY = {}

const restCalls = []
const rpcCalls = []
const rpcSessionIds = []
const events = []
const queryOptions = []

const sdkStub = `
import React from ${JSON.stringify(pathToFileURL(reactPath).href)}
export const cn = (...a) => a.filter(Boolean).join(' ')
export const haptic = () => {}
export const host = {
  request: async (method, params) => {
    globalThis.__RPC__.push(method)
    globalThis.__RPC_SESSION_IDS__.push(params.session_id)
    return { result: {} }
  },
  onEvent: (type) => { globalThis.__EVENTS__.push(type); return () => {} },
  state: {
    focusedStoredSessionId: 'atom-focused-stored',
    focusedSessionId: 'atom-focused-runtime',
    activeSessionId: 'atom-active-runtime',
    focusedUsage: 'atom-focused-usage',
    busy: 'atom-focused-busy',
    model: 'atom-model',
  },
}
export const useValue = (atom) => {
  if (atom === host.state.focusedStoredSessionId) return '20260822_084652_2314f2'
  if (atom === host.state.focusedSessionId) return globalThis.__FOCUSED_SESSION_ID__ ?? 'runtime-focused'
  if (atom === host.state.activeSessionId) return 'runtime-primary'
  if (atom === host.state.focusedUsage) return globalThis.__FOCUSED_USAGE__ ?? null
  if (atom === host.state.busy) return globalThis.__BUSY__ === true
  return null
}
export const useQuery = (opts) => {
  globalThis.__QUERY_OPTIONS__.push(opts)
  const m = globalThis.__USAGE_MOCK__ ?? {}
  const d = m[opts.queryKey[1]]
  if (d && typeof opts.queryFn === 'function') {
    try {
      const p = opts.queryFn()
      if (p && typeof p.catch === 'function') p.catch(() => {})
    } catch {}
  }
  return d
    ? { data: d, isLoading: false, isError: false, isFetching: false }
    : { data: undefined, isLoading: true, isError: false, isFetching: false }
}
export const queryClient = { invalidateQueries: () => {} }
export const compactNumber = n => String(n)
export const Separator = () => React.createElement('div', { 'data-test': 'separator' })
export const Codicon = ({ icon, className, style }) => React.createElement('span', { className: 'codicon codicon-' + icon, style })
export const Popover = ({ children }) => React.createElement(React.Fragment, null, children)
export const PopoverContent = ({ children, className }) => React.createElement('div', { 'data-test': 'popover-content', className }, children)
export const PopoverTrigger = ({ children }) => React.createElement(React.Fragment, null, children)
`

const reactShim = `
import React from ${JSON.stringify(pathToFileURL(reactPath).href)}
export const useState = React.useState
`

const tmp = mkdtempSync(join(tmpdir(), 'usage-smoke-'))
const stubPath = join(tmp, 'sdk-stub.mjs')
writeFileSync(stubPath, sdkStub)
const shimPath = join(tmp, 'react-shim.mjs')
writeFileSync(shimPath, reactShim)
const src = readFileSync(PLUGIN, 'utf8')
const rewritten = src
  .replaceAll("from '@hermes/plugin-sdk'", `from ${JSON.stringify(pathToFileURL(stubPath).href)}`)
  .replaceAll("from 'react/jsx-runtime'", `from ${JSON.stringify(pathToFileURL(jsxRuntime).href)}`)
  .replaceAll("from 'react'", `from ${JSON.stringify(pathToFileURL(shimPath).href)}`)
const modPath = join(tmp, 'plugin.mjs')
writeFileSync(modPath, rewritten)
globalThis.__RPC__ = rpcCalls
globalThis.__RPC_SESSION_IDS__ = rpcSessionIds
globalThis.__EVENTS__ = events
globalThis.__QUERY_OPTIONS__ = queryOptions
globalThis.__USAGE_MOCK__ = MOCK
const mod = await import(pathToFileURL(modPath).href)
const plugin = mod.default

function makeCtx() {
  return {
    register(s) { registered.push(s) },
    onDispose() {},
    rest: async (path) => {
      restCalls.push(path)
      const key = path.replace(/^\//, '').split('?')[0]
      return MOCK[key] ?? {}
    },
  }
}

// ── registration surface + freshness hooks ────────────────────────────
const registered = []
plugin.register(makeCtx())
assert.equal(plugin.id, 'usage')
assert.equal(plugin.name, 'Usage')
assert.equal(registered.length, 2)
const chipSpec = registered.find(s => s.id === 'chip')
const paneSpec = registered.find(s => s.id === 'pane')
assert.equal(chipSpec.area, 'statusBar.right')
assert.equal(chipSpec.order, 110)
assert.equal(paneSpec.area, 'panes')
assert.ok(events.includes('message.complete'))
assert.ok(events.includes('session.info'))
assert.ok(events.includes('session.reclaimed'), 'reclaim invalidates stale context')
console.log('PASS register(): pane + chip + turn/info/reclaim invalidation')

// ── data doors + measured context render ──────────────────────────────
restCalls.length = 0
rpcCalls.length = 0
rpcSessionIds.length = 0
queryOptions.length = 0
const htmlPane = renderToStaticMarkup(paneSpec.render())
const htmlChip = renderToStaticMarkup(chipSpec.render())

const restKeys = restCalls.map(p => p.split('?')[0]).sort()
assert.deepEqual([...new Set(restKeys)],
  ['/daily', '/history', '/monthly', '/stats', '/weekly', '/web'].sort(),
  'REST doors hit exactly the six backend routes')
assert.ok(restCalls.some(p => p.startsWith('/stats?session_id=20260822_084652_2314f2')),
  'stats queries the STORED focused session id')
assert.ok(!restCalls.some(p => p.includes('runtime-focused') || p.includes('runtime-primary')),
  'runtime ids never leak into /stats')
assert.ok(restCalls.includes('/history?days=7'))
assert.ok(restCalls.includes('/web?days=7'))
assert.deepEqual(rpcCalls, ['session.context_breakdown', 'session.context_breakdown'])
assert.deepEqual(rpcSessionIds, ['runtime-focused', 'runtime-focused'],
  'pane and chip both query the FOCUSED runtime, not the primary-only runtime')
const contextQueries = queryOptions.filter(q => q.queryKey[1] === 'context-breakdown')
assert.equal(contextQueries.length, 2)
assert.ok(contextQueries.every(q => q.refetchInterval === 60000),
  'manual compression has a bounded 60s refetch fallback')
console.log('PASS data doors: focused runtime + six REST routes + compression fallback')

assert.ok(htmlPane.includes('deepseek-v4-flash-free'))
assert.ok(htmlPane.includes('500 / 10000'))
assert.ok(htmlPane.includes('5% used'))
assert.ok(htmlPane.includes('Tokens'))
assert.ok(htmlPane.includes('TODAY'))
assert.ok(htmlPane.includes('PAST 7 DAYS'))
assert.ok(htmlPane.includes('PAST 30 DAYS'))
assert.ok(htmlPane.includes('LAST 7 DAYS'))
assert.ok(htmlPane.includes('>1300<'))
assert.ok(htmlPane.includes('>1800<'))
assert.ok(htmlChip.includes('w-80'))
assert.ok(htmlChip.includes('今日 Input (含 cache)'))
assert.ok(htmlChip.includes('今日 Output'))
assert.ok(htmlChip.includes('今日 Total'))
assert.ok(htmlChip.includes('>2100<'))
assert.ok(htmlChip.includes('今日 Web Search'))
assert.ok(htmlChip.includes('>42<'))
assert.ok(htmlChip.includes('今日 Web Extract'))
assert.ok(htmlChip.includes('>7<'))
assert.ok(htmlChip.includes('LAST 7 DAYS'))
assert.ok(htmlChip.includes('本会话 Input'))
assert.ok(htmlChip.includes('CTX 500/10000'))
// Chip 的百分数必须是缓存命中率（read 200 / prompt 1300 = 15%），不再显示 context 占用率。
assert.ok(htmlChip.includes('>15%</span> hit'), 'chip percent is the cache hit rate')
assert.ok(!htmlChip.includes('CTX 500/10000 · '), 'context occupancy percent left the chip')
assert.ok(htmlChip.includes('cache hit rate 15%'), 'tooltip still explains the chip number')
assert.ok(htmlChip.includes('本会话 Context'))
assert.ok(htmlChip.includes('500 / 10000'))
assert.ok(htmlChip.includes('5% used'))
assert.ok(htmlChip.includes('近 7 天 9000 in'))
console.log('PASS SSR measured: pane + chip + popover retain all token sections')

// ── busy mid-turn: focusedUsage wins without another RPC ───────────────
globalThis.__BUSY__ = true
globalThis.__FOCUSED_USAGE__ = { context_used: 2000, context_max: 10000, context_estimated: false }
const htmlPaneLive = renderToStaticMarkup(paneSpec.render())
const htmlChipLive = renderToStaticMarkup(chipSpec.render())
assert.ok(htmlChipLive.includes('CTX 2000/10000'))
assert.ok(htmlPaneLive.includes('2000 / 10000'))
assert.ok(htmlPaneLive.includes('20% used'))
globalThis.__BUSY__ = false
globalThis.__FOCUSED_USAGE__ = null
console.log('PASS SSR busy: streamed focusedUsage drives pane + chip')

// ── estimated current window: ~ prefix and a valid percentage ─────────
globalThis.__USAGE_MOCK__ = {
  ...MOCK,
  'context-breakdown': {
    result: { context_used: 0, context_max: 10000, estimated_total: 1800 },
  },
}
const htmlPaneEstimated = renderToStaticMarkup(paneSpec.render())
const htmlChipEstimated = renderToStaticMarkup(chipSpec.render())
assert.ok(htmlChipEstimated.includes('CTX ~1800/10000'))
assert.ok(htmlChipEstimated.includes('~1800 / 10000'))
assert.ok(htmlChipEstimated.includes('~18% used'))
assert.ok(htmlPaneEstimated.includes('~1800 / 10000'))
assert.ok(htmlPaneEstimated.includes('~18% used'))
assert.ok(!htmlChipEstimated.includes('累计'))
console.log('PASS SSR estimated: current-window estimate is ~18%, never lifetime 累计')

// ── estimate drift: clamp to one model window like Hermes core ────────
globalThis.__USAGE_MOCK__ = {
  ...MOCK,
  'context-breakdown': {
    result: { context_used: 0, context_max: 10000, estimated_total: 20000 },
  },
}
const htmlChipClamped = renderToStaticMarkup(chipSpec.render())
assert.ok(htmlChipClamped.includes('CTX ~10000/10000'))
console.log('PASS SSR estimate drift: occupancy clamps to context_max')

// ── unavailable: lifetime /stats total is never a context fallback ────
globalThis.__USAGE_MOCK__ = {
  ...MOCK,
  'context-breakdown': {
    result: { context_used: 0, context_max: 10000, estimated_total: 0 },
  },
}
const htmlPaneUnavailable = renderToStaticMarkup(paneSpec.render())
const htmlChipUnavailable = renderToStaticMarkup(chipSpec.render())
assert.ok(htmlChipUnavailable.includes('CTX —'))
assert.ok(!htmlChipUnavailable.includes('本会话 Context'))
assert.ok(!htmlChipUnavailable.includes('CTX 1800/10000'))
assert.ok(!htmlPaneUnavailable.includes('1800 / 10000'))
console.log('PASS SSR unavailable: session lifetime total cannot masquerade as context')

// ── restart/reap with model window fallback from /stats ────────────────
globalThis.__USAGE_MOCK__ = {
  ...MOCK,
  stats: { ...MOCK.stats, model: 'openrouter/google/gemini-4-hydrogen', model_context_max: 20000 },
  'context-breakdown': {
    result: { context_used: 0, context_max: 0, estimated_total: 1800 },
  },
}
const htmlPaneModelFallback = renderToStaticMarkup(paneSpec.render())
const htmlChipModelFallback = renderToStaticMarkup(chipSpec.render())
assert.ok(htmlChipModelFallback.includes('CTX ~1800/20000'))
assert.ok(htmlChipModelFallback.includes('~1800 / 20000'))
assert.ok(htmlChipModelFallback.includes('~9% used'))
assert.ok(htmlPaneModelFallback.includes('~1800 / 20000'))
assert.ok(htmlPaneModelFallback.includes('~9% used'))
console.log('PASS SSR restart/reap + model fallback: /stats model_context_max supplies window')

// ── restart/reap when even model window is unknown (e.g. uncached alias) ──
// Exact core contract: agentless breakdowns can have estimated_total > 0,
// context_used = 0 and context_max = 0. The estimate is current-window data.
globalThis.__USAGE_MOCK__ = {
  ...MOCK,
  stats: { ...MOCK.stats, model_context_max: 0 },
  'context-breakdown': {
    result: { context_used: 0, context_max: 0, estimated_total: 1800 },
  },
}
const htmlPaneNoCapacity = renderToStaticMarkup(paneSpec.render())
const htmlChipNoCapacity = renderToStaticMarkup(chipSpec.render())
assert.ok(htmlChipNoCapacity.includes('CTX ~1800'))
assert.ok(htmlChipNoCapacity.includes('本会话 Context'))
assert.ok(htmlChipNoCapacity.includes('窗口上限未知'))
assert.ok(!htmlChipNoCapacity.includes('1800 / 0'))
assert.ok(!htmlChipNoCapacity.includes('% used'))
assert.ok(htmlPaneNoCapacity.includes('~1800'))
assert.ok(htmlPaneNoCapacity.includes('窗口上限未知'))
console.log('PASS SSR restart/reap: ~estimate remains visible with unknown capacity')

// Once streamed usage supplies a known window, upgrade estimate-only display.
globalThis.__FOCUSED_USAGE__ = { context_used: 2000, context_max: 10000, context_estimated: false }
const htmlChipRecovered = renderToStaticMarkup(chipSpec.render())
assert.ok(htmlChipRecovered.includes('CTX 2000/10000'))
assert.ok(!htmlChipRecovered.includes('CTX ~1800'))
globalThis.__FOCUSED_USAGE__ = null
console.log('PASS SSR recovery: known-window reading replaces estimate-only display')

// ── empty state: zeros and no crash ───────────────────────────────────
globalThis.__USAGE_MOCK__ = EMPTY
const htmlChipEmpty = renderToStaticMarkup(chipSpec.render())
assert.ok(htmlChipEmpty.includes('今日 Web Search'))
assert.ok(htmlChipEmpty.includes('>0<'))
assert.ok(htmlChipEmpty.includes('CTX —'))
console.log('PASS SSR empty: zeros + CTX —, no crash')

console.log('\nALL SSR SMOKE TESTS PASS ✔')