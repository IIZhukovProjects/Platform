import { test, expect, type Page } from '@playwright/test'
let cookies: Awaited<ReturnType<ReturnType<Page['context']>['cookies']>> | undefined
async function login(page: Page) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  if (cookies) await page.context().addCookies(cookies)
  else {
    expect(
      (
        await page.request.post('/api/v1/auth/login', {
          data: { login: 'admin', password: 'PlatformDemo2026!' },
        })
      ).ok(),
    ).toBeTruthy()
    cookies = await page.context().cookies()
  }
  const secrets = await (await page.request.get('/api/v1/secrets')).json()
  return secrets[0]
}
test('secret authors resolve to a contextual user link without exposing values', async ({
  page,
}) => {
  const secret = await login(page)
  let reads = 0
  await page.route('**/api/v1/users/usr_context_author', (route) => {
    reads++
    return route.fulfill({
      json: { id: 'usr_context_author', name: 'Автор секрета', login: 'author' },
    })
  })
  await page.route('**/api/v1/secrets/' + secret.id, async (route) => {
    const response = await route.fetch()
    return route.fulfill({
      response,
      json: { ...(await response.json()), createdBy: 'usr_context_author' },
    })
  })
  await page.goto('/secrets/' + secret.id)
  const link = page.getByRole('link', { name: 'Автор секрета', exact: true })
  await expect(link).toHaveAttribute('href', '/users/usr_context_author')
  expect(reads).toBe(1)
  await expect(page.getByLabel('Раскрытое значение', { exact: true })).toHaveCount(0)
})
test('user references respect identity permission and show the current user without a lookup', async ({
  page,
}) => {
  const secret = await login(page)
  const bootstrap = await (await page.request.get('/api/v1/bootstrap')).json()
  await page.route('**/api/v1/bootstrap', (route) =>
    route.fulfill({
      json: {
        ...bootstrap,
        user: { ...bootstrap.user, name: 'Моё имя' },
        session: { ...bootstrap.session, permissions: ['secret.read', 'project.read'] },
        scopedPermissions: [],
      },
    }),
  )
  const userReads: string[] = []
  page.on('request', (req) => {
    if (new URL(req.url()).pathname.startsWith('/api/v1/users')) userReads.push(req.url())
  })
  await page.route('**/api/v1/secrets/' + secret.id, async (route) => {
    const response = await route.fetch()
    return route.fulfill({
      response,
      json: { ...(await response.json()), createdBy: bootstrap.user.id },
    })
  })
  await page.goto('/secrets/' + secret.id)
  await expect(
    page.locator('.detail-body').getByRole('link', { name: 'Моё имя', exact: true }),
  ).toHaveAttribute('href', '/profile')
  expect(userReads).toEqual([])
})
