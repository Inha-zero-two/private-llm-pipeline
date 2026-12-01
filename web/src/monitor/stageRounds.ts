import type { StageRecord } from './types.ts'

type Guard = Extract<StageRecord, { stage: 'GUARD' }>

/** 요청문 하나에 대한 누출 검사 묶음. 통과하면 그 요청문이 외부 질의 n회차로 나간다. */
export type GuardRound = {
  /** 이 요청문을 쓴 판단 순회 번호 */
  loop: number
  /** 통과해 전송된 외부 질의 회차. 아직 통과하지 못했으면 null */
  round: number | null
  checks: Guard[]
}

/**
 * 누출 검사 기록을 요청문(판단 순회)별로 묶는다.
 * 서버는 판단마다 요청문을 한 번 쓰고, 통과할 때까지 다시 쓰며 검사한다(차수 1, 2, ...).
 */
export function guardRounds(outputs: StageRecord[]): GuardRound[] {
  const rounds: GuardRound[] = []
  let sent = 0
  for (const out of outputs) {
    if (out.stage !== 'GUARD') continue
    const last = rounds.at(-1)
    // 한 순회에서 요청문은 하나이고, 통과하면 외부로 나가 다음 판단으로 넘어간다
    if (last && last.loop === out.loop && last.round === null) last.checks.push(out)
    else rounds.push({ loop: out.loop, round: null, checks: [out] })
    const current = rounds.at(-1)!
    if (out.passed && current.round === null) current.round = ++sent
  }
  return rounds
}

/** 판단 순회마다 그 판단 전까지 외부로 보낸 질의 수. 0이면 외부 질의 전의 판단이다. */
export function answeredBefore(rounds: GuardRound[], loop: number): number {
  return rounds.filter((r) => r.round !== null && r.loop < loop).length
}
