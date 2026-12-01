export type PanelPreferences = {
  sidebar: number | null
  comparison: number | null
  pipeline: number | null
}
export type PanelName = keyof PanelPreferences
/** 오른쪽에 붙는 패널. 기본 화면은 모델 비교, 발표 화면은 실행 파이프라인 */
export type RightPanel = Exclude<PanelName, 'sidebar'>

export const DEFAULT_PANELS: PanelPreferences = { sidebar: null, comparison: null, pipeline: null }
const MAIN_MIN = 360
export const PANEL_STORAGE_KEY = 'pipeline.panel-widths.v1'

/** 오른쪽 패널별 너비 범위. 파이프라인은 단계 결과가 붙어 비교 패널보다 넓게 시작한다 */
const RIGHT: Record<
  RightPanel,
  { min: number; max: number; initial: (viewport: number) => number }
> = {
  comparison: {
    min: 260,
    max: 800,
    initial: (viewport) => Math.min(360, Math.max(280, viewport * 0.27)),
  },
  pipeline: {
    min: 380,
    max: 1100,
    initial: (viewport) => Math.min(760, Math.max(440, viewport * 0.4)),
  },
}

export function readPanelPreferences(value: string | null): PanelPreferences {
  try {
    const parsed = JSON.parse(value ?? 'null') as Partial<PanelPreferences> | null
    const width = (name: PanelName) => {
      const result = parsed?.[name]
      return typeof result === 'number' && Number.isFinite(result) && result > 0 ? result : null
    }
    return {
      sidebar: width('sidebar'),
      comparison: width('comparison'),
      pipeline: width('pipeline'),
    }
  } catch {
    return { ...DEFAULT_PANELS }
  }
}

/** 경계가 맞닿아도 가운데 채팅 공간을 남긴다. 작은 화면의 오른쪽 패널은 기존처럼 아래로 배치한다. */
export function panelSizes(
  viewport: number,
  open: boolean,
  rightEnabled: boolean,
  preferred: PanelPreferences,
  panel: RightPanel = 'comparison',
) {
  const range = RIGHT[panel]
  const sideBySide = viewport > 1100 && rightEnabled
  const rightMin = range.min
  const sidebarMin = 180
  const wantedRight = Math.min(
    range.max,
    Math.max(rightMin, preferred[panel] ?? range.initial(viewport)),
  )
  const sidebarMax = Math.max(
    sidebarMin,
    Math.min(
      420,
      viewport <= 768 ? viewport - 48 : viewport - MAIN_MIN - (sideBySide ? wantedRight : 0),
    ),
  )
  const sidebar = Math.min(sidebarMax, Math.max(sidebarMin, preferred.sidebar ?? 196))
  const rightMax = Math.max(
    rightMin,
    Math.min(range.max, viewport - (open ? sidebar : 0) - MAIN_MIN),
  )
  const right = Math.min(rightMax, wantedRight)
  return { sidebar, right, sidebarMin, sidebarMax, rightMin, rightMax }
}
