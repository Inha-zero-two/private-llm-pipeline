import { useEffect, useRef, useState } from 'react'
import { monitorTurn } from '../components/monitoring'
import { eventElapsed, selectAfterArrival } from './model'
import { buildPipeline } from './pipeline'
import { PipelineFlow } from './PipelineFlow'
import { StatsPanel } from './StatsPanel'
import { useStats } from './useStats'
import type { Consent, MonitorState, Query } from './types'
import { useMonitor } from './useMonitor'
import styles from './Monitor.module.css'

export default function Monitor() {
  const { target, state } = useMonitor()
  const key = JSON.stringify(target)
  // 실행이 바뀌면 탭·회차·스크롤 등도 함께 초기화한다.
  return (
    <MonitorRun
      key={key}
      state={state}
      demo={target?.kind === 'demo'}
      hasTarget={target !== null}
    />
  )
}

function MonitorRun({
  state,
  demo,
  hasTarget,
}: {
  state: MonitorState
  demo: boolean
  hasTarget: boolean
}) {
  const { run } = state
  const runError = !!run?.errorCode || state.demoError === true
  const queries = run?.frontierQueries ?? []
  const count = queries.length
  const [selection, setSelection] = useState({ index: 0, count: 0, unseen: false })
  // 새 회차를 따라가되 이전 회차를 읽는 중에는 선택을 유지한다.
  const selected = selectAfterArrival(selection.index, selection.count, count)
  const arrivedWhileReading = count > selection.count && selection.index < selection.count - 1
  if (count !== selection.count)
    setSelection({
      index: selected,
      count,
      unseen: selection.unseen || arrivedWhileReading,
    })
  const choose = (index: number) =>
    setSelection({ index, count, unseen: index === count - 1 ? false : selection.unseen })
  const query = queries[selected]
  const pending = run?.consents.filter((c) => c.result === null) ?? []
  const [tab, setTab] = useState<'pipeline' | 'consents'>('pipeline')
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
  const records = run?.consents.filter((c) => c.result !== null) ?? []
  const pipeline = buildPipeline(state.events, run, pending.length > 0, runError)
  // 실행이 끝나면 방금 기록까지 포함해 통계를 다시 읽는다.
  const { stats, failed: statsFailed } = useStats(!demo, run?.status ?? 'idle')
  const averages = Object.fromEntries((stats?.stages ?? []).map((s) => [s.stage, s.avgMs]))
  const flowRef = useRef<HTMLDivElement>(null)
  // 전개도가 길어 잘리면 현재 단계를 보이는 곳으로 옮긴다.
  // 동의 기록 탭에서 돌아올 때도 현재 단계를 다시 보여 준다.
  useEffect(() => {
    if (tab !== 'pipeline') return
    flowRef.current
      ?.querySelector('[aria-current="step"]')
      ?.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
  }, [pipeline.current, pipeline.loops, tab])
  const at =
    run?.endedAt ??
    (state.connection === 'reconnecting'
      ? state.events.at(-1)?.createdAt
      : new Date(now).toISOString())
  const elapsed = eventElapsed(run?.startedAt, at ?? null)
  const terminal = run?.status === 'finished'
  const connectionLabel = {
    loading: '모니터 연결 중',
    connected: demo ? '데모 연결 정상' : '모니터 연결 정상',
    reconnecting: '연결 끊김 · 재연결 중',
    finished: '마지막 실행 기록 유지',
    missing: '기록을 불러올 수 없음',
  }[state.connection]
  const status = !hasTarget
    ? '실행 대기'
    : !run
      ? demo
        ? '데모 실행 전달 대기'
        : '실행 기록 불러오는 중'
      : (log?.status ?? '실행 중')

  return (
    <div className={styles.monitor} data-error={runError}>
      <section className={styles.left} aria-label="파이프라인 모니터">
        <section className={styles.status} aria-label="현재 실행 상태">
          <div className={styles.context}>
            {run
              ? `${state.chatTitle || '채팅'} / ${demo ? 'DEMO' : `RUN #${run.runId}`}`
              : 'PIPELINE MONITOR'}
          </div>
          <div className={styles.statusRow}>
            <div>
              <h1>{status}</h1>
              <p>
                {run
                  ? pending.length
                    ? '동의 입력은 기존 조작 화면에서 진행합니다.'
                    : terminal
                      ? '다음 요청이 시작될 때 자동 전환됩니다.'
                      : '진행 단계는 오른쪽 파이프라인에 표시됩니다.'
                  : '기존 화면에서 요청을 시작하면 이곳에 표시됩니다.'}
              </p>
            </div>
            <div className={styles.metrics}>
              <div>
                <strong>{elapsed}</strong>
                <span>실행 경과</span>
              </div>
            </div>
          </div>
        </section>
        <div className={styles.question}>
          <span>현재 질문</span>
          <p title={state.question}>{state.question || '아직 전달받은 질문이 없습니다.'}</p>
        </div>
        <div className={styles.pairNav}>
          <strong>{query ? `외부 질의 ${query.round}회차` : '외부 질의 대기'}</strong>
          <div className={styles.pairControls}>
            {(selection.unseen || arrivedWhileReading) && selected < count - 1 && (
              <button className={styles.newQuery} onClick={() => choose(count - 1)}>
                새 질의 도착 · 최신 보기
              </button>
            )}
            {count > 1 && (
              <button
                aria-label="이전 질의의 요청과 응답"
                disabled={selected === 0}
                onClick={() => choose(selected - 1)}
              >
                ‹
              </button>
            )}
            <span>
              {count ? selected + 1 : 0} / {count}
            </span>
            {count > 1 && (
              <button
                aria-label="다음 질의의 요청과 응답"
                disabled={selected === count - 1}
                onClick={() => choose(selected + 1)}
              >
                ›
              </button>
            )}
          </div>
        </div>
        <div className={styles.exchange}>
          <Payload
            key={`request-${query?.queryId}`}
            query={query}
            kind="request"
            stopped={run?.endReason === 'stopped'}
            terminal={terminal}
          />
          <Payload
            key={`response-${query?.queryId}`}
            query={query}
            kind="response"
            stopped={run?.endReason === 'stopped'}
            terminal={terminal}
          />
        </div>
        <div className={styles.connection} data-offline={state.connection === 'reconnecting'}>
          <span>{hasTarget ? connectionLabel : '실행 대기'}</span>
          <span>
            {state.connectionMessage ??
              (demo
                ? '브라우저 안 데모 · 원본 창을 열어 두세요'
                : '기존 화면에서 전달받은 실행만 표시')}
          </span>
        </div>
      </section>

      <aside className={styles.right} aria-label="실행 파이프라인">
        <div className={styles.tabs} role="tablist" aria-label="실행 기록 종류">
          {(['pipeline', 'consents'] as const).map((value) => (
            <button
              key={value}
              role="tab"
              id={`${value}-tab`}
              aria-selected={tab === value}
              aria-controls={`${value}-panel`}
              tabIndex={tab === value ? 0 : -1}
              onClick={() => setTab(value)}
              onKeyDown={(e) => {
                if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) {
                  e.preventDefault()
                  const next =
                    e.key === 'Home'
                      ? 'pipeline'
                      : e.key === 'End'
                        ? 'consents'
                        : tab === 'pipeline'
                          ? 'consents'
                          : 'pipeline'
                  setTab(next)
                  document.getElementById(`${next}-tab`)?.focus()
                }
              }}
            >
              {value === 'pipeline' ? '실행 파이프라인' : `공개 동의 기록 ${records.length}건`}
            </button>
          ))}
        </div>
        {tab === 'pipeline' ? (
          <div
            className={styles.flowScroll}
            ref={flowRef}
            role="tabpanel"
            id="pipeline-panel"
            aria-labelledby="pipeline-tab"
            tabIndex={0}
          >
            <PipelineFlow
              view={pipeline}
              run={run}
              queries={queries}
              selected={selected}
              onSelect={choose}
              pending={pending}
              consents={records.length}
              onConsents={() => {
                // 누른 링크가 사라지므로 초점을 동의 기록 탭으로 옮긴다
                setTab('consents')
                document.getElementById('consents-tab')?.focus()
              }}
              status={status}
              endLabel={log?.endReason ?? null}
              now={now}
              failed={runError}
              averages={averages}
            />
          </div>
        ) : (
          <div
            className={styles.consents}
            role="tabpanel"
            id="consents-panel"
            aria-labelledby="consents-tab"
            tabIndex={0}
          >
            <p className={styles.note}>
              동의 입력은 기존 화면에서 처리합니다. 모니터에서는 기록만 확인합니다.
            </p>
            {records.length ? (
              records.map((c) => <ConsentEntry key={c.consentId} consent={c} />)
            ) : (
              <p className={styles.empty}>공개 동의 기록 없음</p>
            )}
          </div>
        )}
        <StatsPanel stats={stats} failed={statsFailed} demo={demo} />
      </aside>
    </div>
  )
}

