import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  applyEvent,
  emptyMonitor,
  mergeDetail,
  selectAfterArrival,
  eventElapsed,
} from '../src/monitor/model.ts'
import { parseTarget } from '../src/monitor/bridge.ts'
import { followMonitor } from '../src/monitor/client.ts'
import { demoState } from '../src/monitor/demo.ts'
import { buildPipeline, stageElapsed } from '../src/monitor/pipeline.ts'
import { foldOutcomes, formatCost, percent } from '../src/monitor/stats.ts'

const run = (patch = {}) => ({
  runId: 7,
  chatId: 1,
  userMessageId: 2,
  status: 'running',
  endReason: null,
  notice: null,
  errorCode: null,
  errorStage: null,
  startedAt: '2026-11-26T00:00:00Z',
  endedAt: null,
  frontierQueries: [],
  consents: [],
  ...patch,
})
const state = (patch = {}) => ({ ...emptyMonitor(), run: run(), ...patch })
const request = { queryId: 10, round: 1, request: '검사된 요청', createdAt: '2026-11-26T00:00:02Z' }

test('monitor shows the request before its response, then retains it on failure', () => {
  let value = applyEvent(state(), 'frontier_request', request, 2)
  assert.equal(value.run.frontierQueries[0].request, request.request)
  assert.equal(value.run.frontierQueries[0].status, 'uncertain')
  value = applyEvent(
    value,
    'frontier_result',
    { queryId: 10, round: 1, status: 'failed', answer: null },
    3,
  )
  assert.equal(value.run.frontierQueries[0].status, 'failed')
  assert.equal(value.run.frontierQueries[0].request, request.request)
  assert.equal(value.events.length, 2)
  assert.deepEqual(applyEvent(value, 'frontier_request', request, 2), value)
})

test('history replay never downgrades a saved successful query to pending', () => {
  const query = { ...request, answer: '저장된 응답', status: 'ok' }
  const value = applyEvent(
    state({ run: run({ frontierQueries: [query] }) }),
    'frontier_request',
    request,
    1,
  )
  assert.equal(value.run.frontierQueries[0].status, 'ok')
  assert.equal(value.run.frontierQueries.length, 1)
  const merged = mergeDetail(
    value,
    run({ frontierQueries: [{ ...query, status: 'uncertain', answer: null }] }),
  )
  assert.equal(merged.run.frontierQueries[0].answer, query.answer)
})

test('consent replay keeps saved decisions and cancellation includes the original items', () => {
  const consent = {
    consentId: 3,
    items: [{ pdId: 1, label: '이름', text: '예시', category: 0 }],
    result: 'answered',
    responseText: '거절',
    decisions: [{ pdId: 1, allow: false }],
  }
  let value = applyEvent(
    state({ run: run({ consents: [consent] }) }),
    'consent_request',
    consent,
    1,
  )
  assert.equal(value.run.consents[0].result, 'answered')
  value = applyEvent(value, 'consent_result', { consentId: 3, result: 'cancelled' }, 2)
  assert.equal(value.run.consents[0].result, 'cancelled')
  assert.deepEqual(value.run.consents[0].items, consent.items)
})

test('latest round follows arrivals but earlier rounds stay selected', () => {
  assert.equal(selectAfterArrival(0, 0, 1), 0)
  assert.equal(selectAfterArrival(0, 1, 2), 1)
  assert.equal(selectAfterArrival(0, 2, 3), 0)
  assert.equal(selectAfterArrival(1, 2, 3), 2)
  assert.equal(selectAfterArrival(2, 3, 0), 0)
  assert.equal(eventElapsed('2026-11-26T00:00:00Z', request.createdAt), '2.0s')
  assert.equal(eventElapsed(undefined, request.createdAt), '—')
})

test('only previously supplied valid run IDs can become a remote monitor target', () => {
  assert.equal(parseTarget(null), null)
  assert.equal(parseTarget('{broken'), null)
  assert.equal(parseTarget(JSON.stringify({ kind: 'remote', chatId: '1', runId: -2 })), null)
  assert.deepEqual(parseTarget(JSON.stringify({ kind: 'remote', chatId: '1', runId: 7 })), {
    kind: 'remote',
    chatId: '1',
    runId: 7,
  })
})

