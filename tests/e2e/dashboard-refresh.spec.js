const { test, expect } = require('@playwright/test');

for (const scenario of [
    { name: 'configured interval', value: 30, seconds: 30 },
    { name: 'invalid setting falls back to 15 seconds', value: 0, seconds: 15 },
    { name: 'unavailable settings fall back to 15 seconds', fail: true, seconds: 15 },
]) {
    test(`dashboard auto-refresh: ${scenario.name}`, async ({ page }) => {
        let refreshes = 0;
        let configuredInterval = scenario.value;
        // Freeze time before the app schedules timers; real elapsed time must
        // not consume part of the interval before fastForward assertions.
        await page.clock.install({ time: new Date('2026-01-01T00:00:00Z') });
        await page.clock.pauseAt(new Date('2026-01-01T00:01:00Z'));
        await page.route('**/api/**', async route => {
            const url = new URL(route.request().url());
            if (url.pathname === '/api/auth/login') {
                return route.fulfill({ json: { user: {
                    id: 2, username: 'user', display_name: 'User',
                    locale: 'zh-CN', is_active: true, is_admin: false,
                } } });
            }
            if (url.pathname === '/api/system-configs/dashboard') {
                if (scenario.fail) return route.fulfill({ status: 503, json: {} });
                return route.fulfill({ json: { refresh_interval_seconds: configuredInterval } });
            }
            if (url.pathname === '/api/datasources') {
                return route.fulfill({ json: [{ id: 1, name: 'db', db_type: 'mysql' }] });
            }
            if (url.pathname === '/api/alerts') {
                return route.fulfill({ json: { alerts: [], total: 0 } });
            }
            if (url.pathname === '/api/metrics/batch/dashboard') {
                refreshes += 1;
                return route.fulfill({ json: {} });
            }
            return route.fulfill({ json: [] });
        });

        await page.goto('/index.html#login');
        await page.locator('#login-username').fill('user');
        await page.locator('#login-password').fill('password');
        await page.locator('#login-btn').click();
        await expect.poll(() => refreshes).toBe(1);
        await expect.poll(() => page.evaluate(() => DashboardPage._timer !== null)).toBe(true);

        await page.clock.fastForward(scenario.seconds * 1000 - 1);
        expect(refreshes).toBe(1);
        await page.clock.fastForward(1);
        await expect.poll(() => refreshes).toBe(2);

        // Reopening the dashboard reads the new setting and replaces the old timer.
        if (!scenario.fail && scenario.value === 30) {
            await page.evaluate(() => Router.navigate('hosts'));
            await expect.poll(() => page.evaluate(() => Store.get('currentPage'))).toBe('hosts');
            await page.clock.fastForward(30000);
            expect(refreshes).toBe(2);
            configuredInterval = 5;
            await page.evaluate(() => Router.navigate('dashboard'));
            await expect.poll(() => refreshes).toBe(3);
            await expect.poll(() => page.evaluate(() => DashboardPage._timer !== null)).toBe(true);
            await page.clock.fastForward(5000);
            await expect.poll(() => refreshes).toBe(4);
        }
    });
}

for (const fail of [false, true]) {
    test(`leaving dashboard ignores a late ${fail ? 'failed' : 'successful'} load`, async ({ page }) => {
        let releaseDashboard;
        const pending = new Promise(resolve => { releaseDashboard = resolve; });
        let released = false;
        await page.route('**/api/**', async route => {
            const path = new URL(route.request().url()).pathname;
            if (path === '/api/auth/login') {
                return route.fulfill({ json: { user: {
                    id: 1, username: 'admin', display_name: 'Admin',
                    locale: 'en-US', is_active: true, is_admin: true,
                } } });
            }
            if (path === '/api/datasources') {
                if (!released) await pending;
                if (fail) return route.fulfill({ status: 503, json: { detail: 'Unavailable' } });
                return route.fulfill({ json: [{ id: 1, name: 'db', db_type: 'mysql' }] });
            }
            if (path === '/api/inspections/reports') {
                return route.fulfill({ json: { report: [{
                    report_id: 1, datasource_name: 'db', title: 'Inspection report',
                    trigger_type: 'manual', trigger_reason: 'Manual',
                    created_at: '2026-12-17T08:00:00Z', status: 'completed',
                }], total: 1 } });
            }
            if (path === '/api/system-configs/dashboard') return route.fulfill({ json: { refresh_interval_seconds: 15 } });
            if (path === '/api/alerts') return route.fulfill({ json: { alerts: [], total: 0 } });
            if (path === '/api/metrics/batch/dashboard') return route.fulfill({ json: {} });
            return route.fulfill({ json: [] });
        });
        await page.goto('/index.html#login');
        await page.evaluate(() => {
            const originalRender = DashboardPage.render;
            DashboardPage.render = function (...args) {
                window.pendingDashboardRender = originalRender.apply(this, args);
                return window.pendingDashboardRender;
            };
        });
        await page.locator('#login-username').fill('admin');
        await page.locator('#login-password').fill('password');
        await page.locator('#login-btn').click();
        await page.waitForURL('**#dashboard');
        await page.waitForFunction(() => window.pendingDashboardRender !== undefined);
        await page.evaluate(() => Router.navigate('inspection'));
        await expect(page.locator('.inspection-table tbody tr')).toHaveCount(1);
        released = true;
        releaseDashboard();
        await page.evaluate(() => window.pendingDashboardRender);
        await expect(page.locator('.inspection-table tbody tr')).toHaveCount(1);
        await expect.poll(() => page.evaluate(() => DashboardPage._timer)).toBeNull();
    });
}
