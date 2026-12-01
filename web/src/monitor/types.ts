import type { ConsentRequest, Turn } from '../types'

export type MonitorTarget =
  { kind: 'remote'; chatId: string; runId: number } | { kind: 'demo'; chatId: string; id: string }

export type Query = {
  queryId: number
  round: number
  request: string
  answer: string | null
  status: 'ok' | 'failed' | 'uncertain'
  createdAt?: string
}

export type Item = { pdId: number; label: string; text: string; category: number }
export type Consent = {
  consentId: number
  items: Item[]
  result: 'answered' | 'cancelled' | null
  responseText: string | null
  decisions: { pdId: number; allow: boolean }[]
  purpose?: string
  createdAt?: string
  respondedAt?: string | null
}

export type RunDetail = {
  runId: number
  chatId: number
  userMessageId: number
  status: 'running' | 'finished'
  endReason: string | null
  notice: string | null
  errorCode: string | null
  errorStage: string | null
  startedAt: string
  endedAt: string | null
  frontierQueries: Query[]
  consents: Consent[]
}

export type MonitorEvent = {
  id: number
  type: string
  createdAt: string | null
  source: 'local' | 'external'
  text: string
  round?: number
  /** step 이벤트의 처리 위치(ErrorStage) */
  stage?: string
}

/** stage_result의 개인정보 항목 */
export type StageItem = { pdId: number; text: string; category: number }
export type StageRule = { target: string; scope: 'item' | 'category'; action: 'allow' | 'deny' }

/** API-06 stage_result: 단계가 끝날 때 남기는 산출물 */
export type StageOutput =
  | { stage: 'DETECT'; items: StageItem[] }
  | {
      stage: 'MATCH_RULES'
      settingText: string
      rules: StageRule[]
      /** rule은 적용된 규칙 번호(rules의 인덱스). 대응 규칙이 없으면 null */
      items: (StageItem & { allowed: boolean; rule: number | null })[]
    }
  | { stage: 'NEEDS'; needs: string[] }
  | {
      stage: 'JUDGE'
      enough: boolean
      need: string[]
      needConsent: boolean
      consentItems: StageItem[]
    }
  | { stage: 'GUARD'; attempt: number; passed: boolean; hits: StageItem[] }

/** 이벤트 ID와 몇 번째 판단 순회에서 나온 결과인지를 함께 보관한다 */
export type StageRecord = StageOutput & { id: number; loop: number }

export type MonitorState = {
  run: RunDetail | null
  chatTitle: string
  question: string
  step: string | null
  events: MonitorEvent[]
  /** 단계별 산출물. 이 기능 이전의 실행과 데모에는 없다 */
  outputs: StageRecord[]
  /** 연결 오류는 실행 오류와 분리한다 */
  connection: 'loading' | 'connected' | 'reconnecting' | 'finished' | 'missing'
  connectionMessage: string | null
  /** 서버 코드가 없는 브라우저 데모 오류를 임의 코드 없이 표시한다 */
  demoError?: boolean
}

export type DemoSnapshot = {
  target: Extract<MonitorTarget, { kind: 'demo' }>
  chatTitle: string
  turn: Turn
  consent: ConsentRequest | null
  startedAt: string
}