test('demo errors retain their source status without inventing a server error code', () => {
  const value = demoState(emptyMonitor(), {
    target: { kind: 'demo', chatId: 'demo-1', id: 'unique-run' },
    chatTitle: 'demo',
    startedAt: '2026-11-26T00:00:00Z',
    consent: null,
    turn: {
      id: 't1',
      question: '오류',
      running: false,
      step: null,
      frontier: [],
      consents: [],
      answer: '',
      endReason: null,
      errorCode: null,
      errorStage: null,
      notice: { kind: 'error', text: '데모 오류' },
    },
  })
  assert.equal(value.demoError, true)
  assert.equal(value.run.errorCode, null)
  assert.equal(value.run.notice, '데모 오류')
})

test('a cancelled demo consent is logged as cancelled', () => {
  const snapshot = (consents) => ({
    target: { kind: 'demo', chatId: 'demo-1', id: 'run' },
    chatTitle: 'demo',
    startedAt: '2026-11-26T00:00:00Z',
    consent: null,
    turn: {
      id: 't1',
      question: 'q',
      running: true,
      step: null,
      frontier: [],
      consents,
      answer: '',
      endReason: null,
      errorCode: null,
      errorStage: null,
      notice: null,
    },
  })
  const cancelled = { kind: 'cancelled', items: [{ id: 'p1', label: '이름', text: '홍' }] }
  const answered = { kind: 'answered', answer: '네', decisions: [] }
  let value = demoState(emptyMonitor(), snapshot([cancelled]))
  value = demoState(value, snapshot([cancelled, answered]))
  assert.deepEqual(
    value.events.filter((e) => e.type === 'consent_result').map((e) => e.text),
    ['공개 동의 요청 취소', '공개 동의 응답 기록'],
  )
})

class FakeSource {
  static CLOSED = 2
  static latest
  readyState = 1
  listeners = new Map()
  constructor(url) {
    this.url = url
    FakeSource.latest = this
  }
  addEventListener(name, fn) {
    this.listeners.set(name, fn)
  }
  close() {
    this.readyState = 2
  }
  send(name, data, id) {
    const event = new MessageEvent(name, { data: JSON.stringify(data), lastEventId: String(id) })
    this.listeners.get(name)?.(event)
  }
}

test('separate monitor loads only its known run, distinguishes transport failure, and disposes without stopping it', async (t) => {
  const previousSource = globalThis.EventSource
  const previousFetch = globalThis.fetch
  const calls = []
  globalThis.EventSource = FakeSource
  globalThis.fetch = async (url, options) => {
    calls.push([url, options])
    return {
      ok: true,
      json: async () =>
        url.includes('/chats/')
          ? { title: 'chat A', messages: [{ messageId: 2, content: 'question A' }] }
          : run(),
    }
  }
  t.after(() => {
    globalThis.EventSource = previousSource
    globalThis.fetch = previousFetch
  })
  const received = []
  const dispose = followMonitor({ kind: 'remote', chatId: '1', runId: 7 }, (value) =>
    received.push(value),
  )
  t.after(dispose)
  await new Promise((resolve) => setImmediate(resolve))
  const source = FakeSource.latest
  assert.equal(source.url, '/api/runs/7/events')
  source.onopen()
  source.send('frontier_request', request, 2)
  source.send('frontier_request', request, 2)
  assert.equal(received.at(-1).events.length, 1)
  source.onerror(new Event('error'))
  assert.equal(received.at(-1).connection, 'reconnecting')
  assert.equal(received.at(-1).run.status, 'running')
  source.send('error', { code: 'FRONTIER_TIMEOUT', stage: 'FRONTIER', message: '실행 오류' }, 4)
  assert.equal(received.at(-1).connection, 'finished')
  assert.equal(received.at(-1).run.errorCode, 'FRONTIER_TIMEOUT')
  dispose()
  assert.equal(source.readyState, 2)
  assert(calls.every(([url]) => !url.endsWith('/stop') && !url.endsWith('/messages')))
  const count = received.length
  source.send('step', { label: 'old run' }, 5)
  assert.equal(received.length, count)
})

const step = (id, stage, label, second) => ({
  id,
  type: 'step',
  text: label,
  stage,
  source: 'local',
  createdAt: `2026-11-26T00:00:${String(second).padStart(2, '0')}Z`,
})

