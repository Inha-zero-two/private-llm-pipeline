import type { StageId } from './pipeline.ts'

/** API-12 실행 기록 통계 */
export type RunStats = {
  /** 실행 기록이 있는 채팅 수 */
  chats: number
  /** 질문 하나가 실행 하나다 */
  runs: number
  running: number
  avgRunMs: number | null
  frontierQueries: number
  frontierOk: number
  spentCost: number
  regenerations: number
  privacy: {
    detected: number
    releasedByConsent: number
    releasedBySetting: number
    keptLocal: number
  }
  consent: {
    requests: number
    answered: number
    cancelled: number
    avgResponseMs: number | null
    categories: { category: number; label: string; allowed: number; total: number }[]
  }
  outcomes: { reason: string; count: number }[]
  stages: { stage: StageId; avgMs: number | null; runs: number }[]
  quality: {
    ratingUp: number
    ratingDown: number
    downReasons: { reason: string; count: number }[]
  }
}

export async function fetchStats(signal?: AbortSignal): Promise<RunStats> {
  const res = await fetch('/api/stats', { signal })
  if (!res.ok) throw new Error(`통계 조회 실패 (${res.status})`)
  return res.json() as Promise<RunStats>
}

/** 종료 사유 막대: 많은 순으로 4개까지 보이고 나머지는 기타로 묶는다. */
export function foldOutcomes(
  outcomes: RunStats['outcomes'],
  keep = 4,
): { reason: string; count: number }[] {
  const sorted = [...outcomes].sort((a, b) => b.count - a.count)
  if (sorted.length <= keep) return sorted
  const head = sorted.slice(0, keep - 1)
  const rest = sorted.slice(keep - 1).reduce((sum, o) => sum + o.count, 0)
  return [...head, { reason: 'other', count: rest }]
}

export function percent(part: number, whole: number): number {
  return whole > 0 ? Math.round((part / whole) * 100) : 0
}

export function formatCost(usd: number): string {
  if (usd === 0) return '$0'
  return usd < 1 ? `$${usd.toFixed(4)}` : `$${usd.toFixed(2)}`
}
