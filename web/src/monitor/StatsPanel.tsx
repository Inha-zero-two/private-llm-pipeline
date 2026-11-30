import { useState } from 'react'
import { END_REASONS } from '../components/monitoring'
import { formatMs } from './pipeline'
import { foldOutcomes, formatCost, percent, type RunStats } from './stats'
import { REASON_LABEL } from '../feedback/types'
import styles from './Monitor.module.css'

const OUTCOME_LABELS: Record<string, string> = {
  ...Object.fromEntries(Object.entries(END_REASONS).map(([key, v]) => [key, v.label])),
  error: '오류 종료',
  consent_denied: '공개 거부 (과거 기록)',
  unknown: '사유 미제공',
  other: '기타',
}

type StatsTab = 'protection' | 'quality'

export function StatsPanel({
  stats,
  failed,
  demo,
}: {
  stats: RunStats | null
  failed: boolean
  demo: boolean
}) {
  const [tab, setTab] = useState<StatsTab>('protection')
  return (
    <section className={styles.stats} aria-label="전체 기록 통계">
      <header className={styles.statsHead}>
        <h2>
          전체 기록 통계
          <span className={styles.scope}>모든 채팅 누적</span>
        </h2>
        {!demo && stats && (
          <div className={styles.statsTabs} role="tablist" aria-label="통계 종류">
            {(
              [
                ['protection', '보호·운영'],
                ['quality', '답변 품질'],
              ] as const
            ).map(([value, label]) => (
              <button
                key={value}
                role="tab"
                id={`stats-${value}-tab`}
                aria-selected={tab === value}
                aria-controls="stats-panel"
                tabIndex={tab === value ? 0 : -1}
                onClick={() => setTab(value)}
                onKeyDown={(e) => {
                  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return
                  e.preventDefault()
                  const next: StatsTab =
                    e.key === 'Home'
                      ? 'protection'
                      : e.key === 'End'
                        ? 'quality'
                        : tab === 'protection'
                          ? 'quality'
                          : 'protection'
                  setTab(next)
                  document.getElementById(`stats-${next}-tab`)?.focus()
                }}
              >
                {label}
              </button>
            ))}
          </div>
        )}
        <span>
          {demo
            ? '데모는 서버 기록을 읽지 않습니다'
            : failed
              ? '통계를 불러오지 못했습니다'
              : stats
                ? `채팅 ${stats.chats}개 · 질문 ${stats.runs}개${stats.running ? ` · 진행 중 ${stats.running}` : ''}`
                : '불러오는 중'}
        </span>
      </header>
      {!demo && stats && (
        <div role="tabpanel" id="stats-panel" aria-labelledby={`stats-${tab}-tab`}>
          {tab === 'protection' ? <StatsBody stats={stats} /> : <QualityBody stats={stats} />}
        </div>
      )}
    </section>
  )
}

