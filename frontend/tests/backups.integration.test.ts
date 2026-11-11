import { test } from 'node:test'
import assert from 'node:assert/strict'
import type {
  BackupArtifact,
  BackupPolicy,
  BackupTarget,
  DataCluster,
  DeploymentPlan,
  InfrastructureJob,
  DataResource,
} from '../src/entities/data/types'
const base = process.env.TEST_API_URL
class Client {
  cookie = ''
  csrf = ''
  async call<T = any>(
    path: string,
    method = 'GET',
    body?: unknown,
    revision?: number,
    key?: string,
    csrf = this.csrf,
  ) {
    const r = await fetch(base + '/api/v1' + path, {
      method,
      headers: {
        Cookie: this.cookie,
        'X-CSRF-Token': csrf,
        ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
        ...(revision === undefined ? {} : { 'If-Match': `"${revision}"` }),
        ...(key ? { 'Idempotency-Key': key } : {}),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    const cookie = r.headers.get('set-cookie')
    if (cookie) this.cookie = cookie.split(';')[0]
    return { status: r.status, data: (r.status === 204 ? undefined : await r.json()) as T }
  }
  async read<T>(path: string) {
    const r = await this.call<T>(path)
    assert.equal(r.status, 200)
    return r.data
  }
  async login(login: string) {
    const r = await this.call('/auth/login', 'POST', { login, password: 'PlatformDemo2026!' })
    assert.equal(r.status, 200)
    this.csrf = r.data.session.csrfToken
  }
  async job(seed: InfrastructureJob) {
    let j = seed
    for (let n = 0; n < 50; n++) {
      j = await this.read<InfrastructureJob>('/data-infra-jobs/' + j.id)
      if (!['queued', 'running'].includes(j.status)) return j
      await new Promise((r) => setTimeout(r, 50))
    }
    throw new Error('Job timeout')
  }
  async action(path: string, method = 'POST', body?: unknown, revision?: number) {
    const r = await this.call<InfrastructureJob>(path, method, body, revision, crypto.randomUUID())
    assert.equal(r.status, 202, JSON.stringify(r.data))
    return this.job(r.data)
  }
}
test(
  'backup exports mock: three destinations, schedule warnings, jobs, copy/delete-last and confirmed restore',
  { skip: !base, timeout: 60000 },
  async () => {
    const safety = await fetch(base + '/api/v1/bootstrap')
    assert.equal(safety.headers.get('X-Platform-Mock'), 'true', 'Refusing real API mutations')
    const a = new Client(),
      v = new Client()
    await a.login('admin')
    await v.login('viewer')
    const clusters = await a.read<DataCluster[]>('/data-clusters'),
      source = clusters.find((c) => c.name === 'Demo KV with backups')!,
      s3 = clusters.find((c) => c.name === 'Demo backup S3')!,
      draft = clusters.find((c) => c.name === 'Draft KV')!
    assert.ok(source && s3 && draft)
    const path = '/data-clusters/' + source.id,
      targets = await a.read<BackupTarget[]>('/backup-targets'),
      initial = await a.read<BackupArtifact[]>(path + '/backups')
    assert.equal(targets.length, 3)
    assert.ok(targets.some((t) => t.kind === 's3'))
    assert.equal(Object.values(initial[0].copies).filter((s) => s === 'verified').length, 3)
    const policy = (await a.read<BackupPolicy[]>(path + '/backup-policy'))[0]
    assert.equal(policy.keepLast, 3)
    assert.ok(policy.warnings.length)
    assert.equal((await v.call('/backup-targets')).status, 403)
    assert.equal(
      (await v.call(path + '/backups', 'POST', undefined, undefined, crypto.randomUUID())).status,
      403,
    )
    assert.equal((await a.call(path + '/backups', 'POST')).status, 422)
    assert.equal(
      (await a.call(path + '/backups', 'POST', undefined, undefined, crypto.randomUUID(), ''))
        .status,
      403,
    )
    const added = await a.call<BackupTarget>('/backup-targets', 'POST', {
      kind: 'vps',
      name: 'Smoke spare VPS',
      vpsId: targets.find((t) => t.kind === 'vps')!.vpsId,
      directory: 'smoke-copy',
    })
    assert.equal(added.status, 201)
    const bucket = (await a.read<DataResource[]>('/data-resources')).find(
      (r) => r.kind === 's3-bucket',
    )!
    const addedS3 = await a.call<BackupTarget>('/backup-targets', 'POST', {
      kind: 's3',
      name: 'Smoke S3 prefix',
      resourceId: bucket.id,
      prefix: 'smoke-backups',
    })
    assert.equal(addedS3.status, 201)
    assert.equal(addedS3.data.vpsId, null)
    assert.equal(
      (await a.call('/backup-targets/' + addedS3.data.id, 'DELETE', undefined, 999)).status,
      412,
    )
    assert.equal(
      (
        await a.call(
          '/backup-targets/' + addedS3.data.id,
          'DELETE',
          undefined,
          addedS3.data.revision,
        )
      ).status,
      200,
    )
    const values = {
      enabled: true,
      hour: 4,
      timezone: 'Europe/Moscow',
      keepLast: 2,
      targetIds: targets.map((t) => t.id),
    }
    const saved = await a.call<BackupPolicy>(path + '/backup-policy', 'PUT', values)
    assert.equal(saved.status, 200)
    assert.equal(saved.data.keepLast, 2)
    assert.ok(saved.data.warnings.length)
    assert.equal(
      (await a.call(path + '/backup-policy', 'PUT', { ...values, keepLast: 4 })).status,
      422,
    )
    assert.equal(
      (await a.call(path + '/backup-policy', 'PUT', { ...values, timezone: 'Invalid/Zone' }))
        .status,
      422,
    )
    assert.equal(
      (await a.call('/backup-targets/' + targets[0].id, 'DELETE', undefined, targets[0].revision))
        .status,
      409,
    )
    const key = crypto.randomUUID(),
      accepted = await a.call<InfrastructureJob>(
        path + '/backups',
        'POST',
        undefined,
        undefined,
        key,
      )
    assert.equal(accepted.status, 202)
    assert.equal(
      (await a.call<InfrastructureJob>(path + '/backups', 'POST', undefined, undefined, key)).data
        .id,
      accepted.data.id,
    )
    assert.equal((await a.job(accepted.data)).status, 'succeeded')
    let point = (await a.read<BackupArtifact[]>(path + '/backups')).find(
      (b) => b.sourceJobId === accepted.data.id,
    )!
    assert.ok(point)
    assert.equal(Object.values(point.copies).filter((v) => v === 'verified').length, 3)
    assert.equal(
      (await a.action('/backups/' + point.id + '/copies', 'POST', { targetId: added.data.id }))
        .status,
      'succeeded',
    )
    point = await a.read<BackupArtifact>('/backups/' + point.id)
    assert.equal(point.copies[added.data.id], 'verified')
    // Restore to the pre-existing empty KV, approve only the exact server plan.
    const proposed = await a.call<DeploymentPlan>(
      '/backups/' + point.id + '/restore-plans',
      'POST',
      {
        targetClusterId: draft.id,
        placement: { vpsIds: [], backupTargetIds: targets.map((t) => t.id) },
      },
    )
    assert.equal(proposed.status, 201, JSON.stringify(proposed.data))
    const plan = proposed.data
    assert.equal(plan.restoreBackupId, point.id)
    assert.ok(plan.assignments.length)
    assert.equal(
      (
        await a.call(
          '/data-placement-plans/' + plan.id + '/apply',
          'POST',
          { specHash: plan.specHash },
          999,
          crypto.randomUUID(),
        )
      ).status,
      412,
    )
    assert.equal(
      (
        await a.action(
          '/data-placement-plans/' + plan.id + '/apply',
          'POST',
          { specHash: plan.specHash },
          plan.revision,
        )
      ).status,
      'succeeded',
    )
    assert.equal((await a.read<DataCluster>('/data-clusters/' + draft.id)).phase, 'ready')
    for (const id of Object.keys(point.copies).slice(0, -1))
      assert.equal(
        (
          await a.action('/backups/' + point.id + '/copies', 'DELETE', {
            targetId: id,
            allowLast: false,
          })
        ).status,
        'succeeded',
      )
    point = await a.read<BackupArtifact>('/backups/' + point.id)
    const last = Object.entries(point.copies).find(([, s]) => s === 'verified')![0]
    const rejected = await a.action('/backups/' + point.id + '/copies', 'DELETE', {
      targetId: last,
      allowLast: false,
    })
    assert.ok(['failed', 'outcome-unknown'].includes(rejected.status))
    assert.match(rejected.error ?? '', /last verified copy/i)
    assert.equal((await a.read<BackupArtifact>('/backups/' + point.id)).copies[last], 'verified')
    if (rejected.status === 'outcome-unknown') {
      assert.equal(
        (
          await a.call('/data-infra-jobs/' + rejected.id + '/resolve', 'POST', {
            confirmName: source.name,
          })
        ).status,
        200,
      )
    }
    assert.equal(
      (
        await a.action('/backups/' + point.id + '/copies', 'DELETE', {
          targetId: last,
          allowLast: true,
        })
      ).status,
      'succeeded',
    )
    assert.equal((await a.read<BackupArtifact>('/backups/' + point.id)).status, 'expired')
    // Restore fixture schedule (old archived copies intentionally remain until mock reset).
    assert.equal(
      (
        await a.call(path + '/backup-policy', 'PUT', {
          enabled: policy.enabled,
          hour: policy.hour,
          timezone: policy.timezone,
          keepLast: policy.keepLast,
          targetIds: policy.targetIds,
        })
      ).status,
      200,
    )
    assert.equal(
      (await a.call('/backup-targets/' + added.data.id, 'DELETE', undefined, added.data.revision))
        .status,
      200,
    )
  },
)
