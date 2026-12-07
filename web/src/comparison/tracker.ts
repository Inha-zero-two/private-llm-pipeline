// 비교 상태 관리. 화면(React)과 상관없이 서버의 결과와 실시간 이벤트를 모은다.

import { createTextBuffer, nextFrame, type Schedule } from '../lib/textBuffer.ts'
import { comparisonApi } from './api.ts'
import type {
  ChatComparisons,
  ComparisonItem,
  ComparisonKind,
  ComparisonState,
  RunningComparison,
} from './types.ts'

/** 실시간 연결이 완전히 닫혔을 때 서버 상태를 다시 확인하기까지의 시간 */
const RECOVER_MS = 3000

const EMPTY: ComparisonState = { enabled: false, running: null, chats: {}, failedChats: {} }

function without<T>(record: Record<string, T>, key: string): Record<string, T> {
  return Object.fromEntries(Object.entries(record).filter(([k]) => k !== key))
}

/** schedule: 모아 둔 답변 토큰을 반영할 때. 기본은 다음 화면 프레임 */
export function createTracker(recoverMs = RECOVER_MS, schedule: Schedule = nextFrame) {
  let state = EMPTY
  const listeners = new Set<() => void>()
  let source: EventSource | null = null
  /** 받고 있는 실행의 아직 반영하지 않은 토큰 */
  let tokens: ReturnType<typeof createTextBuffer<ComparisonKind>> | null = null
  let timer: ReturnType<typeof setTimeout> | undefined
  /** 받고 있는 실행 */
  let following: RunningComparison | null = null
  /** 받고 있는 실행의 snapshot을 받았는지. 그 뒤로는 조회보다 실시간 이벤트가 최신이다 */
  let received = false

  const set = (patch: Partial<ComparisonState>) => {
    state = { ...state, ...patch }
    for (const listener of listeners) listener()
  }

  const updateChat = (chatId: string, fn: (chat: ChatComparisons) => ChatComparisons) => {
    const chat = state.chats[chatId] ?? { registered: true, items: [] }
    set({ chats: { ...state.chats, [chatId]: fn(chat) } })
  }

  const updateItem = (
    target: RunningComparison,
    kind: ComparisonKind,
    fn: (item: ComparisonItem) => ComparisonItem,
  ) =>
    updateChat(target.chatId, (chat) => ({
      ...chat,
      items: chat.items.map((i) => (i.runId === target.runId && i.kind === kind ? fn(i) : i)),
    }))

  const close = () => {
    clearTimeout(timer)
    tokens?.clear()
    tokens = null
    source?.close()
    source = null
    following = null
    received = false
  }

  /** 채팅별 최신 조회 번호. 뒤늦게 도착한 옛 조회 응답을 버리는 데 쓴다 */
  const loadSeq = new Map<string, number>()
  /** 화면에 열려 있는 채팅. 기능이 늦게 켜졌을 때 이 채팅을 불러온다 */
  let viewing: string | null = null

  const load = async (chatId: string) => {
    const seq = (loadSeq.get(chatId) ?? 0) + 1
    loadSeq.set(chatId, seq)
    const stale = () => loadSeq.get(chatId) !== seq
    let data: ChatComparisons
    try {
      data = await comparisonApi.chat(chatId)
    } catch {
      if (!stale()) set({ failedChats: { ...state.failedChats, [chatId]: true } })
      return
    }
    if (stale()) return
    let items = data.items
    if (following?.chatId === chatId && received) {
      // 조회하는 동안 실시간으로 받은 글을 옛 값으로 덮지 않는다
      const { runId } = following
      const live = (state.chats[chatId]?.items ?? []).filter((i) => i.runId === runId)
      items = [...items.filter((i) => i.runId !== runId), ...live]
    }
    set({
      chats: { ...state.chats, [chatId]: { ...data, items } },
      failedChats: without(state.failedChats, chatId),
    })
    const running = data.items.find((i) => i.status === 'running')
    if (running && !following) follow({ chatId, runId: running.runId })
  }

  const finish = (target: RunningComparison) => {
    // 끝난 실행의 받은 글은 버리지 않는다. 결과를 다시 불러오지 못해도 화면에 남는다
    tokens?.flush()
    close()
    set({ running: null })
    void load(target.chatId)
  }

  /** 연결이 완전히 닫혔을 때: 아직 진행 중이면 다시 붙고, 끝났으면 결과를 불러온다 */
  const recover = (target: RunningComparison) => {
    clearTimeout(timer)
    timer = setTimeout(() => {
      comparisonApi
        .status()
        .then(({ running }) => {
          if (following !== target) return
          if (running?.runId === target.runId) follow(target)
          else finish(target)
        })
        .catch(() => {
          if (following === target) recover(target)
        })
    }, recoverMs)
  }

  const follow = (target: RunningComparison) => {
    close()
    following = target
    set({ running: target })
    const events = new EventSource(comparisonApi.eventsUrl(target.runId))
    source = events
    // 토큰마다 구독자(화면 전체)를 깨우지 않고 프레임마다 두 모델 몫을 한 번에 반영한다 (#84)
    const buffer = createTextBuffer<ComparisonKind>(
      (texts) =>
        updateChat(target.chatId, (chat) => ({
          ...chat,
          items: chat.items.map((i) => {
            const text = i.runId === target.runId ? texts[i.kind] : undefined
            return text === undefined ? i : { ...i, answer: (i.answer ?? '') + text }
          }),
        })),
      schedule,
    )
    tokens = buffer
    const on = (name: string, handle: (data: never) => void) =>
      events.addEventListener(name, (e) => {
        if (source !== events) return
        // 다른 이벤트보다 먼저 온 토큰을 먼저 반영해 순서를 지킨다
        if (name !== 'token') buffer.flush()
        handle(JSON.parse((e as MessageEvent<string>).data) as never)
      })
    // 다시 연결되면 snapshot이 새로 온다. 이어 붙이지 않고 덮어쓴다
    on('snapshot', ({ items }: { items: ComparisonItem[] }) => {
      received = true
      updateChat(target.chatId, (chat) => ({
        ...chat,
        items: [...chat.items.filter((i) => i.runId !== target.runId), ...items],
      }))
    })
    on('token', ({ kind, text }: { kind: ComparisonKind; text: string }) => buffer.push(kind, text))
    on('result', (item: ComparisonItem) => updateItem(target, item.kind, () => item))
    on('done', () => finish(target))
    events.addEventListener('error', () => {
      // 끊기면 EventSource가 스스로 다시 붙는다. 완전히 닫혔을 때만 확인한다
      if (source === events && events.readyState === EventSource.CLOSED) recover(target)
    })
  }

  /** 서버의 상태를 확인하고, 진행 중인 비교가 있으면 받는다 */
  const sync = async () => {
    const { enabled, running } = await comparisonApi.status()
    const turnedOn = enabled && !state.enabled
    set({ enabled })
    // 꺼진 줄 알고 열었던 채팅은 불러오지 않았다. 진행 중인 비교가 있으면 아래에서 불러온다
    const runningChat = running ? String(running.chatId) : null
    if (turnedOn && viewing !== null && viewing !== runningChat) void load(viewing)
    if (!running || following?.runId === running.runId) return
    const target = { chatId: String(running.chatId), runId: running.runId }
    follow(target)
    await load(target.chatId)
  }

  return {
    get: () => state,
    subscribe: (listener: () => void) => {
      listeners.add(listener)
      return () => {
        listeners.delete(listener)
      }
    },
    sync,
    load,
    /** 화면에서 채팅을 열 때 부른다. 기능이 켜져 있으면 결과를 불러온다 */
    open: (chatId: string | null) => {
      viewing = chatId
      if (chatId !== null && state.enabled) void load(chatId)
    },
    /** 질문을 보내 실행 번호를 받은 뒤 부른다 */
    started: (chatId: string, runId: number) => {
      viewing = chatId
      if (!state.enabled) {
        // 처음 확인에 실패했을 수 있다. 꺼져 있으면 아무 일도 하지 않는다
        sync().catch(() => {})
        return
      }
      follow({ chatId, runId })
      void load(chatId)
    },
    retry: async (chatId: string, runId: number, kind: ComparisonKind) => {
      await comparisonApi.retry(runId, kind)
      follow({ chatId, runId })
    },
    /** 진행 중인 비교를 중지한다. 이미 끝났으면(409) done이 상태를 정리한다 */
    stop: () => {
      if (state.running) comparisonApi.stop(state.running.runId).catch(() => {})
    },
    /** 삭제한 채팅의 결과를 지운다. 진행 중이었으면 done까지 받는다 */
    forget: (chatId: string) => set({ chats: without(state.chats, chatId) }),
    close,
  }
}
