import assert from 'node:assert/strict'
import { test } from 'node:test'
import { DEFAULT_PANELS, panelSizes, readPanelPreferences } from '../src/layout/panelSizes.ts'

test('wide saved panels still leave usable chat space after shrinking the window', () => {
  for (const viewport of [1101, 1280, 1440, 1920]) {
    const sizes = panelSizes(viewport, true, true, {
      sidebar: 420,
      comparison: 800,
      pipeline: null,
    })
    assert(viewport - sizes.sidebar - sizes.right >= 360)
    assert(sizes.sidebar >= 180 && sizes.sidebar <= 420)
    assert(sizes.right >= 260 && sizes.right <= 800)
  }
  const expanded = panelSizes(1920, true, true, { sidebar: 420, comparison: 800, pipeline: null })
  assert.equal(expanded.sidebar, 420)
  assert.equal(expanded.right, 800)
})

test('stacked or disabled comparison does not constrain the sidebar width', () => {
  assert.equal(
    panelSizes(1000, true, true, { sidebar: 420, comparison: 800, pipeline: null }).sidebar,
    420,
  )
  assert.equal(
    panelSizes(1280, true, false, { sidebar: 420, comparison: 800, pipeline: null }).sidebar,
    420,
  )
  assert.equal(panelSizes(1280, true, true, DEFAULT_PANELS).sidebar, 196)
})

test('invalid saved widths fall back without breaking layout', () => {
  assert.deepEqual(readPanelPreferences('{broken'), DEFAULT_PANELS)
  assert.deepEqual(readPanelPreferences('{"sidebar":-100,"comparison":"large"}'), DEFAULT_PANELS)
  const widths = panelSizes(
    1280,
    true,
    true,
    readPanelPreferences('{"sidebar":10000,"comparison":10000}'),
  )
  assert(1280 - widths.sidebar - widths.right >= 360)
})

test('presentation pipeline panel has its own wider range and saved width', () => {
  const saved = { sidebar: 196, comparison: 300, pipeline: null }
  const initial = panelSizes(1920, true, true, saved, 'pipeline')
  assert.equal(initial.right, 760)
  assert(initial.right > panelSizes(1920, true, true, saved).right)
  // 비교 패널 너비를 바꿔도 파이프라인 너비는 따로 기억한다
  const wide = panelSizes(1920, true, true, { ...saved, pipeline: 1000 }, 'pipeline')
  assert.equal(wide.right, 1000)
  for (const viewport of [1101, 1280, 1440]) {
    const sizes = panelSizes(viewport, true, true, { ...saved, pipeline: 1100 }, 'pipeline')
    assert(viewport - sizes.sidebar - sizes.right >= 360)
    assert(sizes.right >= 380)
  }
  assert.deepEqual(readPanelPreferences('{"pipeline":520}'), {
    sidebar: null,
    comparison: null,
    pipeline: 520,
  })
})
