/** 반영을 예약하고, 예약을 취소하는 함수를 돌려준다 */
export type Schedule = (run: () => void) => () => void

/** 다음 화면 프레임에 반영한다. 프레임이 없는 환경(테스트)은 짧은 타이머로 대신한다 */
export const nextFrame: Schedule = (run) => {
  if (typeof requestAnimationFrame === 'function') {
    const id = requestAnimationFrame(run)
    return () => cancelAnimationFrame(id)
  }
  const id = setTimeout(run, 16)
  return () => clearTimeout(id)
}

/**
 * 답변 토큰을 모아 두었다가 프레임마다 한 번만 반영한다.
 * 토큰마다 화면을 다시 그리면 대화가 길 때 메인 스레드가 밀려 페이지가 멈춘다 (#84).
 * 토큰이 아닌 이벤트를 처리하기 전에는 flush()로 남은 토큰을 먼저 반영해 순서를 지킨다.
 */
export function createTextBuffer<K extends string>(
  apply: (texts: Partial<Record<K, string>>) => void,
  schedule: Schedule = nextFrame,
) {
  let pending: Partial<Record<K, string>> = {}
  let empty = true
  let cancel: (() => void) | null = null

  const unschedule = () => {
    const c = cancel
    cancel = null
    c?.()
  }

  const flush = () => {
    unschedule()
    if (empty) return
    const texts = pending
    pending = {}
    empty = true
    apply(texts)
  }

  return {
    push(key: K, text: string) {
      pending[key] = (pending[key] ?? '') + text
      empty = false
      if (!cancel) cancel = schedule(flush)
    },
    flush,
    /** 반영하지 않고 버린다. 연결을 닫을 때 쓴다 */
    clear() {
      unschedule()
      pending = {}
      empty = true
    },
  }
}
