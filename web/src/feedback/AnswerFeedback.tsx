import { useState } from 'react'
import { ThumbDownIcon, ThumbUpIcon } from '@/components/icons'
import type { Turn } from '@/types'
import styles from './AnswerFeedback.module.css'
import { REASON_LABEL, type DownReason, type Rating } from './types'

type Props = {
  turn: Turn
  onRate: (runId: number, rating: Rating | null) => Promise<void>
}

/** 파이프라인 답변 아래: 👍/👎(👎이면 사유) */
export function AnswerFeedback({ turn, onRate }: Props) {
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const { runId, rating } = turn
  if (runId === undefined) return null

  const save = async (next: Rating | null) => {
    setSaving(true)
    setError(null)
    try {
      await onRate(runId, next)
    } catch (err) {
      setError(err instanceof Error ? err.message : '평가를 저장하지 못했습니다.')
    } finally {
      setSaving(false)
    }
  }
  const score = rating?.score ?? null
  const pickReason = (reason: DownReason) =>
    save({ score: -1, reason: rating?.reason === reason ? null : reason })

  return (
    <div className={styles.feedback}>
      <div className={styles.row}>
        <div className={styles.thumbs} role="group" aria-label="이 답변 평가">
          <button
            type="button"
            aria-pressed={score === 1}
            aria-label="좋은 답변"
            title="좋은 답변"
            disabled={saving}
            onClick={() => void save(score === 1 ? null : { score: 1, reason: null })}
          >
            <ThumbUpIcon size={15} />
          </button>
          <button
            type="button"
            aria-pressed={score === -1}
            aria-label="아쉬운 답변"
            title="아쉬운 답변"
            disabled={saving}
            onClick={() => void save(score === -1 ? null : { score: -1, reason: null })}
          >
            <ThumbDownIcon size={15} />
          </button>
        </div>
      </div>
      {score === -1 && (
        <div className={styles.reasons} role="group" aria-label="아쉬운 이유">
          <span>아쉬운 이유</span>
          {(Object.keys(REASON_LABEL) as DownReason[]).map((reason) => (
            <button
              key={reason}
              type="button"
              aria-pressed={rating?.reason === reason}
              disabled={saving}
              onClick={() => void pickReason(reason)}
            >
              {REASON_LABEL[reason]}
            </button>
          ))}
        </div>
      )}
      {error && (
        <p className={styles.error} role="alert">
          {error}
        </p>
      )}
    </div>
  )
}
