import { Page, expect, test } from '@playwright/test';

import { api, opened, storage } from './helpers';

test.use({ storageState: storage('plain') });

/** Back to the defaults: the person's arrangement goes. */
async function freshDashboard(page: Page, name: string): Promise<void> {
  await page.goto('/');
  const client = await api(page);
  const found = await client.get(`/api/v1/sys/dashboard_layout?filter[dashboard]=${name}`);
  for (const layout of found.records ?? []) {
    await client.remove(`/api/v1/sys/dashboard_layout/${layout.sys_id}`, layout._etag);
  }
}

async function greetings(page: Page): Promise<void> {
  const client = await api(page);
  for (const [text, language] of [
    ['Hallo', 'de'],
    ['Salut', 'fr'],
    ['Hi', 'en'],
  ]) {
    await client.post('/api/v1/hello/greeting', { text, language, pinned: true });
  }
}

test.beforeEach(async ({ page }) => {
  await freshDashboard(page, 'home');
  await freshDashboard(page, 'hello');
});

test('home shows the widgets offered by default', async ({ page }) => {
  await greetings(page);
  await page.goto('/');
  await expect(page.getByRole('heading', { name: 'Hello, Pat Plain' })).toBeVisible();
  const card = page.locator('app-widget-card').filter({ hasText: 'Greetings' });
  await expect(card.getByRole('link', { name: /^\d+$/ })).toBeVisible();
  await card.getByRole('link', { name: 'Show all' }).click();
  await expect(page).toHaveURL(/\/list\/hello\.greeting/);
});

test('a person adds, keeps and removes widgets', async ({ page }) => {
  await page.goto('/');
  await page.getByRole('button', { name: 'Customize' }).click();
  await page.getByRole('button', { name: 'Add widget' }).click();
  const dialog = await opened(page);
  await dialog.getByRole('searchbox', { name: 'Search widgets or modules' }).fill('people');
  await dialog.getByRole('button', { name: /People/ }).click();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(page.getByText('Dashboard saved')).toBeVisible();
  await page.reload();
  const people = page.locator('app-widget-card').filter({ hasText: 'People' });
  await expect(people).toBeVisible();

  await page.getByRole('button', { name: 'Customize' }).click();
  await page.getByRole('button', { name: 'Remove People' }).click();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await expect(people).toBeHidden();
});

test('a module’s dashboard: lists, charts that become tables, keyboard order', async ({ page }) => {
  await greetings(page);
  await page.goto('/dashboard/hello');
  await expect(page.getByRole('heading', { name: 'Hello', exact: true })).toBeVisible();
  const donut = page.locator('app-widget-card').filter({ hasText: 'By language' });
  await expect(donut.getByText('total')).toBeVisible();
  await donut.getByRole('button', { name: 'Show as a table' }).click();
  await expect(donut.getByRole('rowheader', { name: 'German' })).toBeVisible();
  const pinned = page.locator('app-widget-card').filter({ hasText: 'Pinned greetings' });
  await expect(pinned.getByRole('link', { name: /Hallo/ })).toBeVisible();

  await page.getByRole('button', { name: 'Customize' }).click();
  const titles = page.locator('app-widget-card .title');
  const before = await titles.allTextContents();
  await page.getByRole('button', { name: `Move ${before[0]} later` }).click();
  await expect(titles.nth(1)).toHaveText(before[0]!);
  await page.getByRole('button', { name: 'Cancel' }).click();
  await expect(titles.first()).toHaveText(before[0]!);
});

test('source widgets: a module’s route works out the figure and the points', async ({ page }) => {
  await greetings(page);
  await page.goto('/dashboard/hello');
  const languages = page.locator('app-widget-card').filter({ hasText: 'Languages' });
  await expect(languages.locator('.figure')).toContainText(/\d+\s*languages/);
  await expect(languages.getByText(/^Most greetings in (English|German|French)\.$/)).toBeVisible();
  const words = page.locator('app-widget-card').filter({ hasText: 'Words per greeting' });
  await expect(words.getByText('Average words per greeting')).toBeVisible();
  await words.getByRole('button', { name: 'Show as a table' }).click();
  await expect(words.getByRole('rowheader', { name: 'French' })).toBeVisible();
});

test('a source chart can show a second series, also as a table', async ({ page }) => {
  await page.route('**/api/v1/hello/widget/words', (route) =>
    route.fulfill({
      json: {
        subtitle: 'Per year',
        series: ['Planned', 'Actual'],
        points: [
          { label: '2025', value: 100, value2: 90 },
          { label: '2026', value: 200, value2: null },
        ],
      },
    }),
  );
  await page.goto('/dashboard/hello');
  const words = page.locator('app-widget-card').filter({ hasText: 'Words per greeting' });
  const legend = words.getByRole('list', { name: 'Series' });
  await expect(legend).toContainText('Planned');
  await expect(legend).toContainText('Actual');
  await words.getByRole('button', { name: 'Show as a table' }).click();
  await expect(words.getByRole('columnheader', { name: 'Actual' })).toBeVisible();
  await expect(words.getByRole('row', { name: /2025.*100.*90/ })).toBeVisible();
});

test('a chart over time shows no Other point', async ({ page }) => {
  await page.route('**/api/v1/hello/greeting/aggregate?*', (route) =>
    new URL(route.request().url()).searchParams.get('group') === 'created'
      ? route.fulfill({
          json: {
            total: 1003,
            groups: [
              { key: '2026-10-01', label: '2026-10-01', value: 1 },
              { key: '2026-11-01', label: '2026-11-01', value: 2 },
            ],
            other: 1000,
          },
        })
      : route.fallback(),
  );
  await page.goto('/dashboard/hello');
  const months = page.locator('app-widget-card').filter({ hasText: 'Per month' });
  await months.getByRole('button', { name: 'Show as a table' }).click();
  await expect(months.getByRole('rowheader')).toHaveCount(2);
  await expect(months.getByRole('rowheader', { name: 'Other' })).toHaveCount(0);
});

test('a widget opens full screen, keeps its address and closes with Esc or Back', async ({
  page,
}) => {
  await greetings(page);
  await page.goto('/dashboard/hello');
  const pinned = page.locator('app-widget-card').filter({ hasText: 'Pinned greetings' });
  await pinned.getByRole('button', { name: 'Full screen: Pinned greetings' }).click();
  const full = page.getByRole('dialog', { name: 'Pinned greetings' });
  await expect(full).toBeVisible();
  await expect(page).toHaveURL(/[?&]focus=/);
  // More of it: the list's columns as a table.
  await expect(full.getByRole('columnheader').first()).toBeVisible();
  await expect(full.getByRole('link', { name: /Hallo/ }).first()).toBeVisible();
  await expect(full.getByRole('button', { name: 'Close full screen' })).toBeFocused();

  await page.reload(); // the address opens it again (links, wall screens)
  await expect(full).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(full).toBeHidden();
  await expect(page).not.toHaveURL(/focus=/);

  const donut = page.locator('app-widget-card').filter({ hasText: 'By language' });
  await donut.getByRole('button', { name: 'Full screen: By language' }).click();
  await expect(page.getByRole('dialog', { name: 'By language' })).toBeVisible();
  await page.goBack();
  await expect(page.getByRole('dialog')).toBeHidden();
  await expect(page.getByRole('heading', { name: 'Hello', exact: true })).toBeVisible();
});
