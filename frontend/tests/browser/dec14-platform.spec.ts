import { expect, test, type Page } from '@playwright/test'

async function login(page: Page) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
}

test('project observability links to Grafana and shows the five latest active alerts', async ({
  page,
}) => {
  await login(page)
  const telemetryRequests: string[] = []
  page.on('request', (request) => {
    const path = new URL(request.url()).pathname
    if (/\/observability\/(metrics|logs|traces|widgets)(?:\/|$)/.test(path))
      telemetryRequests.push(path)
  })
  await page.route('**/api/v1/projects/lectify/observability-zone', (route) =>
    route.fulfill({
      json: {
        projectId: 'lectify',
        zoneId: 'test',
        zoneName: 'Test',
        grafanaPublicUrl: 'https://grafana.example.test',
      },
    }),
  )
  await page.route('**/api/v1/projects/lectify/observability/grafana-links', (route) =>
    route.fulfill({
      json: {
        orgId: 31,
        explore: {
          metrics: 'https://grafana.example.test/explore?orgId=31&kind=metrics',
          logs: 'https://grafana.example.test/explore?orgId=31&kind=logs',
          traces: 'https://grafana.example.test/explore?orgId=31&kind=traces',
        },
      },
    }),
  )
  const alerts = Array.from({ length: 8 }, (_, index) => ({
    id: 'alert-' + index,
    name: 'Правило ' + index,
    enabled: true,
    state: index === 7 ? 'pending' : 'firing',
    severity: index === 6 ? 'info' : index === 5 ? 'warning' : 'critical',
    evaluation: 'ok',
    observedAt: new Date(100000 - index).toISOString(),
    firedAt: new Date(10000 + index).toISOString(),
    value: 83,
    grafanaUrl: index === 0 ? null : '/alerting/grafana/rule-' + index + '/view',
  }))
  await page.route('**/api/v1/projects/lectify/observability/active-alerts', (route) =>
    route.fulfill({ json: alerts }),
  )
  await page.goto('/projects/lectify/observability')
  const highlights = page.locator('.obs-attention-list li')
  await expect(highlights).toHaveCount(5)
  await expect(highlights.first()).toContainText('Правило 5')
  await expect(highlights.first()).toContainText('Предупреждение')
  await expect(highlights.first().getByRole('link')).toHaveAttribute(
    'href',
    'https://grafana.example.test/alerting/grafana/rule-5/view',
  )
  const links = page.getByRole('navigation', { name: 'Разделы наблюдаемости проекта' })
  await expect(links.getByRole('link', { name: /Метрики/ })).toHaveAttribute(
    'href',
    '/api/v1/projects/lectify/observability/grafana-links/metrics',
  )
  await expect(links.getByRole('link', { name: /Алерты/ })).toHaveAttribute(
    'href',
    'https://grafana.example.test/alerting/list?orgId=31',
  )
  await expect(page.getByText('Метрики проекта', { exact: true })).toHaveCount(0)
  expect(telemetryRequests).toEqual([])
})

test('configuration deletion is offered only for confirmed unused configurations and carries the revision', async ({
  page,
}) => {
  await login(page)
  const config = (id: string, status?: 'active' | 'unused') => ({
    id,
    status,
    canDelete: status === 'unused',
    revision: 3,
    projectId: 'lectify',
    serviceName: id,
    applicationName: 'Проверка',
    environmentName: 'prod',
  })
  let removed = false
  await page.route('**/api/v1/configurations', (route) =>
    route.fulfill({
      json: [
        config('used-config', 'active'),
        ...(!removed ? [config('unused-config', 'unused')] : []),
        config('older-config'),
      ],
    }),
  )
  await page.route('**/api/v1/configurations/unused-config', (route) => {
    expect(route.request().method()).toBe('DELETE')
    expect(route.request().headers()['if-match']).toBe('"3"')
    removed = true
    return route.fulfill({ status: 204 })
  })
  await page.goto('/configurations')
  await expect(page.getByRole('row', { name: /used-config.*Активная/ })).toHaveCount(1)
  await expect(page.getByRole('row', { name: /older-config/ })).toContainText('Не определён')
  const deleteButton = page.getByRole('button', { name: 'Удалить конфигурацию' })
  await expect(deleteButton).toHaveCount(1)
  await deleteButton.click()
  await page.getByRole('button', { name: 'Подтвердить' }).click()
  await expect(page.getByRole('row', { name: /unused-config/ })).toHaveCount(0)
})

