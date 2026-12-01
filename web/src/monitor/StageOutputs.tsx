import type { ReactNode } from 'react'
import { CATEGORY_LABEL, type PDCategory } from '../types'
import type { StageId } from './pipeline'
import { answeredBefore, guardRounds, type GuardRound } from './stageRounds'
import type { Consent, StageItem, StageRecord, StageRule } from './types'
import styles from './Monitor.module.css'

type Of<S extends StageRecord['stage']> = Extract<StageRecord, { stage: S }>

function Item({ item }: { item: StageItem }) {
  return (
    <span className={styles.pd}>
      <i data-category={item.category}>{CATEGORY_LABEL[item.category as PDCategory] ?? '기타'}</i>
      {item.text}
    </span>
  )
}

function Items({ items, empty }: { items: StageItem[]; empty: string }) {
  if (!items.length) return <p className={styles.outEmpty}>{empty}</p>
  return (
    <ul className={styles.pdList}>
      {items.map((item) => (
        <li key={item.pdId}>
          <Item item={item} />
        </li>
      ))}
    </ul>
  )
}

function ruleLabel(rule: StageRule | undefined): string {
  if (!rule) return '규칙 정보 없음'
  const scope = rule.scope === 'category' ? ' (분류 전체)' : ''
  return `“${rule.target}”${scope} ${rule.action === 'allow' ? '허용' : '금지'}`
}

function Detect({ out }: { out: Of<'DETECT'> }) {
  return <Items items={out.items} empty="이번 질문에서 검출된 개인정보 없음" />
}

function MatchRules({ out }: { out: Of<'MATCH_RULES'> }) {
  return (
    <>
      <p className={styles.outNote}>
        {out.settingText.trim() ? (
          <>
            허용 설정 <q>{out.settingText}</q>
          </>
        ) : (
          '저장된 허용 설정 없음 · 모든 항목 기본 금지'
        )}
      </p>
      {out.items.length ? (
        <ul className={styles.outRows}>
          {out.items.map((item) => (
            <li key={item.pdId}>
              <Item item={item} />
              <b data-allow={item.allowed}>{item.allowed ? '공개 허용' : '비공개'}</b>
              <small>
                {item.rule === null
                  ? '대응 규칙 없음 → 기본 금지'
                  : ruleLabel(out.rules[item.rule])}
              </small>
            </li>
          ))}
        </ul>
      ) : (
        <p className={styles.outEmpty}>적용할 항목 없음</p>
      )}
    </>
  )
}

function Needs({ out }: { out: Of<'NEEDS'> }) {
  if (!out.needs.length) return <p className={styles.outEmpty}>정리된 필요 정보 없음</p>
  return (
    <ol className={styles.needList}>
      {out.needs.map((need, index) => (
        <li key={index}>{need}</li>
      ))}
    </ol>
  )
}

/** 판단은 외부 질의마다 그 전에 한 번씩 한다. 몇 번째 판단인지와 그때까지 보낸 외부 질의 수를 붙인다. */
function judgeLabel(loop: number, answered: number): string {
  return `${loop}번째 판단 · ${answered ? `외부 질의 ${answered}회 후` : '외부 질의 전'}`
}

function Judge({ outs, rounds }: { outs: Of<'JUDGE'>[]; rounds: GuardRound[] }) {
  return (
    <ul className={styles.outRows}>
      {outs.map((out) => (
        <li key={out.id}>
          <span className={styles.outRound}>
            {judgeLabel(out.loop, answeredBefore(rounds, out.loop))}
          </span>
          <b data-answer={out.enough}>{out.enough ? 'YES · 답변 가능' : 'NO · 정보 부족'}</b>
          {!out.enough && out.need.length > 0 && <small>부족한 정보: {out.need.join(', ')}</small>}
          {out.needConsent && out.consentItems.length > 0 && (
            <small className={styles.outInline}>
              동의 필요:{' '}
              {out.consentItems.map((item) => (
                <Item key={item.pdId} item={item} />
              ))}
            </small>
          )}
        </li>
      ))}
    </ul>
  )
}

/**
 * 누출 검사를 외부 질의 요청문별 카드로 묶는다. 카드 하나가 외부 질의 한 회차의 요청문이고,
 * 안에는 차수별 검사 결과(차단이면 요청문에 드러난 비공개 항목)가 들어간다.
 */