test('pipeline marks passed stages, the current stage, loop rounds and rechecks', () => {
  const events = [
    step(1, 'DETECT', '개인정보 검출 중', 0),
    step(2, 'MATCH_RULES', '허용 설정 적용 중', 1),
    step(3, 'NEEDS', '필요한 정보 정리 중', 2),
    step(4, 'JUDGE', '답변 가능 여부 판단 중', 4),
    step(5, 'WRITE', '도움 요청문 작성 중', 5),
    step(6, 'GUARD', '누출 검사 중', 6),
    step(7, 'GUARD', '누출 검사 중', 8),
    step(8, 'FRONTIER', '외부 모델에 묻는 중 (1회차)', 9),
    step(9, 'JUDGE', '답변 가능 여부 판단 중', 12),
  ]
  const view = buildPipeline(events, run(), false)
  assert.equal(view.current, 'JUDGE')
  assert.equal(view.stages.JUDGE.state, 'active')
  assert.equal(view.stages.FRONTIER.state, 'done')
  assert.equal(view.stages.FRONTIER.ms, 3000)
  assert.equal(view.stages.GUARD.ms, 3000)
  assert.equal(view.stages.CONSENT.state, 'idle')
  assert.equal(view.loops, 2)
  assert.equal(view.rechecks, 1)
  assert.equal(stageElapsed(view.stages.JUDGE, Date.parse('2026-11-26T00:00:15Z')), 4000) // 1회차 1s + 진행 중 3s
})

test('pipeline shows consent waiting, then the error stage after a failure', () => {
  const events = [
    step(1, 'JUDGE', '답변 가능 여부 판단 중', 0),
    step(2, 'CONSENT', '공개 동의를 기다리는 중', 1),
  ]
  assert.equal(buildPipeline(events, run(), true).stages.CONSENT.state, 'waiting')
  const failed = buildPipeline(
    [...events, step(3, 'WRITE', '도움 요청문 작성 중', 3)],
    run({ status: 'finished', errorCode: 'MODEL_RESPONSE_INVALID', errorStage: 'REWRITE' }),
    false,
  )
  assert.equal(failed.stages.WRITE.state, 'error')
  assert.equal(failed.stages.CONSENT.state, 'done')
  assert.equal(failed.current, 'WRITE')
})

test('pipeline marks the stopped stage and maps demo labels without a stage', () => {
  const view = buildPipeline(
    [
      { ...step(1, undefined, '개인정보 검출 중', 0) },
      { ...step(2, undefined, '외부 모델에 묻는 중 (1회차)', 2) },
      { ...step(3, undefined, '임시 메모 정리 중', 3) },
      {
        id: 4,
        type: 'done',
        text: '실행 종료',
        source: 'local',
        createdAt: '2026-11-26T00:00:05Z',
      },
    ],
    run({ status: 'finished', endReason: 'stopped' }),
    false,
  )
  assert.equal(view.stages.DETECT.state, 'done')
  assert.equal(view.stages.FRONTIER.state, 'stopped')
  assert.equal(view.stages.FRONTIER.ms, 3000)
})

test('stats fold small end reasons into other and format shares and costs', () => {
  const outcomes = [
    { reason: 'call_limit', count: 1 },
    { reason: 'info_enough', count: 10 },
    { reason: 'regen_limit', count: 2 },
    { reason: 'error', count: 1 },
    { reason: 'stopped', count: 1 },
  ]
  assert.deepEqual(foldOutcomes(outcomes), [
    { reason: 'info_enough', count: 10 },
    { reason: 'regen_limit', count: 2 },
    { reason: 'call_limit', count: 1 },
    { reason: 'other', count: 2 },
  ])
  assert.equal(foldOutcomes(outcomes.slice(0, 4)).length, 4)
  assert.equal(percent(13, 26), 50)
  assert.equal(percent(1, 0), 0)
  assert.equal(formatCost(0.0172239), '$0.0172')
  assert.equal(formatCost(1.234), '$1.23')
})

test('rechecks count only extra guard passes within the same request draft', () => {
  // 요청문을 쓰는 도중 중지된 회차는 검사가 없어도 다른 회차의 재검사를 깎지 않는다
  const view = buildPipeline(
    [
      step(1, 'WRITE', '도움 요청문 작성 중', 0),
      step(2, 'GUARD', '누출 검사 중', 1),
      step(3, 'GUARD', '누출 검사 중', 2),
      step(4, 'FRONTIER', '외부 모델에 묻는 중 (1회차)', 3),
      step(5, 'JUDGE', '답변 가능 여부 판단 중', 5),
      step(6, 'WRITE', '도움 요청문 작성 중', 6),
    ],
    run({ status: 'finished', endReason: 'stopped', endedAt: '2026-11-26T00:00:09Z' }),
    false,
  )
  assert.equal(view.rechecks, 1)
  assert.equal(view.stages.WRITE.state, 'stopped')
})