test('Telegram notifications use the platform bot and show the selected project subscription', async ({
  page,
}) => {
  await login(page)
  await page.route('**/api/v1/me/alert-telegram', (route) =>
    route.fulfill({ json: { available: true, connected: true, botUsername: 'platform_test_bot' } }),
  )
  await page.route('**/api/v1/observability/projects', (route) =>
    route.fulfill({
      json: [
        { projectId: 'lectify', projectName: 'Lectify', assignment: null, alerts: [] },
        {
          projectId: 'another-project',
          projectName: 'Другой проект',
          assignment: null,
          alerts: [],
        },
      ],
    }),
  )
  const requests: string[] = []
  const updates: unknown[] = []
  let subscribed = false
  let releasesEnabled = false
  await page.route('**/api/v1/projects/*/observability/alerts/subscription', (route) => {
    const req = route.request()
    requests.push(new URL(req.url()).pathname.split('/')[4])
    if (req.method() === 'PUT') {
      const body = req.postDataJSON()
      updates.push(body)
      if (typeof body.enabled === 'boolean') subscribed = body.enabled
      if (typeof body.releasesEnabled === 'boolean') releasesEnabled = body.releasesEnabled
    }
    return route.fulfill({
      json: {
        available: true,
        connected: true,
        botUsername: 'platform_test_bot',
        subscribed,
        releasesEnabled,
      },
    })
  })
  await page.goto('/profile/telegram')
  await expect(page.getByRole('heading', { name: 'Уведомления в Telegram' })).toBeVisible()
  await expect(page.getByText('Уведомления включены · @platform_test_bot.')).toBeVisible()
  await expect(page.getByText('Привязка аккаунта для входа')).toHaveCount(0)
  const alerts = page.getByRole('checkbox', { name: 'Алерты' })
  await expect(alerts).not.toBeChecked()
  expect(requests).toEqual(['lectify'])
  await page.getByRole('combobox', { name: 'Проект' }).click()
  await page.getByRole('option', { name: 'Другой проект' }).click()
  await alerts.click()
  await expect(alerts).toBeChecked()
  const releases = page.getByRole('checkbox', { name: 'Завершение релизов' })
  await releases.click()
  await expect(releases).toBeChecked()
  await expect(alerts).toBeChecked()
  expect(updates).toEqual([{ enabled: true }, { releasesEnabled: true }])
  expect(requests.slice(1).every((project) => project === 'another-project')).toBe(true)
})

test('Telegram release subscriptions do not require permission to enable alerts', async ({
  page,
}) => {
  await login(page)
  await page.route('**/api/v1/bootstrap', async (route) => {
    const response = await route.fetch()
    const original = await response.json()
    return route.fulfill({
      response,
      json: {
        ...original,
        session: { ...original.session, permissions: [] },
        scopedPermissions: [
          {
            scope: 'project',
            projectId: 'lectify',
            permissions: ['observability.alerts.receive', 'application.read'],
          },
        ],
      },
    })
  })
  const chat = { mode: 'alertmanager', available: true, connected: true, enabled: true }
  await page.route('**/api/v1/me/alert-telegram', (route) => route.fulfill({ json: chat }))
  await page.route('**/api/v1/observability/projects', (route) =>
    route.fulfill({
      json: [{ projectId: 'lectify', projectName: 'Lectify', assignment: null, alerts: [] }],
    }),
  )
  const updates: unknown[] = []
  let subscribed = true
  let releasesEnabled = false
  await page.route('**/api/v1/projects/lectify/observability/alerts/subscription', (route) => {
    const request = route.request()
    if (request.method() === 'PUT') {
      const body = request.postDataJSON()
      updates.push(body)
      if (typeof body.enabled === 'boolean') subscribed = body.enabled
      if (typeof body.releasesEnabled === 'boolean') releasesEnabled = body.releasesEnabled
    }
    return route.fulfill({ json: { ...chat, subscribed, releasesEnabled } })
  })
  await page.goto('/profile/telegram')
  const alerts = page.getByRole('checkbox', { name: 'Алерты' })
  const releases = page.getByRole('checkbox', { name: 'Завершение релизов' })
  await expect(alerts).toBeChecked()
  await releases.click()
  await expect(releases).toBeChecked()
  await expect(alerts).toBeChecked()
  await alerts.click()
  await expect(alerts).not.toBeChecked()
  await expect(alerts).toBeDisabled()
  await expect(releases).toBeChecked()
  expect(updates).toEqual([{ releasesEnabled: true }, { enabled: false }])
})

