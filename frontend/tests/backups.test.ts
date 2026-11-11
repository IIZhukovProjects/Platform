import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  verifiedCopies,
  deletingLastCopy,
  canRestore,
  jobActive,
  backupWarningText,
} from '../src/features/backups/model'
test('only verified copies count toward last-copy deletion and restore safety', () => {
  const copies = { local: 'verified', remote: 'failed', s3: 'expired' }
  assert.deepEqual(verifiedCopies({ copies }), ['local'])
  assert.equal(deletingLastCopy({ copies }, 'local'), true)
  assert.equal(deletingLastCopy({ copies }, 'remote'), false)
  assert.equal(deletingLastCopy({ copies: { ...copies, s3: 'verified' } }, 'local'), false)
  assert.equal(canRestore({ copies, status: 'degraded' }), true)
  assert.equal(canRestore({ copies, status: 'expired' }), false)
  assert.equal(canRestore({ copies: { local: 'pending' }, status: 'ready' }), false)
})
test('unknown outcome is terminal for polling and never treated as active or success', () => {
  assert.equal(jobActive('queued'), true)
  assert.equal(jobActive('running'), true)
  for (const s of ['failed', 'succeeded', 'cancelled', 'outcome-unknown'])
    assert.equal(jobActive(s), false)
})

test('server warnings name the actual destination; unknown warnings remain visible', () => {
  const raw = 'Backup destination target-1 shares a VPS with data; loss of that VPS can lose both'
  assert.match(backupWarningText(raw, [{ id: 'target-1', name: 'Local disk' }]), /Local disk/)
  assert.equal(backupWarningText('New server warning'), 'New server warning')
})