test('a stage left open without a terminal event is closed at the run end time', () => {
  const events = [
    step(1, 'JUDGE', '답변 가능 여부 판단 중', 0),
    step(2, 'ANSWER', '최종 답변 생성 중', 2),
  ]
  const closed = buildPipeline(
    events,
    run({ status: 'finished', endReason: 'info_enough', endedAt: '2026-11-26T00:00:07Z' }),
    false,
  )
  assert.equal(closed.stages.ANSWER.state, 'done')
  assert.equal(closed.stages.ANSWER.ms, 5000)
  assert.equal(closed.stages.JUDGE.ms, 2000)
  // 종료 시각도 모르면 머문 시간은 알 수 없다
  const unknown = buildPipeline(events, run({ status: 'finished', endedAt: null }), false)
  assert.equal(unknown.stages.ANSWER.ms, null)
  assert.equal(stageElapsed({ ...closed.stages.JUDGE, state: 'active', enteredAt: null }, 0), null)
})

test('stage results attach to their stage with the judge round and never become log lines', () => {
  const item = { pdId: 3, text: '27세', category: 2 }
  let value = applyEvent(state(), 'stage_result', { stage: 'DETECT', items: [item] }, 2)
  value = applyEvent(value, 'stage_result', { stage: 'NEEDS', needs: ['경력'] }, 3)
  value = applyEvent(
    value,
    'stage_result',
    { stage: 'JUDGE', enough: false, need: ['경력'], needConsent: false, consentItems: [] },
    4,
  )
  value = applyEvent(
    value,
    'stage_result',
    { stage: 'GUARD', attempt: 1, passed: false, hits: [item], createdAt: '2026-12-01T00:00:00Z' },
    5,
  )
  value = applyEvent(
    value,
    'stage_result',
    { stage: 'JUDGE', enough: true, need: [], needConsent: false, consentItems: [] },
    6,
  )
  assert.deepEqual(
    value.outputs.map((o) => [o.stage, o.loop]),
    [
      ['DETECT', 0],
      ['NEEDS', 0],
      ['JUDGE', 1],
      ['GUARD', 1],
      ['JUDGE', 2],
    ],
  )
  assert.equal(value.outputs[3].hits[0].text, '27세')
  assert.equal('createdAt' in value.outputs[3], false)
  assert.equal(value.events.length, 0)
  // 재생으로 같은 이벤트가 다시 와도 한 번만 남고, 모르는 단계는 무시한다
  assert.deepEqual(applyEvent(value, 'stage_result', { stage: 'DETECT', items: [] }, 2), value)
  assert.deepEqual(applyEvent(value, 'stage_result', { stage: 'ANSWER' }, 9), value)
})

test('guard checks group per outgoing request and judges know how many queries came before', async () => {
  const { guardRounds, answeredBefore } = await import('../src/monitor/stageRounds.ts')
  const item = { pdId: 34, text: '가상질환', category: 1 }
  const guard = (id, loop, attempt, passed) => ({
    id,
    loop,
    stage: 'GUARD',
    attempt,
    passed,
    hits: passed ? [] : [item],
  })
  // 판단 1 → 차단·통과(1회차) / 판단 2 → 동의 후 차단·통과(2회차) / 판단 3 → 차단(진행 중)
  const outputs = [
    { id: 1, loop: 0, stage: 'NEEDS', needs: [] },
    guard(2, 1, 1, false),
    guard(3, 1, 2, true),
    guard(4, 2, 1, false),
    guard(5, 2, 2, true),
    guard(6, 3, 1, false),
  ]
  const rounds = guardRounds(outputs)
  assert.deepEqual(
    rounds.map((r) => [r.loop, r.round, r.checks.map((c) => c.attempt)]),
    [
      [1, 1, [1, 2]],
      [2, 2, [1, 2]],
      [3, null, [1]],
    ],
  )
  assert.deepEqual(
    [1, 2, 3].map((loop) => answeredBefore(rounds, loop)),
    [0, 1, 2],
  )
})
