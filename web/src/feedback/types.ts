// 답변 평가(👍/👎)에서 쓰는 자료형

export type DownReason = 'inaccurate' | 'incomplete' | 'irrelevant' | 'other'

/** 파이프라인 최종 답변 평가. 👎일 때만 사유가 있다 */
export type Rating = { score: 1 | -1; reason: DownReason | null }

export const REASON_LABEL: Record<DownReason, string> = {
  inaccurate: '부정확함',
  incomplete: '정보 부족',
  irrelevant: '질문과 무관',
  other: '기타',
}
