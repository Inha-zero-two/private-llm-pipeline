import { useEffect, useState } from 'react'
import { fetchStats, type RunStats } from './stats'

/** 저장된 기록 전체 통계. 실행이 끝나거나 바뀔 때, 그리고 30초마다 다시 읽는다. */
export function useStats(enabled: boolean, refreshKey: string) {
  const [stats, setStats] = useState<RunStats | null>(null)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    if (!enabled) return
    const abort = new AbortController()
    // 응답이 보낸 순서와 다르게 올 수 있으므로, 이미 반영한 요청보다 오래된 응답은 버린다.
    let sent = 0
    let applied = 0
    const load = () => {
      const id = ++sent
      return fetchStats(abort.signal)
        .then((value) => {
          if (id < applied) return
          applied = id
          setStats(value)
          setFailed(false)
        })
        .catch(() => {
          if (abort.signal.aborted || id < applied) return
          applied = id
          setFailed(true)
        })
    }
    void load()
    const timer = setInterval(load, 30_000)
    return () => {
      abort.abort()
      clearInterval(timer)
    }
  }, [enabled, refreshKey])
  return { stats, failed }
}