function Payload({
  query,
  kind,
  stopped,
  terminal,
}: {
  query?: Query
  kind: 'request' | 'response'
  stopped?: boolean
  terminal: boolean
}) {
  const response = kind === 'response'
  const status = !query
    ? '호출 대기'
    : !response
      ? '질의 시작 기록'
      : query.status === 'ok'
        ? '수신 완료'
        : stopped
          ? '중지됨'
          : query.status === 'failed'
            ? '수신 실패'
            : terminal
              ? '결과 불확실'
              : '응답 대기'
  const text = !query
    ? '외부 질의가 시작되면 표시됩니다.'
    : !response
      ? query.request
      : (query.answer ??
        (stopped
          ? '실행이 중지되었습니다.'
          : query.status === 'failed'
            ? '이 요청에 대한 응답을 받지 못했습니다. 오른쪽 파이프라인의 오류·종료 사유를 확인해 주세요.'
            : terminal
              ? '확인된 응답이 없습니다. 기록된 요청을 표시합니다.'
              : '프론티어 응답을 기다리고 있습니다.'))
  return (
    <section
      className={styles.payloadPanel}
      data-error={response && query?.status === 'failed'}
      aria-label={response ? '받은 응답' : '보낸 요청'}
    >
      <div className={styles.panelHead}>
        <h2>{response ? '받은 응답' : '보낸 요청'}</h2>
        <span>{response ? 'FRONTIER → LOCAL' : 'LOCAL → FRONTIER'}</span>
      </div>
      <div className={styles.meta}>
        <span>
          {query ? `질의 ${query.round} · ${response ? '응답' : '요청'} 본문` : '질의 대기'}
        </span>
        <span>{status}</span>
      </div>
      <div
        className={styles.payload}
        tabIndex={0}
        role="region"
        aria-label={response ? '받은 응답 본문' : '보낸 요청 본문'}
      >
        {text}
      </div>
    </section>
  )
}

function ConsentEntry({ consent }: { consent: Consent }) {
  return (
    <article className={styles.consentEntry}>
      <h3>
        공개 동의 #{consent.consentId} ·{' '}
        {consent.result === 'cancelled' ? '요청 취소' : '응답 완료'}
      </h3>
      {consent.result === 'cancelled' ? (
        <p>요청 취소: {consent.items.map((i) => `${i.label} ${i.text}`).join(', ')}</p>
      ) : (
        <>
          <blockquote>{consent.responseText || '응답 원문 미제공'}</blockquote>
          {consent.items.map((item) => {
            const decision = consent.decisions.find((d) => d.pdId === item.pdId)
            return (
              <div className={styles.decision} key={item.pdId}>
                <span>{item.label}</span>
                <span>{item.text}</span>
                <strong data-allow={decision?.allow}>
                  {decision ? (decision.allow ? '공개 동의' : '공개 거절') : '결정 미제공'}
                </strong>
              </div>
            )
          })}
        </>
      )}
    </article>
  )
}
