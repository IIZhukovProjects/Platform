import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  latestSync,
  syncActive,
  syncOutcome,
  SyncProgress,
} from '../src/features/repository-sync/model'
import type { SyncJob } from '../src/entities/catalog/types'
const job = (
  id: string,
  status: SyncJob['status'],
  requestedAt = '2026-11-04T12:00:00Z',
  extra: Partial<SyncJob> = {},
): SyncJob => ({
  id,
  repositoryId: 'repository',
  status,
  requestedAt,
  finishedAt: null,
  commit: null,
  force: false,
  changed: false,
  error: null,
  warnings: [],
  ...extra,
})
test('queued and running are polled; failed, succeeded and superseded are terminal', () => {
  for (const status of ['queued', 'running'] as const)
    assert.equal(syncActive(job('x', status)), true)
  for (const status of ['failed', 'succeeded', 'superseded'] as const)
    assert.equal(syncActive(job('x', status)), false)
})
test('accepted job is visible before history catches up; newer automatic job replaces it', () => {
  const old = job('old', 'succeeded'),
    accepted = job('accepted', 'queued', '2026-11-04T12:01:00Z'),
    automatic = job('auto', 'running', '2026-11-04T12:02:00Z')
  assert.equal(latestSync([old], accepted)?.id, 'accepted')
  assert.equal(latestSync([automatic, old], accepted)?.id, 'auto')
  assert.equal(latestSync([]), undefined)
})
test('only a successful unchanged SHA is presented as a cache hit', () => {
  assert.match(syncOutcome(job('x', 'succeeded')), /кеш/)
  assert.doesNotMatch(syncOutcome(job('x', 'queued')), /кеш/)
  assert.doesNotMatch(syncOutcome(job('x', 'failed')), /кеш/)
  assert.doesNotMatch(syncOutcome(job('x', 'superseded')), /обновлён|завершено/)
})
test('forced successful scan is distinct from a normal update', () => {
  assert.equal(syncOutcome(job('x', 'succeeded', undefined, { changed: true })), 'Каталог обновлён')
  assert.equal(
    syncOutcome(job('x', 'succeeded', undefined, { changed: true, force: true })),
    'Принудительное сканирование завершено',
  )
})

test('terminal history on mount does not invalidate an unrelated page', () => {
  const progress = new SyncProgress()
  assert.equal(progress.observe(job('old', 'succeeded')), false)
  assert.equal(progress.observe(job('old', 'succeeded')), false)
})
test('an observed active job invalidates exactly once when it completes', () => {
  const progress = new SyncProgress()
  assert.equal(progress.observe(job('scan', 'queued')), false)
  assert.equal(progress.observe(job('scan', 'running')), false)
  assert.equal(progress.observe(job('scan', 'succeeded')), true)
  assert.equal(progress.observe(job('scan', 'succeeded')), false)
  assert.equal(progress.observe(job('next', 'running')), false)
  assert.equal(progress.observe(job('next', 'failed')), true)
})
