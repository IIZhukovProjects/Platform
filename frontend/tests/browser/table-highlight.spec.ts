import { test, expect, type Locator, type Page } from '@playwright/test'

test.use({ reducedMotion: 'reduce' })

async function openCatalog(page: Page, theme: string) {
  expect((await page.request.get('/api/v1/bootstrap')).headers()['x-platform-mock']).toBe('true')
  const login = await page.request.post('/api/v1/auth/login', {
    data: { login: 'admin', password: 'PlatformDemo2026!' },
  })
  expect(login.ok()).toBeTruthy()
  await page.addInitScript((name) => localStorage.setItem('platform.appearance', name), theme)
  const apps = await (await page.request.get('/api/v1/projects/lectify/applications')).json()
  const app = apps.find((a: { name: string }) => a.name === 'Lectify')
  const root = '/applications/' + app.id
  await page.route('**/api/v1' + root + '/observability-identities', (route) =>
    route.fulfill({
      json: ['frontend', 'worker'].map((serviceId) => ({
        id: 'account-' + serviceId,
        serviceId,
        environmentId: 'prod',
        zoneId: 'primary',
        revoked: false,
      })),
    }),
  )
  return root
}

const clear = 'rgba(0, 0, 0, 0)'
async function colors(row: Locator) {
  return row.evaluate((el) => ({
    row: getComputedStyle(el).backgroundColor,
    contour: getComputedStyle(el).boxShadow,
    cells: Array.from(
      el.querySelectorAll(':scope > td'),
      (cell) => getComputedStyle(cell).backgroundColor,
    ),
  }))
}
async function focusControl(control: Locator) {
  await control.page().keyboard.press('Tab')
  await control.focus()
  await expect
    .poll(() =>
      control.evaluate(
        (el) =>
          el.matches(':focus-visible') &&
          [getComputedStyle(el), getComputedStyle(el, '::before')].some(
            (s) => s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0,
          ),
      ),
    )
    .toBe(true)
}

for (const theme of ['plum', 'olive']) {
  test(
    theme + ' highlights whole rows and keeps service names clear on hover and keyboard focus',
    async ({ page }, info) => {
      const root = await openCatalog(page, theme)
      for (const [path, selector, name] of [
        [root, '.ga-service-open', 'overview'],
        [root + '/services', '.catalog-service-name', 'catalog'],
        [root + '/observability', '.identity-page tr button', 'accounts'],
        ['/users/user_viewer', 'tr .row-actions button', 'roles'],
      ]) {
        const narrow = name === 'accounts' || name === 'roles'
        await page.setViewportSize({ width: narrow ? 390 : 1440, height: 900 })
        await page.goto(path)
        const control = page.locator(selector).first()
        const row = control.locator('xpath=ancestor::tr')
        await expect(control).toBeVisible()
        await row.scrollIntoViewIfNeeded()
        await page.mouse.move(1, 1)
        if (narrow) await expect(row).toHaveCSS('display', 'grid')
        if (narrow) await row.locator('td').first().hover()
        else await control.hover()
        const hover = await colors(row)
        expect(hover.row).not.toBe(clear)
        expect(hover.cells.every((c) => c === clear)).toBe(true)
        if (narrow) expect(hover.contour).toContain('inset')
        else {
          expect(
            await control.evaluate((el) => getComputedStyle(el, '::before').backgroundColor),
          ).toBe(clear)
          await expect(control).toHaveCSS('background-color', clear)
        }
        await row
          .locator('xpath=ancestor::table')
          .screenshot({ path: info.outputPath(name + '-hover.png') })
        await page.mouse.move(1, 1)
        await focusControl(control)
        await expect.poll(() => colors(row)).toEqual(hover)
        await row.screenshot({ path: info.outputPath(name + '-focus.png') })
      }
    },
  )
  test.describe(theme + ' touch', () => {
    test.use({ hasTouch: true, isMobile: true, viewport: { width: 390, height: 844 } })
    test('a tap on an informational cell leaves no sticky highlight', async ({ page }, info) => {
      const root = await openCatalog(page, theme)
      for (const [path, selector, name] of [
        [root, '.ga-service-open', 'overview'],
        [root + '/services', '.catalog-service-name', 'catalog'],
        [root + '/observability', '.identity-page tr button', 'accounts'],
        ['/users/user_viewer', 'tr .row-actions button', 'roles'],
      ]) {
        await page.goto(path)
        const row = page.locator(selector).first().locator('xpath=ancestor::tr')
        const service = name === 'overview' || name === 'catalog'
        if (service) {
          // Keep the destination closed so touch :hover is observable after the tap.
          await row.evaluate((el) =>
            el.addEventListener('click', (event) => event.stopPropagation(), {
              capture: true,
              once: true,
            }),
          )
        } else await expect(row).toHaveCSS('display', 'grid')
        const before = await colors(row)
        if (service) await row.locator(selector).tap()
        else await row.locator('td').first().tap()
        expect(await colors(row)).toEqual(before)
        await row.screenshot({ path: info.outputPath(name + '-tap.png') })
      }
    })
  })
}
