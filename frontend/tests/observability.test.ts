import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import {
  createGrafanaReveal,
  logsInterval,
  metricsInterval,
} from '../src/features/observability/model'
import { $responses, clearCache, loadFx } from '../src/shared/api/model'
import { $commands } from '../src/shared/api/commands'
import { AlertTelegramChannel } from '../src/pages/observability/Alerts'

test('query intervals enforce API units and bounds', () => {
  const start = '2026-11-12T00:00:00Z',
    end = '2026-11-12T01:00:00Z'
  assert.equal(logsInterval(start, end).end - logsInterval(start, end).start, 3600000000000)
  assert.equal(metricsInterval(start, end, 60).end - metricsInterval(start, end, 60).start, 3600)
  assert.throws(() => logsInterval(start, '2026-11-12T02:00:00Z'))
  assert.throws(() => metricsInterval(start, end, 1))
  assert.throws(() => metricsInterval(start, '2026-11-14T00:00:00Z', 3600))
})
test('Grafana plaintext never enters shared command/cache state and late response cannot reopen a closed reveal', async () => {
  const original = globalThis.fetch,
    model = createGrafanaReveal()
  let resolve!: (r: Response) => void
  try {
    globalThis.fetch = async () =>
      new Promise<Response>((done) => {
        resolve = done
      })
    model.reveal('/test-grafana')
    model.clear()
    resolve(
      new Response(
        JSON.stringify({ url: 'http://10.0.0.1', username: 'admin', password: 'synthetic-late' }),
      ),
    )
    await new Promise((done) => setTimeout(done, 0))
    assert.equal(model.$credentials.getState(), null)
    globalThis.fetch = async () =>
      new Response(
        JSON.stringify({
          url: 'http://10.0.0.1',
          username: 'admin',
          password: 'synthetic-current',
        }),
      )
    model.reveal('/test-grafana')
    await new Promise((done) => setTimeout(done, 0))
    assert.equal(model.$credentials.getState()?.username, 'admin')
    assert.ok(
      !JSON.stringify([$responses.getState(), $commands.getState()]).includes('synthetic-current'),
    )
    clearCache()
    assert.equal(model.$credentials.getState(), null)
  } finally {
    model.dispose()
    globalThis.fetch = original
  }
})

test('native Telegram delivery toggle reports paused, pending and failed states without a token form', async () => {
  const original = globalThis.fetch
  try {
    for (const [enabled, pending, error, status, action] of [
      [true, false, null, 'Telegram-уведомления включены.', 'Приостановить уведомления'],
      [false, false, null, 'Telegram-уведомления приостановлены.', 'Включить уведомления'],
      [false, true, null, 'Применяется приостановка уведомлений…', 'Приостановить уведомления'],
      [
        false,
        false,
        'apply-failed',
        'Не удалось применить изменение.',
        'Приостановить уведомления',
      ],
    ] as const) {
      clearCache()
      globalThis.fetch = async () =>
        Response.json({
          mode: 'alertmanager',
          configured: true,
          revision: 3,
          enabled,
          pending,
          error,
          botUsername: null,
          usesProxy: false,
        })
      await loadFx('/observability/alert-channels/telegram')
      const html = renderToStaticMarkup(createElement(AlertTelegramChannel))
      assert.ok(html.includes(status))
      assert.ok(html.includes(action))
      assert.ok(html.includes('Сбор метрик и проверка правил продолжаются.'))
      assert.equal((html.match(/<button/g) ?? []).length, 1)
      assert.ok(!html.includes('<form'))
      assert.ok(!html.includes('name="token"'))
      assert.equal(html.includes('disabled=""'), pending)
    }
  } finally {
    globalThis.fetch = original
    clearCache()
  }
})

test('an unconfigured legacy Telegram channel retains setup without a delivery toggle', async () => {
  const original = globalThis.fetch
  try {
    globalThis.fetch = async () =>
      Response.json({
        mode: 'legacy',
        configured: false,
        revision: 0,
        enabled: false,
        pending: false,
        error: null,
        botUsername: null,
        usesProxy: false,
      })
    await loadFx('/observability/alert-channels/telegram')
    const html = renderToStaticMarkup(createElement(AlertTelegramChannel))
    assert.ok(html.includes('Telegram-уведомления не настроены.'))
    assert.ok(html.includes('name="token"'))
    assert.ok(html.includes('Подключить бота'))
    assert.ok(!html.includes('Включить уведомления'))
  } finally {
    globalThis.fetch = original
    clearCache()
  }
})
