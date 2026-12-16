import { test, expect } from '@playwright/test'
test('failed build displays its operation error and every step can be expanded on desktop and mobile', async ({
  page,
}) => {
  test.setTimeout(60_000)
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
  const apps = await (await page.request.get('/api/v1/projects/lectify/applications')).json()
  const app = apps[0]
  const now = Math.floor(Date.now() / 1000)
  await page.route(
    '**/api/v1/applications/' + app.id + '/delivery/operations/failed-build',
    (route) =>
      route.fulfill({
        json: {
          id: 'failed-build',
          applicationId: app.id,
          environmentId: null,
          kind: 'build',
          status: 'failed',
          createdAt: now - 10,
          startedAt: now - 9,
          finishedAt: now,
          result: null,
          error: 'Build command exited with code 1',
          steps: [
            {
              name: 'checkout',
              status: 'succeeded',
              startedAt: now - 9,
              finishedAt: now - 8,
              result: { private: 'never-render-this-private-result' },
            },
            { name: 'build', status: 'failed', startedAt: now - 8, finishedAt: now },
          ],
        },
      }),
  )
  for (const width of [1440, 390, 320]) {
    await page.setViewportSize({ width, height: 900 })
    await page.goto(`/deployments/${app.id}/operations/failed-build`)
    const inspector = page.getByRole('region', { name: 'Шаги выбранного этапа' })
    await expect(inspector.getByRole('alert')).toContainText('Ошибка операции')
    await expect(inspector.getByRole('alert')).toContainText('Build command exited with code 1')
    const details = inspector.locator('details')
    await expect(details).toHaveAttribute('open', '')
    await expect(details).toContainText('Для этой операции журнал шага недоступен.')
    const summary = details.locator('summary')
    expect(
      await summary.evaluate((el) => parseFloat(getComputedStyle(el).paddingLeft)),
    ).toBeGreaterThanOrEqual(12)
    const labelBox = await summary.locator('strong').boundingBox()
    const timeBox = await summary.locator('time').boundingBox()
    if (width <= 760) expect(timeBox!.y).toBeGreaterThanOrEqual(labelBox!.y + labelBox!.height)
    await summary.click()
    await expect(details).not.toHaveAttribute('open', '')
    await page.getByRole('button', { name: /01.*Исходники/ }).click()
    const checkout = inspector.locator('details')
    await checkout.locator('summary').click()
    await expect(checkout).toContainText('Для этой операции журнал шага недоступен.')
    await expect(page.getByText('never-render-this-private-result')).toHaveCount(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    if (width === 390)
      await page.screenshot({
        path: test.info().outputPath('build-step-mobile.png'),
        fullPage: true,
      })
  }
})

test('step journal loads lazily, shows structured errors and appends scoped stdout and stderr pages', async ({
  page,
}) => {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  expect(
    (
      await page.request.post('/api/v1/auth/login', {
        data: { login: 'admin', password: 'PlatformDemo2026!' },
      })
    ).ok(),
  ).toBeTruthy()
  const apps = await (await page.request.get('/api/v1/projects/lectify/applications')).json()
  const app = apps[0]
  const now = Math.floor(Date.now() / 1000)
  const operation = {
    id: 'logged-build',
    applicationId: app.id,
    environmentId: null,
    kind: 'build',
    status: 'failed',
    createdAt: now,
    result: null,
    error: 'Operation failed',
    steps: [
      {
        stepId: 'source-step',
        name: 'checkout',
        status: 'succeeded',
        startedAt: now,
        finishedAt: now,
        log: { available: true },
      },
      {
        stepId: 'build-step',
        name: 'build',
        status: 'failed',
        startedAt: now,
        finishedAt: now,
        error: { code: 'BUILD_FAILED', message: 'Compiler rejected source', retryable: false },
        exitCode: 2,
        log: { available: true },
      },
    ],
  }
  await page.route(
    '**/api/v1/applications/' + app.id + '/delivery/operations/logged-build',
    (route) => route.fulfill({ json: operation }),
  )
  let requests = 0
  let releaseFirst: (() => void) | undefined
  const firstReady = new Promise<void>((resolve) => {
    releaseFirst = resolve
  })
  await page.route(
    '**/api/v1/applications/' + app.id + '/delivery/operations/logged-build/steps/*/logs?*',
    async (route) => {
      const url = new URL(route.request().url())
      requests++
      expect(url.pathname).toContain('/steps/build-step/logs')
      if (!url.searchParams.has('cursor')) {
        await firstReady
        return route.fulfill({
          json: {
            stepId: 'build-step',
            items: [{ sequence: 1, stream: 'stdout', text: 'compiler started\n' }],
            nextCursor: 'page-two',
            hasMore: true,
            complete: true,
            truncated: false,
          },
        })
      }
      expect(url.searchParams.get('cursor')).toBe('page-two')
      return route.fulfill({
        json: {
          stepId: 'build-step',
          items: [
            { sequence: 1, stream: 'stdout', text: 'compiler started\n' },
            { sequence: 2, stream: 'stderr', text: 'source error\n' },
          ],
          nextCursor: null,
          hasMore: false,
          complete: true,
          truncated: false,
        },
      })
    },
  )
  await page.goto(`/deployments/${app.id}/operations/logged-build`)
  const inspector = page.getByRole('region', { name: 'Шаги выбранного этапа' })
  await expect(inspector.getByText('Compiler rejected source')).toBeVisible()
  await expect(inspector.getByText('Код завершения: 2')).toBeVisible()
  await expect(inspector.getByRole('status')).toBeVisible()
  await expect(inspector.getByText('Шаг завершился без записей в журнале.')).toHaveCount(0)
  await expect(inspector.getByText('Для этой операции журнал шага недоступен.')).toHaveCount(0)
  releaseFirst!()
  const log = inspector.locator('pre[aria-label="Журнал шага"]')
  await expect(log).toHaveText('compiler started\n')
  await inspector.getByRole('button', { name: 'Загрузить ещё' }).click()
  await expect(log).toHaveText('compiler started\nsource error\n')
  expect(requests).toBe(2)
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.message))
  await page.route(
    '**/api/v1/applications/' + app.id + '/delivery/operations/logged-build/steps/*/logs?*',
    (route) =>
      route.fulfill({
        json: {
          stepId: 'build-step',
          items: [{ sequence: 3, stream: 'stdout', text: { invalid: true } }],
          nextCursor: null,
          hasMore: false,
          complete: true,
          truncated: false,
        },
      }),
  )
  await page.reload()
  await expect(
    page.getByText('Не удалось прочитать журнал шага: ответ имеет неверный формат.'),
  ).toBeVisible()
  await expect(inspector.locator('pre[aria-label="Журнал шага"]')).toHaveCount(0)
  expect(errors).toEqual([])
})
