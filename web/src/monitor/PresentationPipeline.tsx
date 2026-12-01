import type { ReactNode } from 'react'
import { emptyMonitor } from './model'
import { PipelineFlow } from './PipelineFlow'
import type { MonitorState } from './types'
import { useMonitor } from './useMonitor'
import { useFollowCurrent, useRunView } from './useRunView'
import styles from './PresentationPipeline.module.css'

/**
 * 발표 화면(/presentation)의 오른쪽 패널. 모니터 창의 실행 파이프라인만 떼어 와
 * 채팅 화면에서 방금 보낸(진행 중인) 질문의 처리 과정을 보여 준다.
 * 외부 질의 요청·응답 영역과 전체 기록 통계는 두지 않는다.
 */
export function PresentationPipeline({
  chatId,
  resizeHandle,
}: {
  /** 채팅 화면에 열린 채팅. 다른 채팅의 지난 실행은 보여 주지 않는다 */
  chatId: string | null
  resizeHandle?: ReactNode
}) {
  // 발표 화면 주소(/presentation)를 모니터 주소로 바꾸지 않는다.
  const monitor = useMonitor({ syncUrl: false })
  const shown = monitor.target?.chatId === chatId
  const target = shown ? monitor.target : null
  const state = shown ? monitor.state : emptyMonitor()
  return (
    <aside id="presentation-pipeline" className={styles.panel} aria-label="실행 파이프라인">
      {resizeHandle}
      {/* 실행이 바뀌면 스크롤·시간 계산을 새로 시작한다 */}
      <PipelineRun
        key={JSON.stringify(target)}
        state={state}
        demo={target?.kind === 'demo'}
        hasTarget={target !== null}
      />
    </aside>
  )
}

type Tone = 'idle' | 'active' | 'waiting' | 'done' | 'error' | 'stopped'

function PipelineRun({
  state,
  demo,
  hasTarget,
}: {
  state: MonitorState
  demo: boolean
  hasTarget: boolean
}) {
  const { run, runError, pending, now, log, pipeline, averages, elapsed, terminal, status } =
    useRunView(state, demo, hasTarget)
  const flowRef = useFollowCurrent(pipeline, terminal)
  const tone: Tone = !run
    ? 'idle'
    : runError
      ? 'error'
      : terminal
        ? run.endReason === 'stopped'
          ? 'stopped'
          : 'done'
        : pending.length
          ? 'waiting'
          : 'active'
  const caption = !run
    ? '질문을 보내면 처리 과정이 단계별로 표시됩니다.'
    : pending.length
      ? '공개 동의 응답을 기다리고 있습니다. 채팅 입력창에서 답해 주세요.'
      : terminal
        ? '다음 질문을 보내면 새 실행으로 바뀝니다.'
        : '지금 질문을 처리하고 있습니다.'
  const trouble =
    state.connection === 'reconnecting' || state.connection === 'missing'
      ? (state.connectionMessage ??
        (state.connection === 'missing'
          ? '실행 기록을 불러올 수 없습니다.'
          : '연결이 끊겨 다시 연결하는 중입니다.'))
      : null

  return (
    <>
      <header className={styles.head}>
        <div className={styles.title}>
          <h2 id="presentation-pipeline-title">실행 파이프라인</h2>
          <p>{caption}</p>
        </div>
        <div className={styles.state} data-tone={tone} role="status">
          <span>{status}</span>
          {run && <time>{elapsed}</time>}
        </div>
      </header>
      {trouble && (
        <p className={styles.trouble} role="alert">
          {trouble}
        </p>
      )}
      <div
        className={styles.scroll}
        ref={flowRef}
        role="region"
        aria-labelledby="presentation-pipeline-title"
        tabIndex={0}
      >
        <div className={styles.flow}>
          <PipelineFlow
            view={pipeline}
            run={run}
            queries={run?.frontierQueries ?? []}
            consents={run?.consents ?? []}
            outputs={state.outputs}
            status={status}
            endLabel={log?.endReason ?? null}
            now={now}
            failed={runError}
            averages={averages}
            inline
          />
        </div>
      </div>
    </>
  )
}
