import type { ReactNode } from 'react'
import {
  STAGES,
  formatMs,
  stageElapsed,
  type PipelineView,
  type StageId,
  type StageView,
} from './pipeline'
import type { Consent, Query, RunDetail } from './types'
import styles from './Monitor.module.css'

const GROUPS = [
  { id: 'prepare', title: '준비' },
  { id: 'loop', title: '정보 수집 반복' },
  { id: 'finish', title: '마무리' },
] as const

const MARKS: Record<StageView['state'], string | null> = {
  idle: null,
  active: null,
  waiting: null,
  done: '✓',
  error: '!',
  stopped: '■',
}

/** 서버 단계 순서대로 현재 위치·거친 단계·머문 시간·결과를 한 그림으로 보여 준다. */
export function PipelineFlow({
  view,
  run,
  queries,
  selected,
  onSelect,
  pending,
  consents,
  onConsents,
  status,
  endLabel,
  now,
  failed,
  averages,
}: {
  view: PipelineView
  run: RunDetail | null
  queries: Query[]
  selected: number
  onSelect: (index: number) => void
  pending: Consent[]
  consents: number
  onConsents: () => void
  status: string
  endLabel: string | null
  now: number
  failed: boolean
  /** 저장된 전체 실행의 단계별 평균 시간 */
  averages?: Partial<Record<StageId, number | null>>
}) {
  const finished = run?.status === 'finished'
  const detail = (id: StageId, node: StageView): ReactNode => {
    if (node.state === 'error')
      return (
        <span className={styles.flowError}>
          {run?.notice ?? '오류 상세 미제공'}
          <code>
            {run?.errorCode ?? '코드 미제공'} · {run?.errorStage ?? '단계 미제공'}
          </code>
        </span>
      )
    if (node.state === 'stopped') return '사용자가 이 단계에서 중지했습니다.'
    switch (id) {
      case 'JUDGE':
        if (finished && run?.endReason === 'info_enough') return '정보 충분 → 최종 답변으로'
        return null
      case 'CONSENT':
        if (node.state === 'waiting')
          return (
            <span className={styles.flowWaiting}>
              기존 화면에서 응답 대기 ·{' '}
              {pending.flatMap((c) => c.items.map((i) => `${i.label}: ${i.text}`)).join(', ')}
            </span>
          )
        if (consents)
          return (
            <button className={styles.flowLink} onClick={onConsents}>
              동의 기록 {consents}건 보기
            </button>
          )
        return finished ? null : '추가 개인정보가 필요할 때만'
      case 'WRITE':
        return node.visits > 1 ? `${node.visits}회 작성` : null
      case 'GUARD':
        return view.rechecks ? `재작성 후 재검사 ${view.rechecks}회` : null
      case 'FRONTIER':
        if (!queries.length) return null
        return (
          <span className={styles.rounds} role="group" aria-label="외부 질의 회차">
            {queries.map((q, index) => (
              <button
                key={q.queryId}
                data-status={q.status}
                aria-pressed={index === selected}
                title={`${q.round}회차 요청·응답 보기`}
                onClick={() => onSelect(index)}
              >
                {q.round}
                <i>{q.status === 'ok' ? '✓' : q.status === 'failed' ? '✕' : '…'}</i>
              </button>
            ))}
          </span>
        )
      default:
        return null
    }
  }

  return (
    <div className={styles.flow}>
      {GROUPS.map((group) => (
        <section
          key={group.id}
          className={styles.flowGroup}
          data-group={group.id}
          aria-label={group.title}
        >
          <h3>
            {group.title}
            {group.id === 'loop' && view.loops > 0 && <span>{view.loops}번째 순회</span>}
          </h3>
          <ol>
            {STAGES.filter((s) => s.group === group.id).map((stage) => {
              const node = view.stages[stage.id]
              const skipped = finished && node.state === 'idle'
              const sub = skipped ? '거치지 않음' : detail(stage.id, node)
              const ms = node.visits ? stageElapsed(node, now) : null
              return (
                <li
                  key={stage.id}
                  className={styles.flowNode}
                  data-state={node.state}
                  data-skipped={skipped}
                  aria-current={
                    node.state === 'active' || node.state === 'waiting' ? 'step' : undefined
                  }
                >
                  <span className={styles.marker}>
                    {MARKS[node.state] ?? STAGES.indexOf(stage) + 1}
                  </span>
                  <div className={styles.flowBody}>
                    <strong>{stage.label}</strong>
                    {sub && <small>{sub}</small>}
                  </div>
                  <div className={styles.flowTimes}>
                    {node.visits > 0 && <time>{formatMs(ms)}</time>}
                    {averages?.[stage.id] != null && (
                      <small
                        title={
                          stage.id === 'CONSENT'
                            ? '저장된 실행의 평균 · 사용자 응답 대기 포함'
                            : '저장된 실행의 평균'
                        }
                      >
                        평균 {formatMs(averages[stage.id] ?? null)}
                      </small>
                    )}
                  </div>
                </li>
              )
            })}
          </ol>
          {group.id === 'loop' && (
            <p className={styles.loopBack}>↺ 외부 응답을 메모에 더하고 다시 판단</p>
          )}
        </section>
      ))}
      <div
        className={styles.flowEnd}
        data-state={
          !finished ? 'idle' : failed ? 'error' : run?.endReason === 'stopped' ? 'stopped' : 'done'
        }
      >
        <span className={styles.marker}>{finished ? '■' : '○'}</span>
        <div className={styles.flowBody}>
          <strong>{finished ? status : run ? '실행 중' : '실행 대기'}</strong>
          <small>{finished ? endLabel : '종료 시 결과와 종료 사유를 표시합니다.'}</small>
        </div>
      </div>
    </div>
  )
}
