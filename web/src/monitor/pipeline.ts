import type { MonitorEvent, RunDetail } from './types.ts'

/** 서버 run_pipeline의 단계 순서. 4~8은 정보가 충분해질 때까지 반복한다. */
export const STAGES = [
  { id: 'DETECT', label: '개인정보 검출', group: 'prepare' },
  { id: 'MATCH_RULES', label: '허용 설정 적용', group: 'prepare' },
  { id: 'NEEDS', label: '필요한 정보 정리', group: 'prepare' },
  { id: 'JUDGE', label: '답변 가능 여부 판단', group: 'loop' },
  { id: 'CONSENT', label: '공개 동의', group: 'loop' },
  { id: 'WRITE', label: '도움 요청문 작성', group: 'loop' },
  { id: 'GUARD', label: '누출 검사', group: 'loop' },
  { id: 'FRONTIER', label: '외부 모델 질의', group: 'loop' },
  { id: 'ANSWER', label: '최종 답변 생성', group: 'finish' },
] as const

export type StageId = (typeof STAGES)[number]['id']
export type StageState = 'idle' | 'active' | 'waiting' | 'done' | 'error' | 'stopped'
export type StageView = {
  id: StageId
  state: StageState
  visits: number
  /** 이 단계에 머문 시간 합. 시각이 없는 기록이 섞이면 null */
  ms: number | null
  /** 진행 중인 단계의 진입 시각 */
  enteredAt: string | null
}
export type PipelineView = {
  stages: Record<StageId, StageView>
  current: StageId | null
  /** 판단을 시작한 횟수 = 정보 수집 반복 회차 */
  loops: number
  /** 재작성 뒤 다시 누출 검사한 횟수 */
  rechecks: number
}

const IDS = new Set<string>(STAGES.map((s) => s.id))

/** 오류 단계 중 그림에 없는 세부 단계를 가까운 노드로 모은다. */
const ALIASES: Record<string, StageId> = {
  REWRITE: 'WRITE',
  INTERPRET_CONSENT: 'CONSENT',
}

/** stage가 없는 과거 기록·데모는 서버와 같은 단계 문구로 찾는다. */
const LABELS: [string, StageId][] = [
  ['개인정보 검출', 'DETECT'],
  ['허용 설정', 'MATCH_RULES'],
  ['필요한 정보', 'NEEDS'],
  ['답변 가능 여부', 'JUDGE'],
  ['공개 동의', 'CONSENT'],
  ['요청문 작성', 'WRITE'],
  ['누출 검사', 'GUARD'],
  ['외부 모델에 묻는', 'FRONTIER'],
  ['최종 답변', 'ANSWER'],
]

export function stageOf(stage: unknown, label?: string): StageId | null {
  if (typeof stage === 'string') {
    if (IDS.has(stage)) return stage as StageId
    if (ALIASES[stage]) return ALIASES[stage]
  }
  if (label) for (const [text, id] of LABELS) if (label.includes(text)) return id
  return null
}

export function buildPipeline(
  events: MonitorEvent[],
  run: RunDetail | null,
  pendingConsent: boolean,
  /** 서버 오류 코드가 없는 데모 오류도 실패로 표시한다 */
  failed = !!run?.errorCode,
): PipelineView {
  const stages = Object.fromEntries(
    STAGES.map((s) => [s.id, { id: s.id, state: 'idle', visits: 0, ms: 0, enteredAt: null }]),
  ) as Record<StageId, StageView>
  let current: StageId | null = null
  let enteredAt: string | null = null
  // 요청문 하나(WRITE 한 번)에 대한 누출 검사 횟수. 첫 검사 뒤의 검사만 재검사다.
  let guardsThisWrite = 0
  let rechecks = 0
  const guard = () => {
    guardsThisWrite += 1
    if (guardsThisWrite > 1) rechecks += 1
  }
  const leave = (at: string | null) => {
    if (!current) return
    const node = stages[current]
    const ms = Date.parse(at ?? '') - Date.parse(enteredAt ?? '')
    node.ms = node.ms === null || !Number.isFinite(ms) ? null : node.ms + Math.max(0, ms)
    node.state = 'done'
    node.enteredAt = null
  }
  for (const event of events) {
    if (event.type === 'done' || event.type === 'error') {
      leave(event.createdAt)
      break
    }
    if (event.type !== 'step') continue
    const id = stageOf(event.stage, event.text)
    // 그림에 없는 단계(데모의 연결 확인·메모 정리 등)는 직전 단계에 머문 것으로 본다.
    if (!id) continue
    // 재작성 뒤 누출 검사처럼 같은 단계가 다시 오면 머문 시간은 잇고 횟수만 센다.
    if (id === current) {
      stages[id].visits += 1
      if (id === 'GUARD') guard()
      continue
    }
    leave(event.createdAt)
    current = id
    enteredAt = event.createdAt
    const node = stages[id]
    node.visits += 1
    node.state = 'active'
    node.enteredAt = event.createdAt
    if (id === 'WRITE') guardsThisWrite = 0
    if (id === 'GUARD') guard()
  }

  const finished = run?.status === 'finished'
  if (finished) {
    // 종료 이벤트를 받지 못한 채 마지막 단계가 열려 있으면 종료 시각으로 닫는다.
    // 종료 시각도 없으면 머문 시간을 알 수 없다(—).
    if (current && stages[current].state === 'active') leave(run?.endedAt ?? null)
    const at = failed ? (stageOf(run?.errorStage) ?? current) : current
    if (at && (failed || run?.endReason === 'stopped')) {
      const node = stages[at]
      node.state = failed ? 'error' : 'stopped'
      if (!node.visits) node.visits = 1
    }
    current = at ?? null
  } else if (current && current === 'CONSENT' && pendingConsent) {
    stages.CONSENT.state = 'waiting'
  }
  return { stages, current, loops: stages.JUDGE.visits, rechecks }
}

/** 진행 중 단계는 진입 시각부터 지금까지를 더한다. 진입 시각을 모르면 알 수 없다(—). */
export function stageElapsed(node: StageView, now: number): number | null {
  if (node.ms === null) return null
  if (node.state !== 'active' && node.state !== 'waiting') return node.ms
  const since = now - Date.parse(node.enteredAt ?? '')
  return Number.isFinite(since) ? node.ms + Math.max(0, since) : null
}

export function formatMs(ms: number | null): string {
  if (ms === null) return '—'
  const s = ms / 1000
  if (s < 60) return `${s.toFixed(1)}s`
  return `${Math.floor(s / 60)}m ${String(Math.floor(s % 60)).padStart(2, '0')}s`
}
