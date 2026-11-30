import { useEffect, useState } from 'react'
import { fetchStats, type RunStats } from './stats'

/** 저장된 기록 전체 통계. 실행이 끝나거나 바뀔 때, 그리고 30초마다 다시 읽는다. */
export function useStats(enabled: boolean, refreshKey: string) {
  const [stats, setStats] = useState<RunStats | null>(null)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    if (!enabled) return
    const abort = new AbortController()
    const load = () =>
      fetchStats(abort.signal)
        .then((value) => {
          setStats(value)
          setFailed(false)
        })
        .catch(() => {
          if (!abort.signal.aborted) setFailed(true)
        })
    void load()
    const timer = setInterval(load, 30_000)
    return () => {
      abort.abort()
      clearInterval(timer)
    }
  }, [enabled, refreshKey])
  return { stats, failed }
}