test('missing manifest service can only be removed when the catalog confirms the capability', async ({
  page,
}) => {
  await login(page)
  const serviceResponse = await page.request.get('/api/v1/services/svc_mock_missing')
  await expect(serviceResponse).toBeOK()
  const service = await serviceResponse.json()
  const application = await page.request.get(`/api/v1/applications/${service.applicationId}`)
  await expect(application).toBeOK()
  const app = await application.json()
  let canDelete = false
  let deleted = false
  let idleHistoryRequests = 0
  await page.route(`**/api/v1/repositories/${app.repositoryId}`, async (route) => {
    const response = await route.fetch()
    await route.fulfill({ json: { ...(await response.json()), syncStatus: 'succeeded' } })
  })
  page.on('request', (request) => {
    if (new URL(request.url()).pathname === `/api/v1/repositories/${app.repositoryId}/syncs`)
      idleHistoryRequests++
  })
  await page.route(`**/api/v1/services/${service.id}`, (route) => {
    if (route.request().method() === 'DELETE') {
      expect(route.request().headers()['if-match']).toBe('"7"')
      deleted = true
      return route.fulfill({ status: 204 })
    }
    return route.fulfill({
      json: {
        ...service,
        revision: 7,
        canDelete: canDelete || undefined,
      },
    })
  })
  const url = `/applications/${app.id}/services/${service.id}/definition`
  await page.goto(url)
  await expect(page.getByText('Сервис отсутствует в текущем YAML.', { exact: false })).toBeVisible()
  const remove = page.getByRole('button', { name: 'Удалить сервис' })
  await expect(remove).toHaveCount(0)
  canDelete = true
  await page.reload()
  await remove.click()
  await page.getByRole('button', { name: 'Подтвердить' }).click()
  await expect(page).toHaveURL(new RegExp(`/applications/${app.id}$`))
  expect(deleted).toBe(true)
  await expect(page.getByRole('button', { name: 'Репозиторий и история' })).toBeVisible()
  expect(idleHistoryRequests).toBe(0)
})

test('active alert outages preserve the last result, show retry and recover without hiding Grafana', async ({
  page,
}) => {
  await login(page)
  const root = '/projects/lectify/observability'
  let releaseZone!: () => void
  const delayZone = new Promise<void>((resolve) => {
    releaseZone = resolve
  })
  await page.route('**/api/v1' + root + '-zone', async (route) => {
    await delayZone
    await route.fulfill({ json: { projectId: 'lectify', zoneId: 'test', zoneName: 'Зона QA' } })
  })
  await page.route('**/api/v1' + root + '/grafana-links', (route) =>
    route.fulfill({
      json: {
        orgId: 31,
        explore: { metrics: 'https://grafana.example.test/explore?orgId=31' },
      },
    }),
  )
  let attempt = 0
  await page.route('**/api/v1' + root + '/active-alerts', (route) => {
    attempt++
    if (attempt === 1 || attempt === 3)
      return route.fulfill({ status: 502, json: { error: { message: 'Unavailable' } } })
    return route.fulfill({
      json:
        attempt === 2
          ? [
              {
                id: 'one',
                name: 'Высокая нагрузка',
                severity: 'critical',
                state: 'firing',
                observedAt: '2026-12-14T01:00:00Z',
              },
            ]
          : [],
    })
  })
  await page.goto(root)
  const panel = page.locator('.obs-alert-highlights')
  const empty = panel.getByText('Нет сработавших алертов.')
  const retry = panel.getByRole('button', { name: 'Повторить' })
  await expect(panel).toBeVisible()
  await expect(empty).toHaveCount(0)
  releaseZone()
  await expect(retry).toBeVisible()
  await expect(empty).toHaveCount(0)
  await expect(page.getByRole('link', { name: /Метрики/ })).toBeVisible()
  await retry.click()
  await expect(panel.getByText('Высокая нагрузка')).toBeVisible()
  await page.getByRole('link', { name: 'Зона QA' }).click()
  await expect(page).toHaveURL(/observability\/zone$/)
  await page.goBack()
  await expect(panel.getByText(/Показаны последние загруженные данные/)).toBeVisible()
  await expect(panel.getByText('Высокая нагрузка')).toBeVisible()
  await retry.click()
  await expect(empty).toBeVisible()
  await expect(retry).toHaveCount(0)
  await expect(panel.getByText('Высокая нагрузка')).toHaveCount(0)
})
