import { useEffect, useRef, useState } from 'react'
import { monitorTurn } from '../components/monitoring'
import { eventElapsed } from './model'
import { buildPipeline, type PipelineView } from './pipeline'
import { useStats } from './useStats'
import type { MonitorState } from './types'

/** 모니터 창과 발표 화면이 함께 쓰는 실행 요약: 전개도, 상태 문구, 경과 시간, 단계 평균 */
export function useRunView(state: MonitorState, demo: boolean, hasTarget: boolean) {
  const { run } = state
  const runError = !!run?.errorCode || state.demoError === true
  const pending = run?.consents.filter((c) => c.result === null) ?? []
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    if (run?.status !== 'running' || state.connection === 'reconnecting') return
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [run?.status, state.connection])

  const log = run
    ? monitorTurn(
        {
          id: String(run.runId),
          question: state.question,
          running: run.status === 'running',
          step: state.step,
          frontier: [],
          consents: [],
          answer: '',
          endReason: run.endReason,
          errorCode: run.errorCode,
          errorStage: run.errorStage,
          notice: run.notice
            ? {
                kind: runError ? 'error' : run.endReason === 'stopped' ? 'stopped' : 'limited',
                text: run.notice,
              }
            : null,
        },
        pending.length > 0,
        demo,
      )
    : null
  const pipeline = buildPipeline(state.events, run, pending.length > 0, runError)
  // 실행이 끝나면 방금 기록까지 포함해 통계를 다시 읽는다.
  const { stats, failed: statsFailed } = useStats(!demo, run?.status ?? 'idle')
  const averages = Object.fromEntries((stats?.stages ?? []).map((s) => [s.stage, s.avgMs]))
  const at =
    run?.endedAt ??
    (state.connection === 'reconnecting'
      ? state.events.at(-1)?.createdAt
      : new Date(now).toISOString())
  const elapsed = eventElapsed(run?.startedAt, at ?? null)
  const terminal = run?.status === 'finished'
  const status = !hasTarget
    ? '실행 대기'
    : !run
      ? demo
        ? '데모 실행 전달 대기'
        : '실행 기록 불러오는 중'
      : (log?.status ?? '실행 중')

  return {
    run,
    runError,
    pending,
    now,
    log,
    pipeline,
    stats,
    statsFailed,
    averages,
    elapsed,
    terminal,
    status,
  }
}

/**
 * 전개도가 길어 잘리면 현재 단계를 보이는 곳으로 옮긴다. 스크롤 영역에 ref를 붙인다.
 * - 진행 중: 현재 단계 노드. 단계 결과가 아래에 붙어 노드가 길어지면 결과 끝까지 다시 따라간다.
 * - 종료 후: 종료 노드(결과와 종료 사유)까지 내려간다.
 */
export function useFollowCurrent(pipeline: PipelineView, finished: boolean) {
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const box = ref.current
    if (!box) return
    const follow = () =>
      box
        .querySelector(finished ? '[data-flow-end]' : '[aria-current="step"]')
        ?.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
    follow()
    // 단계 결과·동의 기록·누출 검사 카드가 붙으면 전개도 높이가 바뀐다.
    const content = box.firstElementChild
    if (!content || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(follow)
    observer.observe(content)
    return () => observer.disconnect()
  }, [pipeline.current, pipeline.loops, finished])
  return ref
}
