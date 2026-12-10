// 화면에서 쓰는 자료형

import type { Rating } from './feedback/types'

/** 0: 식별정보, 1: 민감정보, 2: 속성정보, 3: 기타 (추가 보호 규칙) */
export type PDCategory = 0 | 1 | 2 | 3

export const CATEGORY_LABEL: Record<PDCategory, string> = {
  0: '식별정보',
  1: '민감정보',
  2: '속성정보',
  3: '기타',
}

export type ConsentItem = {
  id: number
  /** 정보 종류. 예: 나이 */
  label: string
  /** 질문에 나온 값. 예: 27살 */
  text: string
  category: PDCategory
}

/** 동의 문구·예시에 쓸 항목 표시 이름. label이 단순 종류명('속성정보' 등)이면 실제 원문(text)을 쓴다. */
export function consentItemName(item: ConsentItem): string {
  const label = item.label.trim()
  if (label && label !== CATEGORY_LABEL[item.category]) return label
  return item.text.trim() || label
}

/** 추가 개인정보 공개 요청 */
export type ConsentRequest = {
  /** 서버의 동의 요청 ID (데모에는 없음) */
  consentId?: number
  items: ConsentItem[]
  purpose: string
  benefit: string
  risk: string
}

export type ConsentDecision = { item: ConsentItem; allow: boolean }

/** 동의 요청에 대한 응답. 사용자는 자연어로 답하고, 로컬 모델이 항목별 허용 여부로 해석한다 */
export type ConsentRecord =
  | { kind: 'answered'; answer: string; decisions: ConsentDecision[] }
  | { kind: 'cancelled'; items: ConsentItem[] }

export type FrontierQuery = {
  round: number
  request: string
  answer: string
}

export type Notice = { kind: 'limited' | 'stopped' | 'error'; text: string }

/** 파이프라인이 답하는 데 걸린 시간 */
export type Elapsed = {
  ms: number
  /** 동의를 기다린 시간을 뺐는지 */
  consentExcluded: boolean
}

/** 질문 하나와 그에 대한 답변 */
export type Turn = {
  id: string
  /** 서버의 실행 ID. 질문을 보낸 뒤 채워진다 (데모에는 없음) */
  runId?: number
  question: string
  running: boolean
  /** 진행 중인 단계 이름 */
  step: string | null
  frontier: FrontierQuery[]
  consents: ConsentRecord[]
  answer: string
  notice: Notice | null
  /** 서버가 확정한 종료 사유. 실행 중·오류·데모에서는 null */
  endReason: string | null
  errorCode: string | null
  errorStage: string | null
  /** 실행이 끝난 뒤 채워진다. 시각이 없는 과거 기록과 데모에는 없다 */
  elapsed?: Elapsed | null
  /** 사용자가 남긴 👍/👎. 데모에는 없다 */
  rating?: Rating | null
}

export type Chat = {
  id: string
  title: string
  turns: Turn[]
}

export type Rule = {
  target: string
  scope: 'item' | 'category'
  action: 'allow' | 'deny'
}

/** 개인정보 공개 허용 설정 */
export type PrivacySetting = {
  text: string
  rules: Rule[]
}
