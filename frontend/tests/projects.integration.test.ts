import { test } from 'node:test'
import assert from 'node:assert/strict'
import type {
  Application,
  Project,
  Repository,
  Service,
  SyncJob,
} from '../src/entities/catalog/types'
const base = process.env.TEST_API_URL
class CatalogClient {
  cookie = ''
  csrf = ''
  async call<T = any>(
    path: string,
    method = 'GET',
    body?: unknown,
    revision?: number,
    csrf = this.csrf,
  ) {
    const response = await fetch(base + '/api/v1' + path, {
      method,
      headers: {
        Cookie: this.cookie,
        'X-CSRF-Token': csrf,
        ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
        ...(revision === undefined ? {} : { 'If-Match': '"' + revision + '"' }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    const text = await response.text(),
      data = text ? (JSON.parse(text) as T) : (undefined as T)
    const cookie = response.headers.get('set-cookie')
    if (cookie) this.cookie = cookie.split(';')[0]
    return { status: response.status, data }
  }
  async login(login: string) {
    const r = await this.call('/auth/login', 'POST', { login, password: 'PlatformDemo2026!' })
    assert.equal(r.status, 200)
    this.csrf = r.data.session.csrfToken
  }
  async read<T>(path: string) {
    const r = await this.call<T>(path)
    assert.equal(r.status, 200, JSON.stringify(r.data))
    return r.data
  }
  async wait(seed: SyncJob) {
    let current = seed
    for (let i = 0; i < 30; i++) {
      current = await this.read<SyncJob>('/repository-syncs/' + seed.id)
      if (!['queued', 'running'].includes(current.status)) return current
      await new Promise((r) => setTimeout(r, 200))
    }
    throw new Error('SyncJob timeout: ' + current.id)
  }
}
test(
  'catalog through nginx: CRUD, scopes, revision, SHA cache/force, manual services and failed sync recovery',
  { skip: !base, timeout: 60000 },
  async () => {
    const safety = await fetch(base + '/api/v1/bootstrap')
    assert.equal(safety.headers.get('X-Platform-Mock'), 'true', 'Refusing to mutate a real API')
    assert.equal(safety.status, 401)
    const admin = new CatalogClient(),
      viewer = new CatalogClient()
    await admin.login('admin')
    await viewer.login('viewer')
    const projects = await admin.read<Project[]>('/projects')
    assert.ok(projects.some((p) => p.id === 'lectify'))
    assert.ok(projects.some((p) => p.id === 'prj_empty'))
    assert.deepEqual(
      (await viewer.read<Project[]>('/projects')).map((p) => p.id),
      ['lectify'],
    )
    assert.equal((await viewer.call('/projects/prj_empty')).status, 403)
    assert.equal((await viewer.call('/projects', 'POST', { name: 'forbidden' })).status, 403)
    assert.equal(
      (await admin.call('/projects', 'POST', { name: 'csrf' }, undefined, '')).status,
      403,
    )
    assert.deepEqual(await admin.read('/projects/prj_empty/applications'), [])
    const fixtures = await admin.read<Application[]>('/projects/lectify/applications'),
      normal = fixtures.find((a) => a.name === 'Lectify')!,
      frontend = fixtures.find((a) => a.name === 'Frontend')!,
      broken = fixtures.find((a) => a.name === 'Broken manifests')!
    assert.ok(normal && frontend && broken)
    assert.deepEqual(
      (await admin.read<any[]>('/applications/' + frontend.id + '/environments')).map(
        (e) => e.kind,
      ),
      ['prod'],
    )
    const services = await admin.read<Service[]>('/applications/' + normal.id + '/services'),
      manual = services.find((s) => s.source === 'manual')!,
      missing = services.find((s) => s.discoveryStatus === 'missing')!,
      manifest = services.find((s) => s.source === 'manifest' && s.discoveryStatus === 'present')!
    assert.ok(manual && missing && manifest)
    assert.equal(
      (
        await admin.call(
          '/services/' + manifest.id,
          'PATCH',
          { name: 'forbidden' },
          manifest.revision,
        )
      ).status,
      409,
    )
    assert.equal(
      (
        await viewer.call('/repositories/' + normal.repositoryId + '/sync', 'POST', {
          force: false,
        })
      ).status,
      403,
    )
    const normalRepo = await admin.read<Repository>('/repositories/' + normal.repositoryId)
    let accepted = await admin.call<SyncJob>(
      '/repositories/' + normal.repositoryId + '/sync',
      'POST',
      { force: false },
    )
    assert.equal(accepted.status, 202)
    assert.equal(typeof accepted.data.id, 'string')
    assert.equal('entities' in accepted.data, false)
    const cached = await admin.wait(accepted.data)
    assert.equal(cached.status, 'succeeded')
    assert.equal(cached.changed, false)
    assert.equal(cached.commit, normalRepo.lastCommit)
    accepted = await admin.call<SyncJob>('/repositories/' + normal.repositoryId + '/sync', 'POST', {
      force: true,
    })
    assert.equal(accepted.status, 202)
    const forced = await admin.wait(accepted.data)
    assert.equal(forced.status, 'succeeded')
    assert.equal(forced.changed, true)
    assert.equal(forced.force, true)
    const after = await admin.read<Service[]>('/applications/' + normal.id + '/services')
    assert.ok(after.some((s) => s.id === manual.id && s.source === 'manual'))
    assert.ok(after.some((s) => s.id === missing.id && s.discoveryStatus === 'missing'))
    const brokenPath = '/repositories/' + broken.repositoryId
    let errorRepo = await admin.read<Repository>(brokenPath)
    assert.equal(errorRepo.syncStatus, 'failed')
    assert.ok(errorRepo.syncError)
    assert.equal((await admin.call(brokenPath, 'PATCH', { ref: 'fixed' }, 999)).status, 412)
    const fixed = await admin.call<Repository>(
      brokenPath,
      'PATCH',
      { ref: 'fixed' },
      errorRepo.revision,
    )
    assert.equal(fixed.status, 200)
    let jobs = await admin.read<SyncJob[]>(brokenPath + '/syncs')
    let repaired = await admin.wait(jobs[0])
    assert.equal(repaired.status, 'succeeded')
    const successful = await admin.read<Repository>(brokenPath)
    assert.ok(successful.lastCommit)
    assert.equal(successful.syncError, null)
    assert.ok(
      (await admin.read<Service[]>('/applications/' + broken.id + '/services')).some(
        (s) => s.key === 'repaired',
      ),
    )
    // Restore the seed's erroneous ref and verify it cannot discard the successful commit/catalog.
    assert.equal(
      (await admin.call(brokenPath, 'PATCH', { ref: null }, successful.revision)).status,
      200,
    )
    jobs = await admin.read<SyncJob[]>(brokenPath + '/syncs')
    await admin.wait(jobs[0])
    errorRepo = await admin.read<Repository>(brokenPath)
    assert.equal(errorRepo.syncStatus, 'failed')
    assert.equal(errorRepo.lastCommit, successful.lastCommit)
    assert.ok(
      (await admin.read<Service[]>('/applications/' + broken.id + '/services')).some(
        (s) => s.key === 'repaired',
      ),
    )
    const suffix = Date.now().toString(36),
      created = await admin.call<Project>('/projects', 'POST', {
        name: 'Frontend ' + suffix,
        description: 'Catalog verification',
        labels: { purpose: 'test' },
      })
    assert.equal(created.status, 201)
    let project = created.data
    let application: Application | undefined
    try {
      assert.equal((await viewer.call('/projects/' + project.id)).status, 403)
      assert.equal(
        (await admin.call('/projects/' + project.id, 'PATCH', { description: 'stale' }, 999))
          .status,
        412,
      )
      const updated = await admin.call<Project>(
        '/projects/' + project.id,
        'PATCH',
        { name: 'Updated ' + suffix },
        project.revision,
      )
      assert.equal(updated.status, 200)
      project = updated.data
      assert.equal(project.revision, created.data.revision + 1)
      const payload = {
        name: 'Backend',
        repository: {
          provider: 'github',
          url: 'https://github.com/example/frontend-' + suffix,
          ref: null,
        },
        environments: ['prod'],
      }
      const added = await admin.call<Application>(
        '/projects/' + project.id + '/applications',
        'POST',
        payload,
      )
      assert.equal(added.status, 201)
      application = added.data
      assert.equal(
        (await admin.call('/projects/' + project.id + '/applications', 'POST', payload)).status,
        409,
      )
      assert.equal(
        (await admin.read<Application[]>('/projects/' + project.id + '/applications')).length,
        1,
      )
      assert.equal(
        (await admin.call('/projects/' + project.id, 'DELETE', undefined, project.revision)).status,
        409,
      )
      assert.equal(
        (
          await admin.call(
            '/applications/' + application.id,
            'PATCH',
            { environments: [] },
            application.revision,
          )
        ).status,
        422,
      )
      const changed = await admin.call<Application>(
        '/applications/' + application.id,
        'PATCH',
        { name: 'API', description: 'Shared services', environments: ['prod', 'test'] },
        application.revision,
      )
      assert.equal(changed.status, 200)
      application = changed.data
      const envs = await admin.read<any[]>('/applications/' + application.id + '/environments')
      assert.deepEqual(envs.map((e) => e.kind).sort(), ['prod', 'test'])
      const appJobs = await admin.read<SyncJob[]>(
        '/repositories/' + application.repositoryId + '/syncs',
      )
      await admin.wait(appJobs[0])
      const addedService = await admin.call<Service>(
        '/applications/' + application.id + '/services',
        'POST',
        {
          key: 'manual-check',
          name: 'Manual',
          sourcePath: 'services/manual',
          definition: { grpc: { enabled: true, port: 10021 } },
          labels: { team: 'platform' },
        },
      )
      assert.equal(addedService.status, 201)
      let service = addedService.data
      assert.equal(service.source, 'manual')
      assert.equal(service.manifestPath, null)
      assert.equal(
        (await admin.call('/services/' + service.id, 'PATCH', { name: 'stale' }, 999)).status,
        412,
      )
      const renamed = await admin.call<Service>(
        '/services/' + service.id,
        'PATCH',
        { name: 'Manual updated', sourcePath: null },
        service.revision,
      )
      assert.equal(renamed.status, 200)
      service = renamed.data
      assert.equal(service.sourcePath, null)
      const envServices = await Promise.all(
        envs.map((e) => admin.read<Service[]>('/environments/' + e.id + '/services')),
      )
      assert.deepEqual(
        envServices[0].map((s) => s.id).sort(),
        envServices[1].map((s) => s.id).sort(),
      )
      const rerun = await admin.call<SyncJob>(
        '/repositories/' + application.repositoryId + '/sync',
        'POST',
        { force: true },
      )
      await admin.wait(rerun.data)
      assert.equal(
        (await admin.read<Service[]>('/applications/' + application.id + '/services')).find(
          (s) => s.id === service.id,
        )?.name,
        'Manual updated',
      )
      assert.equal(
        (await admin.call('/services/' + service.id, 'DELETE', undefined, service.revision)).status,
        204,
      )
      assert.equal((await admin.call('/services/' + service.id)).status, 404)
    } finally {
      if (application) {
        const current = await admin.call<Application>('/applications/' + application.id)
        if (current.status === 200)
          assert.equal(
            (
              await admin.call(
                '/applications/' + application.id,
                'DELETE',
                undefined,
                current.data.revision,
              )
            ).status,
            204,
          )
      }
      const current = await admin.call<Project>('/projects/' + project.id)
      if (current.status === 200)
        assert.equal(
          (await admin.call('/projects/' + project.id, 'DELETE', undefined, current.data.revision))
            .status,
          204,
        )
    }
  },
)