function Guard({ rounds, current }: { rounds: GuardRound[]; current: Set<number> | null }) {
  return (
    <div className={styles.guardList}>
      {rounds.map((round) => (
        <article
          key={round.checks[0].id}
          className={styles.guardEntry}
          data-result={round.round === null ? 'pending' : 'sent'}
        >
          <h4>
            {round.round === null ? '다음 외부 질의 요청문' : `외부 질의 ${round.round}회차 요청문`}
            <span>
              {round.round === null
                ? '통과 전'
                : round.checks.length > 1
                  ? `${round.checks.length - 1}번 다시 써서 전송`
                  : '바로 전송'}
            </span>
          </h4>
          <ul className={styles.outRows}>
            {round.checks.map((out) => (
              <li key={out.id}>
                <span className={styles.outRound}>{out.attempt}차 작성</span>
                <b data-allow={out.passed}>{out.passed ? '✓ 통과' : '✕ 차단 → 다시 작성'}</b>
                {out.hits.length > 0 && (
                  <small className={styles.outInline}>
                    드러난 비공개 항목:{' '}
                    {out.hits.map((item) => (
                      <span key={item.pdId} className={styles.outInline}>
                        <Item item={item} />
                        {current && !current.has(item.pdId) && (
                          <em className={styles.earlier}>이전 질문</em>
                        )}
                      </span>
                    ))}
                  </small>
                )}
              </li>
            ))}
          </ul>
        </article>
      ))}
    </div>
  )
}

/** 공개 동의 단계: 요청한 항목, 사용자 응답 원문, 항목별 결정 */
function ConsentRecords({ consents, inline }: { consents: Consent[]; inline: boolean }) {
  return (
    <div className={styles.consentList}>
      {consents.map((consent) => {
        const status =
          consent.result === null
            ? `응답 대기 · ${inline ? '채팅 입력창' : '기존 화면'}에서 입력`
            : consent.result === 'cancelled'
              ? '요청 취소'
              : '응답 완료'
        return (
          <article key={consent.consentId} className={styles.consentEntry}>
            <h4 data-result={consent.result ?? 'waiting'}>
              동의 요청 #{consent.consentId} · {status}
            </h4>
            {consent.result === 'answered' && (
              <blockquote>{consent.responseText || '응답 원문 미제공'}</blockquote>
            )}
            <ul className={styles.outRows}>
              {consent.items.map((item) => {
                const decision = consent.decisions.find((d) => d.pdId === item.pdId)
                return (
                  <li key={item.pdId}>
                    <Item item={item} />
                    {consent.result === 'answered' && (
                      <b data-allow={decision?.allow}>
                        {decision
                          ? decision.allow
                            ? '공개 동의'
                            : '공개 거절'
                          : '언급 없음 → 비공개'}
                      </b>
                    )}
                  </li>
                )
              })}
            </ul>
          </article>
        )
      })}
    </div>
  )
}

/** 단계 노드 아래에 붙일 산출물. 기록이 없으면 아무것도 그리지 않는다(이 기능 이전 실행, 데모, 진행 중). */
export function StageOutput({
  id,
  outputs,
  consents,
  inline = false,
}: {
  id: StageId
  outputs: StageRecord[]
  consents: Consent[]
  /** 채팅 화면과 같은 화면(발표 화면)이면 동의 입력 위치를 채팅 입력창으로 안내한다 */
  inline?: boolean
}) {
  const content =
    id === 'CONSENT'
      ? consents.length > 0 && <ConsentRecords consents={consents} inline={inline} />
      : stageBody(id, outputs)
  return content ? <div className={styles.stageOut}>{content}</div> : null
}

function stageBody(id: StageId, outputs: StageRecord[]): ReactNode {
  const of = <S extends StageRecord['stage']>(stage: S) =>
    outputs.filter((o): o is Of<S> => o.stage === stage)
  const rounds = guardRounds(outputs)
  switch (id) {
    case 'DETECT': {
      const out = of('DETECT').at(-1)
      return out ? <Detect out={out} /> : null
    }
    case 'MATCH_RULES': {
      const out = of('MATCH_RULES').at(-1)
      return out ? <MatchRules out={out} /> : null
    }
    case 'NEEDS': {
      const out = of('NEEDS').at(-1)
      return out ? <Needs out={out} /> : null
    }
    case 'JUDGE': {
      const outs = of('JUDGE')
      return outs.length ? <Judge outs={outs} rounds={rounds} /> : null
    }
    case 'GUARD': {
      // 이번 질문에서 검출하지 않은 항목은 같은 채팅의 이전 질문에서 나온 것이다
      // (검출 기록이 없는 실행은 구분하지 않는다)
      const detect = of('DETECT').at(-1)
      const current = detect ? new Set(detect.items.map((item) => item.pdId)) : null
      return rounds.length ? <Guard rounds={rounds} current={current} /> : null
    }
    default:
      return null
  }
}
