// The panel in a real browser on the fake staging settings (DESIGN §9.3). Run by hand, not in the suite:
//   BILLING_BASE_URL=http://127.0.0.1:8000 BILLING_SESSION=<sessionid of a demo agent> npx playwright test billing/e2e/panel.spec.mjs
// The demo database must be fresh: each test starts an invoice on a demo record of its own.
import { expect, test } from '@playwright/test';

const BASE = process.env.BILLING_BASE_URL || 'http://127.0.0.1:8000';

test.skip(!process.env.BILLING_SESSION, 'BILLING_SESSION is not set');
test.describe.configure({ mode: 'serial' });

test.beforeEach(async ({ context, page }) => {
    await context.addCookies([{ name: 'sessionid', value: process.env.BILLING_SESSION, url: BASE, httpOnly: true }]);
    page.on('pageerror', (error) => { throw error; });
});

// The panel addresses of the demo records, from the demo page.
async function records(page) {
    await page.goto(`${BASE}/billing/panel/demo/`);
    return page.locator('section.rec').evaluateAll((cards) => cards.map((card) => ({
        title: card.querySelector('h2').textContent.trim(), url: card.querySelector('a.button').href,
    })));
}

async function record(page, title) {
    return (await records(page)).find((item) => item.title === title).url;
}

async function open(page, title) {
    await page.goto(await record(page, title));
    await expect(page.locator('#existing .clear, #existing .inv').first()).toBeVisible({ timeout: 20000 });
}

// The first price of the list, a typed charge, a typed fee; the total and the split the page shows.
async function fill(page) {
    const price = await page.locator('#add-price option').nth(1).getAttribute('value');
    await page.locator('#add-price').selectOption(price);
    await page.locator('#add-other').click();
    const row = page.locator('.item').last();
    await row.locator('[name=line_name]').fill('Rush');
    await row.locator('[name=line_quantity]').fill('3');
    await row.locator('[name=line_unit]').fill('33.33');
    await page.locator('.fee input[name$=_amount]').first().fill('8.00');
    await page.locator('[name=plan][value=deposit]').check();
    await expect(page.locator('#split')).toContainText('$');
    return page.locator('#total').textContent();
}

async function noSideScroll(page) {
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
}

for (const width of [375, 1280]) {
    test.describe(`${width} px`, () => {
        test.use({ viewport: { width, height: 860 } });
        const title = width === 375 ? 'ZZ TEST apostille' : 'ZZ TEST FBI';

        test('live totals equal server totals, and no side scroll', async ({ page }) => {
            await open(page, title);
            const shown = await fill(page);
            const deposit = (await page.locator('#split').textContent()).match(/\$[\d,.]*\d/)[0];
            await noSideScroll(page);
            await page.locator('#review').click();
            await expect(page.locator('.sums .total dd')).toHaveText(shown);
            await expect(page.locator('.plan b').first()).toHaveText(deposit);
            await noSideScroll(page);
        });

        test('a touch target is at least 40 px high', async ({ page }) => {
            await open(page, title);
            const small = await page.locator('button:visible, a.button:visible, select:visible').evaluateAll(
                (parts) => parts.filter((part) => part.tabIndex >= 0 && part.getBoundingClientRect().height < 40)
                    .map((part) => part.outerHTML.slice(0, 80)));
            expect(small).toEqual([]);
        });
    });
}

test('keyboard only: from the record to the result', async ({ page }) => {
    await open(page, 'ZZ TEST embassy');
    const until = async (selector) => {
        for (let step = 0; step < 80; step += 1) {
            if (await page.evaluate((css) => document.activeElement?.matches(css), selector)) { return; }
            await page.keyboard.press('Tab');
        }
        throw new Error(`Tab never reaches ${selector}`);
    };
    await until('#add-price');
    const before = await page.locator('.item').count();
    await page.keyboard.press('ArrowDown');
    await page.keyboard.press('ArrowDown');
    expect(await page.locator('.item').count()).toBe(before);   // walking the list adds nothing
    await page.keyboard.press('Enter');
    await expect(page.locator('.item')).toHaveCount(before + 1);
    await until('[name=plan]');
    await page.keyboard.press('Space');
    await until('#review');
    await page.keyboard.press('Enter');
    await until('[name=delivery]');
    await page.locator('[name=delivery]:focus').evaluate((radio) => radio.matches('[value=email]'))
        && await page.keyboard.press('ArrowDown');
    await until('#go');
    await page.keyboard.press('Enter');
    await expect(page.locator('#copy')).toBeVisible({ timeout: 30000 });
});

test('offline: nothing is lost and nothing is posted', async ({ context, page }) => {
    await open(page, 'ZZ TEST translation');
    const shown = await fill(page);
    const posts = [];
    page.on('request', (request) => request.method() === 'POST' && posts.push(request.url()));
    await context.setOffline(true);
    await page.locator('#review').click();
    await expect(page.locator('#offline')).toBeVisible();
    await expect(page.locator('#total')).toHaveText(shown);
    expect(posts).toEqual([]);
    await context.setOffline(false);
    await expect(page.locator('#offline')).toBeHidden();
    await page.locator('#review').click();
    await expect(page.locator('.sums .total dd')).toHaveText(shown);
});

test('double click on Create sends one invoice', async ({ page }) => {
    await open(page, 'ZZ TEST notary');
    await fill(page);
    await page.locator('#review').click();
    await page.locator('[name=delivery][value=link]').check();
    await page.locator('#go').dblclick();
    await expect(page.locator('#copy')).toBeVisible({ timeout: 30000 });
    await page.goto(`${BASE}/billing/panel/demo/`);
    await expect(page.locator('section.rec', { hasText: 'ZZ TEST notary' }).locator('.line')).toHaveCount(1);
});

test('two tabs on two records keep their own data', async ({ context, page }) => {
    const other = await context.newPage();
    await open(page, 'ZZ TEST triple seal');
    await open(other, 'ZZ TEST apostille 2');
    const first = await fill(page);
    await other.locator('#add-price').selectOption(await other.locator('#add-price option').nth(1).getAttribute('value'));
    await other.locator('[name=plan][value=full]').check();
    const second = await other.locator('#total').textContent();
    expect(first).not.toBe(second);
    await page.locator('#review').click();
    await other.locator('#review').click();
    await expect(page.locator('.sums .total dd')).toHaveText(first);
    await expect(other.locator('.sums .total dd')).toHaveText(second);
    await expect(page.locator('.kv')).toContainText('ZZ TEST triple seal');
    await expect(other.locator('.kv')).toContainText('ZZ TEST apostille 2');
});
