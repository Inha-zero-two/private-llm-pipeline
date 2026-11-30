// API-13 답변 평가

import { api } from '../backend/remote.ts'
import type { Rating } from './types.ts'

export const feedbackApi = {
  rate: (runId: number, rating: Rating) => api<Rating>('PUT', `/api/runs/${runId}/rating`, rating),
  clearRating: (runId: number) => api<null>('DELETE', `/api/runs/${runId}/rating`),
}
