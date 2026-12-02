const { test, expect } = require('@playwright/test');

test('calendar Tasks toggle opens and closes the task panel', async ({ page }) => {
  // Mock the calendar APIs so the calendar renders without a real backend calendar
  await page.route('**/api/calendar/calendars', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        calendars: [{ id: 'e2e-cal', name: 'E2E Calendar', color: '#3b82f6' }],
      }),
    });
  });
  await page.route('**/api/calendar/events**', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ events: [] }),
    });
  });
  await page.route('**/api/calendar/tasks**', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        tasks: [{
          uid: 'test-task-1',
          summary: 'E2E test task',
          status: 'needs-action',
          due: null,
        }],
      }),
    });
  });

  await page.goto('/', { waitUntil: 'domcontentloaded' });

  // Open the calendar via the sidebar button
  await page.locator('#tool-calendar-btn').click();
  await expect(page.locator('#calendar-modal')).toBeVisible({ timeout: 15_000 });

  // Wait for the async renderer to paint the toggle button
  await expect(page.locator('#cal-tasks-toggle')).toBeVisible({ timeout: 10_000 });

  // Click the Tasks toggle -- panel should open
  await page.locator('#cal-tasks-toggle').click();
  await expect(page.locator('.cal-task-panel')).toBeVisible({ timeout: 10_000 });
  await expect(page.locator('.cal-task-panel')).toContainText('E2E test task');

  // Click again -- panel should close
  await page.locator('#cal-tasks-toggle').click();
  await expect(page.locator('.cal-task-panel')).not.toBeVisible({ timeout: 10_000 });
});
