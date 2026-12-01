// 답변 토큰을 프레임마다 모아 반영하는지 (#84)
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { remoteBackend } from '../src/backend/remote.ts'
import { createTextBuffer } from '../src/lib/textBuffer.ts'

function manualFrames() {
  const frames = new Set()
  return {
    frames,
    schedule: (run) => {
      frames.add(run)
      return () => frames.delete(run)
    },
    frame: () => {
      const runs = [...frames]
      frames.clear()
      for (const run of runs) run()
    },
  }
}

test('text buffer joins pieces per key and applies them once per frame', () => {
  const { frames, schedule, frame } = manualFrames()
  const applied = []
  const buffer = createTextBuffer((texts) => applied.push(texts), schedule)
  buffer.push('a', '가')
  buffer.push('a', '나')
  buffer.push('b', 'X')
  assert.equal(frames.size, 1)
  assert.deepEqual(applied, [])
  frame()
  assert.deepEqual(applied, [{ a: '가나', b: 'X' }])
  // 반영할 것이 없으면 아무것도 하지 않는다
  frame()
  buffer.flush()
  assert.equal(applied.length, 1)
})

test('flush applies at once and cancels the scheduled frame; clear drops', () => {
  const { frames, schedule } = manualFrames()
  const applied = []
  const buffer = createTextBuffer((texts) => applied.push(texts), schedule)
  buffer.push('a', '가')
  buffer.flush()
  assert.deepEqual(applied, [{ a: '가' }])
  assert.equal(frames.size, 0)
  buffer.push('a', '나')
  buffer.clear()
  assert.equal(frames.size, 0)
  buffer.flush()
  assert.equal(applied.length, 1)
  // 비운 뒤에도 다시 모을 수 있다
  buffer.push('a', '다')
  assert.equal(frames.size, 1)
})

// 파이프라인 답변 스트림 (API-06)

class FakeMessageEvent {
  constructor(data, id) {
    this.data = JSON.stringify(data)
    this.lastEventId = String(id)
  }
}
class FakeEventSource {
  static CLOSED = 2
  static latest
  listeners = new Map()
  readyState = 1
  lastId = 0
  constructor() {
    FakeEventSource.latest = this
  }
  addEventListener(name, listener) {
    this.listeners.set(name, listener)
  }
  close() {
    this.readyState = FakeEventSource.CLOSED
  }
  dispatch(name, data) {
    this.listeners.get(name)(new FakeMessageEvent(data, ++this.lastId))
  }
}

function attach(t) {
  const previous = Object.fromEntries(
    ['EventSource', 'MessageEvent', 'fetch'].map((key) => [
      key,
      Object.getOwnPropertyDescriptor(globalThis, key),
    ]),
  )
  t.after(() => {
    for (const [key, descriptor] of Object.entries(previous)) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor)
      else delete globalThis[key]
    }
  })
  Object.assign(globalThis, {
    EventSource: FakeEventSource,
    MessageEvent: FakeMessageEvent,
    fetch: async () => ({
      ok: true,
      text: async () => JSON.stringify({ runId: 2, status: 'finished', consents: [] }),
    }),
  })
  let current = {
    id: 'turn',
    question: 'q',
    running: true,
    step: null,
    frontier: [],
    consents: [],
    answer: '',
    notice: null,
    endReason: null,
  }
  let updates = 0
  const finished = []
  remoteBackend.attachRun(2, {
    update: (fn) => {
      updates++
      current = fn(current)
    },
    onConsent() {},
    onFinish: () => finished.push(current.answer),
  })
  return { source: FakeEventSource.latest, get: () => current, updates: () => updates, finished }
}

const nextTimer = () => new Promise((resolve) => setTimeout(resolve, 40))

test('answer tokens are joined into one update per frame', async (t) => {
  const run = attach(t)
  for (const text of ['안', '녕', '하', '세', '요']) run.source.dispatch('token', { text })
  assert.equal(run.get().answer, '')
  assert.equal(run.updates(), 0)
  await nextTimer()
  assert.equal(run.get().answer, '안녕하세요')
  assert.equal(run.updates(), 1)
})

test('tokens right before done are applied before the run finishes', (t) => {
  const run = attach(t)
  run.source.dispatch('token', { text: '마지막' })
  run.source.dispatch('token', { text: ' 글자' })
  run.source.dispatch('done', { endReason: 'info_enough', limited: null })
  assert.equal(run.get().answer, '마지막 글자')
  assert.equal(run.get().running, false)
  assert.deepEqual(run.finished, ['마지막 글자'])
})

test('tokens right before a server error are kept', (t) => {
  const run = attach(t)
  run.source.dispatch('token', { text: '중간까지' })
  run.source.dispatch('error', { code: 'INTERNAL_ERROR', message: 'failure' })
  assert.equal(run.get().answer, '중간까지')
  assert.equal(run.get().errorCode, 'INTERNAL_ERROR')
})

test('a step after tokens keeps the event order', (t) => {
  const run = attach(t)
  const seen = []
  run.source.dispatch('token', { text: '가' })
  const update = run.source.listeners.get('step')
  // step을 처리할 때는 이미 앞선 토큰이 반영되어 있어야 한다
  run.source.listeners.set('step', (event) => {
    update(event)
    seen.push(run.get().answer)
  })
  run.source.dispatch('step', { label: '다음 단계' })
  assert.deepEqual(seen, ['가'])
  assert.equal(run.get().step, '다음 단계')
})
