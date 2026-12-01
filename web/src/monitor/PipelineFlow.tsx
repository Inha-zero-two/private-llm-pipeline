import type { ReactNode } from 'react'
import {
  STAGES,
  formatMs,
  stageElapsed,
  type PipelineView,
  type StageId,
  type StageView,
} from './pipeline'
import { StageOutput } from './StageOutputs'
import type { Consent, Query, RunDetail, StageRecord } from './types'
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
  consents,
  outputs,
  status,
  endLabel,
  now,
  failed,
  averages,
  inline = false,
}: {
  view: PipelineView
  run: RunDetail | null
  queries: Query[]
  /** 요청·응답 영역에 보여 줄 외부 질의. 영역이 없는 화면(발표)은 회차를 상태로만 표시한다 */
  selected?: number
  onSelect?: (index: number) => void
  /** 이 실행의 공개 동의 요청 전체(대기 포함) */
  consents: Consent[]
  /** 단계별 산출물(stage_result) */
  outputs: StageRecord[]
  status: string
  endLabel: string | null
  now: number
  failed: boolean
  /** 저장된 전체 실행의 단계별 평균 시간 */
  averages?: Partial<Record<StageId, number | null>>
  /** 채팅 화면과 같은 화면에 놓였는지(발표 화면). 동의 입력 위치 안내가 달라진다 */
  inline?: boolean
}) {
  const finished = run?.status === 'finished'
  const roundLabel = (q: Query) =>
    q.status === 'ok'
      ? '수신'
      : q.status === 'failed'
        ? '실패'
        : finished
          ? '결과 불확실'
          : '응답 대기'
  // 오류·중지 안내와 단계 고유 정보(회차 버튼 등)를 함께 보여 준다.
  const detail = (id: StageId, node: StageView): ReactNode => {
    const note =
      node.state === 'error' ? (
        <span className={styles.flowError}>
          {run?.notice ?? '오류 상세 미제공'}
          <code>
            {run?.errorCode ?? '코드 미제공'} · {run?.errorStage ?? '단계 미제공'}
          </code>
        </span>
      ) : node.state === 'stopped' ? (
        '사용자가 이 단계에서 중지했습니다.'
      ) : null
    const body = stageBody(id, node)
    if (note && body)
      return (
        <span className={styles.flowStack}>
          {note}
          {body}
        </span>
      )
    return note ?? body
  }
  const stageBody = (id: StageId, node: StageView): ReactNode => {
    switch (id) {
      case 'JUDGE':
        if (finished && run?.endReason === 'info_enough') return '정보 충분 → 최종 답변으로'
        return null
      case 'CONSENT':
        if (node.state === 'waiting')
          return (
            <span className={styles.flowWaiting}>
              {inline ? '채팅 입력창에서 응답 대기' : '기존 화면에서 응답 대기'}
            </span>
          )
        if (consents.length) return `동의 요청 ${consents.length}건`
        return finished ? null : '추가 개인정보가 필요할 때만'
      case 'WRITE':
        return node.visits > 1 ? `${node.visits}회 작성` : null
      case 'GUARD':
        return view.rechecks ? `재작성 후 재검사 ${view.rechecks}회` : null
      case 'FRONTIER':
        if (!queries.length) return null
        if (!onSelect)
          return (
            <span className={styles.rounds} role="list" aria-label="외부 질의 회차">
              {queries.map((q) => (
                <span
                  key={q.queryId}
                  role="listitem"
                  data-status={q.status === 'uncertain' && finished ? 'unknown' : q.status}
                >
                  {q.round}회차
                  <i>
                    {q.status === 'ok' ? '✓' : q.status === 'failed' ? '✕' : finished ? '?' : '…'}{' '}
                    {roundLabel(q)}
                  </i>
                </span>
              ))}
            </span>
          )
        return (
          <span className={styles.rounds} role="group" aria-label="외부 질의 회차">
            {queries.map((q, index) => (
              <button
                key={q.queryId}
                data-status={q.status === 'uncertain' && finished ? 'unknown' : q.status}
                aria-pressed={index === selected}
                aria-label={`${q.round}회차 · ${roundLabel(q)} · 요청과 응답 보기`}
                title={`${q.round}회차 · ${roundLabel(q)}`}
                onClick={() => onSelect(index)}
              >
                {q.round}
                <i aria-hidden="true">
                  {q.status === 'ok' ? '✓' : q.status === 'failed' ? '✕' : finished ? '?' : '…'}
                </i>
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
                    {/* 단계 산출물은 요약 문구(small) 아래에 블록으로 붙인다 */}
                    {!skipped && (
                      <StageOutput
                        id={stage.id}
                        outputs={outputs}
                        consents={consents}
                        inline={inline}
                      />
                    )}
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
        data-flow-end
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
