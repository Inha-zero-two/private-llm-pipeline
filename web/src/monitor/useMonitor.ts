import { useEffect, useState } from 'react'
import { readDemo, readTarget, subscribeMonitor, targetFromUrl } from './bridge'
import { followMonitor } from './client'
import { demoState } from './demo'
import { emptyMonitor } from './model'
import type { MonitorState, MonitorTarget } from './types'

/**
 * 기존 화면이 전달한 실행을 따라간다.
 * 모니터 창은 주소에 실행 ID를 남겨 새로고침해도 같은 실행을 연다. 발표 화면처럼
 * 채팅 화면 안에 붙일 때는 주소를 바꾸지 않는다(`syncUrl: false`).
 */
export function useMonitor({ syncUrl = true }: { syncUrl?: boolean } = {}) {
  const [target, setTarget] = useState<MonitorTarget | null>(null)
  const [state, setState] = useState<MonitorState>(emptyMonitor)
  useEffect(() => {
    let key = ''
    let stop: (() => void) | undefined
    let live = true
    let initialUrl = syncUrl ? targetFromUrl() : null
    const sync = () => {
      const next = readTarget() ?? initialUrl
      initialUrl = null
      const nextKey = JSON.stringify(next)
      if (nextKey !== key) {
        stop?.()
        key = nextKey
        setTarget(next)
        setState(emptyMonitor())
        const url = new URL('/monitor', location.origin)
        if (next?.kind === 'remote') {
          url.searchParams.set('chatId', next.chatId)
          url.searchParams.set('runId', String(next.runId))
          stop = followMonitor(next, (value) => {
            if (live && key === nextKey) setState(value)
          })
        }
        if (syncUrl) history.replaceState(null, '', url)
      }
      if (next?.kind === 'demo') {
        const snapshot = readDemo()
        if (snapshot?.target.id === next.id) setState((previous) => demoState(previous, snapshot))
      }
    }
    const unsubscribe = subscribeMonitor(sync)
    sync()
    return () => {
      live = false
      stop?.()
      unsubscribe()
    }
  }, [syncUrl])
  return { target, state }
}
