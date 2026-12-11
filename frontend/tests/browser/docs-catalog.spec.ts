import { test, expect } from '@playwright/test'
test('documentation catalog groups repositories by project and project page groups by application', async ({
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
  const app = apps.find((a: any) => a.name === 'Lectify'),
    second = apps.find((a: any) => a.id !== app.id)
  const sources = [
    ['guide-a', 'lectify', app.id, 'Org/frontend'],
    ['guide-b', 'lectify', app.id, 'Org/backend'],
    ['guide-c', 'lectify', second.id, 'Org/worker'],
    ['guide-d', 'prj_empty', 'other-app', 'Org/empty'],
  ].map(([id, projectId, applicationId, repositoryName]) => ({
    id,
    projectId,
    applicationId,
    repositoryName,
    repositoryId: 'repo',
    path: 'docs',
    manifest: '.yaml',
    branch: 'main',
    revision: 1,
    latestBuildId: 'published',
    requestedBuildId: null,
    lastCheckedCommit: null,
  }))
  await page.route('**/api/v1/documentation/sources', (r) => r.fulfill({ json: sources }))
  const applicationRequests: string[] = []
  page.on('request', (req) => {
    if (req.url().includes('/applications')) applicationRequests.push(req.url())
  })
  await page.goto('/documentation')
  await expect(page.locator('.docs-group-card')).toHaveCount(2)
  const projectCard = page
    .locator('.docs-group-card')
    .filter({ has: page.locator('a[href="/documentation?project=lectify"]') })
  await expect(projectCard.locator('.docs-source-links a')).toHaveCount(3)
  await expect(projectCard.getByText('frontend', { exact: true })).toBeVisible()
  await expect(projectCard.getByText('Org/frontend', { exact: true })).toHaveCount(0)
  expect(applicationRequests).toEqual([])
  await page.screenshot({ path: test.info().outputPath('docs-project-cards.png') })
  await projectCard.locator('.docs-group-heading a').click()
  await expect(page).toHaveURL(/project=lectify/)
  await expect(page.getByRole('heading', { name: 'Документация', exact: true })).toBeVisible()
  await expect(page.locator('.docs-group-card')).toHaveCount(2)
  const appCard = page
    .locator('.docs-group-card')
    .filter({ has: page.getByRole('heading', { name: app.name, exact: true }) })
  await expect(appCard.locator('.docs-source-links a')).toHaveCount(2)
  await expect(page.locator('.docs-directory-groups')).toHaveCount(0)
  for (const width of [1440, 390, 320]) {
    await page.setViewportSize({ width, height: 900 })
    await expect
      .poll(() => page.locator('main').evaluate((el) => el.getBoundingClientRect().width))
      .toBeGreaterThan(width === 1440 ? 1000 : width - 20)
    await expect
      .poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      .toBeTruthy()
  }
  await page.screenshot({ path: test.info().outputPath('docs-application-cards-mobile.png') })
  await page.getByRole('searchbox', { name: 'Поиск документации' }).fill('backend')
  await expect(page.locator('.docs-group-card')).toHaveCount(1)
  await expect(page.locator('.docs-source-links a')).toHaveCount(1)
  await expect(page.locator('.docs-source-links a')).toHaveAttribute(
    'href',
    '/documentation/guide-b',
  )
})
