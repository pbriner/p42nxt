import { expect, test } from '@playwright/test';

import { api, noSidewaysScroll, opened, storage } from './helpers';

test.use({ storageState: storage('plain') });

test('a buy makes a position, Repeat enters the next month, the dashboard adds up', async ({
  page,
}, info) => {
  const tag = info.project.name;
  await page.goto('/');
  const client = await api(page);
  const account = await client.post('/api/v1/wealth/account', { name: `Saxo ${tag}` });
  const etf = await client.post('/api/v1/wealth/instrument', {
    name: `VWRL on SIX ${tag}`,
    currency: 'CHF',
    exchange: 'SIX',
  });
  await client.post('/api/v1/wealth/price', {
    instrument: etf.sys_id,
    date: '2026-11-27',
    price: '150',
  });

  // The buy, in the form.
  await page.goto('/form/wealth.transaction/new');
  const accountField = page.getByRole('combobox', { name: 'Account' });
  await accountField.fill(`Saxo ${tag}`);
  await page.getByRole('option', { name: `Saxo ${tag}` }).click();
  await page.getByLabel('Date', { exact: true }).fill('2026-10-25');
  const instrument = page.getByRole('combobox', { name: 'Instrument' });
  await instrument.fill(`VWRL on SIX ${tag}`);
  await page.getByRole('option', { name: `VWRL on SIX ${tag}` }).click();
  await page.getByRole('spinbutton', { name: 'Quantity', exact: true }).fill('4');
  await page.getByRole('spinbutton', { name: 'Amount', exact: true }).fill('560');
  await page.getByRole('button', { name: 'Create' }).click();
  await expect(page.getByRole('button', { name: 'Repeat' })).toBeVisible();
  await noSidewaysScroll(page);

  // The monthly buy again, with that day's quantity.
  await page.getByRole('button', { name: 'Repeat' }).click();
  const dialog = await opened(page);
  await dialog.getByLabel('Date').fill('2026-11-25');
  await dialog.getByLabel('Quantity (empty: the same)').fill('3.5');
  await dialog.getByRole('button', { name: 'Repeat' }).click();
  await expect(page.getByText('Entered again for 2026-11-25')).toBeVisible();

  const positions = await client.get(`/api/v1/wealth/position?filter[account]=${account.sys_id}`);
  expect(positions.records).toHaveLength(1);
  expect(Number(positions.records[0].quantity)).toBe(7.5);
  expect(Number(positions.records[0].cost_basis)).toBe(1120);

  await page.goto('/dashboard/wealth');
  const netWorth = page.locator('app-widget-card').filter({ hasText: 'Net worth' }).first();
  await expect(netWorth).toBeVisible();
  await expect(
    page.locator('app-widget-card').filter({ hasText: 'Invested' }).first(),
  ).toContainText('CHF');
  await noSidewaysScroll(page);
});