function StatsBody({ stats }: { stats: RunStats }) {
  const { privacy, consent } = stats
  const finished = stats.runs - stats.running
  const parts = [
    { key: 'local', label: '로컬에만 보관', value: privacy.keptLocal },
    { key: 'consent', label: '동의 후 공개', value: privacy.releasedByConsent },
    { key: 'setting', label: '설정으로 공개', value: privacy.releasedBySetting },
  ]
  const outcomes = foldOutcomes(stats.outcomes)
  const maxOutcome = Math.max(1, ...outcomes.map((o) => o.count))
  return (
    <>
      <dl className={styles.kpis}>
        <div>
          <dt>평균 실행 시간</dt>
          <dd>{stats.avgRunMs === null ? '—' : formatMs(stats.avgRunMs)}</dd>
        </div>
        <div>
          <dt>외부 질의</dt>
          <dd>
            {stats.frontierQueries}회
            {finished > 0 && (
              <small>종료된 실행당 {(stats.frontierQueries / finished).toFixed(1)}회</small>
            )}
          </dd>
        </div>
        <div>
          <dt>누출 검사 재작성</dt>
          <dd>{stats.regenerations}회</dd>
        </div>
        <div>
          <dt>외부 모델 비용</dt>
          <dd>{formatCost(stats.spentCost)}</dd>
        </div>
      </dl>
      <div className={styles.statCards}>
        <article className={styles.statCard} aria-label="개인정보 보호">
          <h3>개인정보 보호</h3>
          {privacy.detected ? (
            <>
              <p className={styles.hero}>
                {percent(privacy.keptLocal, privacy.detected)}
                <span>%</span>
              </p>
              <p className={styles.heroCaption}>
                검출 {privacy.detected}건 중 {privacy.keptLocal}건은 외부로 보내지 않음
              </p>
              <div
                className={styles.segments}
                role="img"
                aria-label={parts.map((p) => `${p.label} ${p.value}건`).join(', ')}
              >
                {parts.map(
                  (p) =>
                    p.value > 0 && (
                      <span
                        key={p.key}
                        data-part={p.key}
                        style={{ flexGrow: p.value }}
                        title={`${p.label} ${p.value}건 (${percent(p.value, privacy.detected)}%)`}
                      />
                    ),
                )}
              </div>
              <ul className={styles.legend}>
                {parts.map((p) => (
                  <li key={p.key} data-part={p.key}>
                    {p.label} <b>{p.value}</b>
                  </li>
                ))}
              </ul>
              <p className={styles.counterfactual}>
                질문 원문을 그대로 보냈다면 {privacy.detected}건 모두 외부로 전송
              </p>
            </>
          ) : (
            <p className={styles.statEmpty}>검출된 개인정보가 아직 없습니다.</p>
          )}
        </article>

        <article className={styles.statCard} aria-label="공개 동의 응답">
          <h3>공개 동의 응답</h3>
          {consent.categories.length ? (
            <ul className={styles.meters}>
              {consent.categories.map((c) => (
                <li key={c.category} title={`${c.label}: ${c.total}건 중 ${c.allowed}건 공개 허용`}>
                  <span>{c.label}</span>
                  <span className={styles.meter}>
                    <i style={{ width: `${percent(c.allowed, c.total)}%` }} />
                  </span>
                  <b>{percent(c.allowed, c.total)}%</b>
                  <small>
                    {c.allowed}/{c.total}
                  </small>
                </li>
              ))}
            </ul>
          ) : (
            <p className={styles.statEmpty}>응답한 동의 요청이 아직 없습니다.</p>
          )}
          <p className={styles.statNote}>
            항목별 공개 허용률 · 요청 {consent.requests}건
            {consent.cancelled ? ` · 취소 ${consent.cancelled}건` : ''}
            {consent.avgResponseMs !== null && ` · 평균 응답 ${formatMs(consent.avgResponseMs)}`}
          </p>
        </article>

        <article className={styles.statCard} aria-label="실행 종료 사유">
          <h3>종료 사유</h3>
          {outcomes.length ? (
            <ul className={styles.ranks}>
              {outcomes.map((o) => (
                <li
                  key={o.reason}
                  data-error={o.reason === 'error'}
                  title={`${OUTCOME_LABELS[o.reason] ?? o.reason} ${o.count}회 (${percent(o.count, finished)}%)`}
                >
                  <span>{OUTCOME_LABELS[o.reason] ?? `알 수 없음 (${o.reason})`}</span>
                  <b>{o.count}</b>
                  <span className={styles.rankBar}>
                    <i style={{ width: `${(o.count / maxOutcome) * 100}%` }} />
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            <p className={styles.statEmpty}>종료된 실행이 아직 없습니다.</p>
          )}
        </article>
      </div>
    </>
  )
}

/** 평가가 이보다 적으면 비율을 조심해서 읽으라고 알린다 */
const SMALL_SAMPLE = 5

function QualityBody({ stats }: { stats: RunStats }) {
  const { ratingUp, ratingDown, downReasons } = stats.quality
  const rated = ratingUp + ratingDown
  const maxReason = Math.max(1, ...downReasons.map((r) => r.count))
  const reasonLabel = (reason: string) =>
    reason === 'unspecified'
      ? '사유 미선택'
      : (REASON_LABEL[reason as keyof typeof REASON_LABEL] ?? reason)
  return (
    <div className={styles.statCards}>
      <article className={styles.statCard} aria-label="파이프라인 답변 평가">
        <h3>파이프라인 답변 평가</h3>
        {rated ? (
          <>
            <p className={styles.hero}>
              {percent(ratingUp, rated)}
              <span>% 👍</span>
            </p>
            <span
              className={styles.meter}
              data-kind="rating"
              title={`👍 ${ratingUp} · 👎 ${ratingDown}`}
            >
              <i style={{ width: `${percent(ratingUp, rated)}%` }} />
            </span>
            <p className={styles.heroCaption}>
              👍 {ratingUp} · 👎 {ratingDown}
              {rated < SMALL_SAMPLE && ' · 아직 표본이 적습니다'}
            </p>
          </>
        ) : (
          <p className={styles.statEmpty}>아직 평가가 없습니다.</p>
        )}
      </article>

      <article className={styles.statCard} aria-label="아쉬운 이유">
        <h3>👎 아쉬운 이유</h3>
        {downReasons.length ? (
          <ul className={styles.ranks}>
            {downReasons.map((r) => (
              <li key={r.reason} title={`${reasonLabel(r.reason)} ${r.count}건`}>
                <span>{reasonLabel(r.reason)}</span>
                <b>{r.count}</b>
                <span className={styles.rankBar}>
                  <i style={{ width: `${(r.count / maxReason) * 100}%` }} />
                </span>
              </li>
            ))}
          </ul>
        ) : (
          <p className={styles.statEmpty}>👎 평가가 없습니다.</p>
        )}
      </article>
    </div>
  )
}
