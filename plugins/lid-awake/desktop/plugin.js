import {
  cn,
  haptic,
  host
} from '@hermes/plugin-sdk'
import { jsx } from 'react/jsx-runtime'
import { useState, useEffect } from 'react'

const ID = 'lid-awake'

function LidAwakeChip({ ctx }) {
  const [enabled, setEnabled] = useState(false)

  useEffect(() => {
    ctx.rest('/status').then(res => {
      if (res && typeof res.enabled === 'boolean') {
        setEnabled(res.enabled)
      }
    }).catch(console.error)
  }, [ctx])

  const toggle = async () => {
    haptic('tap')
    const nextState = !enabled
    setEnabled(nextState)
    try {
      await ctx.rest(`/toggle?enabled=${nextState}`)
    } catch (err) {
      console.error(err)
      // 撤销本次操作：不依赖闭包里的 enabled（快速连点时会拿到过期值）
      setEnabled(!nextState)
      host.notify({
        kind: 'error',
        title: 'Lid Awake',
        message: '切换失败 — 后端 /toggle 不可达（检查 plugins.enabled 与 gateway 重启）'
      })
    }
  }

  return jsx('button', {
    type: 'button',
    className: cn(
      'inline-flex h-full items-center justify-center px-1.5 transition-colors',
      'hover:bg-(--chrome-action-hover)'
    ),
    style: { fontSize: '13px', lineHeight: 1 },
    title: enabled ? 'Lid Awake: ON (Prevent Sleep)' : 'Lid Awake: OFF (Normal Sleep)',
    onClick: toggle,
    children: enabled ? '☕' : '💤'
  })
}

export default {
  id: ID,
  name: 'Lid Awake',
  register(ctx) {
    ctx.register({
      id: 'chip',
      area: 'statusBar.right',
      order: 110, // 放在 system-monitor 旁边
      render: () => jsx(LidAwakeChip, { ctx })
    })
  }
}
