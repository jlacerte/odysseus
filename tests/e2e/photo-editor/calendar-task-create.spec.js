const { test, expect } = require('@playwright/test');

test('calendar task panel: type title, press Enter, task appears and modal stays open', async ({ page }) => {
  const createdTasks = [];

  // Mock calendar APIs
  await page.route('**/api/calendar/calendars', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        calendars: [
          { href: 'caldav-tasks', name: 'Tasks', color: '#3b82f6', source: 'caldav' },
          { href: 'local-personal', name: 'Personal', color: '#10b981', source: 'local' },
        ],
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
    if (route.request().method() === 'POST') {
      const body = route.request().postDataJSON();
      const uid = `created-${createdTasks.length + 1}`;
      createdTasks.push({ uid, summary: body.summary, status: 'needs-action', due: body.due || null, calendar_id: body.calendar_href || 'local-personal' });
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ ok: true, uid, task: createdTasks[createdTasks.length - 1] }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ tasks: createdTasks }),
    });
  });

  await page.goto('/', { waitUntil: 'domcontentloaded' });

  // Open calendar
  await page.locator('#tool-calendar-btn').click();
  await expect(page.locator('#calendar-modal')).toBeVisible({ timeout: 15_000 });

  // Open task panel
  await expect(page.locator('#cal-tasks-toggle')).toBeVisible({ timeout: 10_000 });
  await page.locator('#cal-tasks-toggle').click();
  await expect(page.locator('.cal-task-panel')).toBeVisible({ timeout: 10_000 });

  // The CalDAV list should be default-selected
  const listSelect = page.locator('#cal-task-list-select');
  await expect(listSelect).toBeVisible();
  await expect(listSelect).toHaveValue('caldav-tasks');

  // Type a task title and press Enter
  const summaryInput = page.locator('#cal-task-new-summary');
  await summaryInput.click();
  await summaryInput.fill('Buy groceries');
  await summaryInput.press('Enter');

  // Task should appear in the panel
  await expect(page.locator('.cal-task-panel')).toContainText('Buy groceries', { timeout: 10_000 });

  // Modal must still be open (not minimized or closed)
  await expect(page.locator('#calendar-modal')).toBeVisible();
  await expect(page.locator('#calendar-modal')).not.toHaveClass(/hidden|modal-minimized/);

  // Task panel must still be visible
  await expect(page.locator('.cal-task-panel')).toBeVisible();

  // Verify a POST was made with the CalDAV calendar_href
  expect(createdTasks.length).toBe(1);
  expect(createdTasks[0].calendar_id).toBe('caldav-tasks');
});
