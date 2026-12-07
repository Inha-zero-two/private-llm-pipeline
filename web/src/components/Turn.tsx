import { memo } from 'react'
import { elapsedLabel } from '@/backend/elapsed'
import { AnswerFeedback } from '@/feedback/AnswerFeedback'
import type { Rating } from '@/feedback/types'
import type { ConsentRecord, Turn as TurnData } from '@/types'
import { InfoIcon, ShieldIcon } from './icons'
import { Markdown } from './Markdown'
import styles from './Turn.module.css'

type Props = {
  turn: TurnData
  selected: boolean
  onSelect?: (runId: number) => void
  /** 답변 평가. 데모에는 없다 */
  onRate?: (runId: number, rating: Rating | null) => Promise<void>
}

// 내용이 바뀐 질문만 다시 그린다. 답변을 받는 동안 다른 질문은 그대로 둔다 (#84)
export const Turn = memo(function Turn({ turn, selected, onSelect, onRate }: Props) {
  const { runId } = turn
  return (
    <section className={styles.turn}>
      <div className={styles.user}>
        {onSelect && runId !== undefined ? (
          // <button>이면 브라우저가 드래그를 클릭으로 처리해 질문 글자를 선택할 수 없다.
          // 그래서 div로 두고, 글자를 드래그해 선택했을 때는 비교 답변을 바꾸지 않는다.
          <div
            role="button"
            tabIndex={0}
            className={styles.userBubble}
            data-selectable="true"
            aria-pressed={selected}
            title="이 질문의 비교 답변 보기"
            onClick={() => {
              if (!hasTextSelection()) onSelect(runId)
            }}
            onKeyDown={(e) => {
              if (e.target !== e.currentTarget || (e.key !== 'Enter' && e.key !== ' ')) return
              e.preventDefault()
              onSelect(runId)
            }}
          >
            {turn.question}
          </div>
        ) : (
          <div className={styles.userBubble}>{turn.question}</div>
        )}
      </div>

      <div className={styles.assistant}>
        {turn.consents.map((c, i) => (
          <ConsentLine key={i} record={c} />
        ))}

        {turn.running && turn.step && (
          <div className={styles.step} role="status">
            <span className={styles.spinner} aria-hidden="true" />
            <span className={styles.stepLabel}>{turn.step}</span>
          </div>
        )}

        {turn.answer && (
          <div className={styles.answer} data-streaming={turn.running}>
            <Markdown>{turn.answer}</Markdown>
          </div>
        )}

        {turn.notice && (
          <div className={styles.notice} data-kind={turn.notice.kind}>
            <InfoIcon size={16} />
            {turn.notice.text}
          </div>
        )}

        <ElapsedLine turn={turn} />

        {onRate && !turn.running && !turn.errorCode && turn.answer && (
          <AnswerFeedback turn={turn} onRate={onRate} />
        )}
      </div>
    </section>
  )
})

// 누르기 전에 있던 선택은 마우스를 누를 때 풀리므로, 클릭 시점에 남은 선택은 방금 드래그한 것이다
function hasTextSelection(): boolean {
  const selection = window.getSelection()
  return !!selection && !selection.isCollapsed && selection.toString().trim() !== ''
}

// 파이프라인이 답하는 데 걸린 시간. 비교 답변의 걸린 시간과 견주어 볼 수 있다
function ElapsedLine({ turn }: { turn: TurnData }) {
  if (turn.running) {
    // 데모에는 실행 ID가 없고 걸린 시간도 표시하지 않는다
    return turn.runId === undefined ? null : <div className={styles.elapsed}>생성 중</div>
  }
  if (!turn.elapsed) return null
  const state = turn.errorCode ? '오류 · ' : turn.endReason === 'stopped' ? '중지됨 · ' : ''
  return (
    <div className={styles.elapsed}>
      걸린 시간 {state}
      {elapsedLabel(turn.elapsed)}
    </div>
  )
}

// 공개 요청에 어떻게 답했는지 남긴다
function ConsentLine({ record }: { record: ConsentRecord }) {
  if (record.kind === 'cancelled') {
    return (
      <div className={styles.consent}>
        <div className={styles.consentHead}>
          <ShieldIcon size={15} />
          공개 요청이 취소되었습니다
        </div>
      </div>
    )
  }
  return (
    <div className={styles.consent}>
      <div className={styles.consentHead}>
        <ShieldIcon size={15} />
        공개 여부에 답했습니다
        <q className={styles.consentAnswer}>{record.answer}</q>
      </div>
      <ul className={styles.consentList}>
        {record.decisions.map((d) => (
          <li key={d.item.id} className={styles.consentItem} data-allow={d.allow}>
            <span className={styles.consentVerdict}>{d.allow ? '공개' : '비공개'}</span>
            {d.item.label} {d.item.text}
          </li>
        ))}
      </ul>
    </div>
  )
}
