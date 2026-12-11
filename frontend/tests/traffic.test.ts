import { test } from 'node:test'
import assert from 'node:assert/strict'
import { MAX_IMPORT_BYTES, validateImportSize } from '../src/entities/traffic/import'

test('proxy import enforces the server byte limit, including non-ASCII YAML', () => {
  assert.equal(validateImportSize(' '.repeat(10)), 'Выберите файл или вставьте конфигурацию')
  assert.equal(validateImportSize('a'.repeat(MAX_IMPORT_BYTES)), null)
  assert.ok(validateImportSize('a'.repeat(MAX_IMPORT_BYTES + 1)))
  assert.equal(validateImportSize('я'.repeat(MAX_IMPORT_BYTES / 2)), null)
  assert.ok(validateImportSize('я'.repeat(MAX_IMPORT_BYTES / 2 + 1)))
})

import { validateRouting } from '../src/entities/traffic/options'
import type { Backend, ProxyRoute } from '../src/entities/traffic/types'
const baseRoute: ProxyRoute = {
  id: 'r',
  hostname: 'example.test',
  pathPrefix: '/api/',
  backendPoolId: 'b',
  tls: 'automatic',
}
const baseBackend: Backend = {
  id: 'b',
  projectId: 'p',
  applicationId: 'a',
  environmentId: 'e',
  serviceId: 's',
  algorithm: 'round_robin',
  replicas: [
    { id: 'primary', vpsId: 'v1', port: 8080, weight: 1, state: 'ready' },
    { id: 'backup', vpsId: 'v2', port: 8080, weight: 1, state: 'ready', backup: true },
  ],
}
test('backup upstream requires a ready primary while legacy pools remain valid', () => {
  assert.equal(validateRouting({ backends: [baseBackend], routes: [baseRoute] }), null)
  for (const state of ['draining', 'disabled'] as const)
    assert.ok(
      validateRouting({
        backends: [
          {
            ...baseBackend,
            replicas: baseBackend.replicas.map((r) => (r.backup ? r : { ...r, state })),
          },
        ],
        routes: [],
      }),
    )
  assert.equal(validateRouting({ backends: [{ ...baseBackend, replicas: [] }], routes: [] }), null)
})
test('advanced routing validates prefix, methods and bounded integer limits', () => {
  const valid = {
    ...baseRoute,
    stripPrefix: true,
    retryNonIdempotent: true,
    allowedMethods: ['GET', 'POST'] as const,
    maxBodyBytes: 64 * 1024 ** 2,
    upstreamTimeoutSeconds: 300,
  }
  const validate = (change: Partial<ProxyRoute> = {}) =>
    validateRouting({
      backends: [],
      routes: [{ ...valid, allowedMethods: [...valid.allowedMethods], ...change }],
    })
  assert.equal(validate(), null)
  assert.ok(validate({ pathPrefix: '/api' }))
  assert.ok(validate({ allowedMethods: [] }))
  assert.ok(validate({ allowedMethods: ['GET', 'GET'] }))
  for (const limit of [0, -1, 0.5, 64 * 1024 ** 2 + 1]) assert.ok(validate({ maxBodyBytes: limit }))
  for (const limit of [0, -1, 0.5, 301]) assert.ok(validate({ upstreamTimeoutSeconds: limit }))
  assert.equal(
    validate({ maxBodyBytes: null, upstreamTimeoutSeconds: null, allowedMethods: null }),
    null,
  )
})
