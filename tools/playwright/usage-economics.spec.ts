import {expect, Page, test} from '@playwright/test';

async function fixture(page: Page) {
  const requests: string[] = [], errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  const money = (amount: string|null, count = 1) => ({amount, records_with_value: amount === null ? 0 : count, records_without_value: amount === null ? 1 : 0});
  const token = {known_sum: 12, records_with_value: 1, records_without_value: 1};
  const group = {purpose: 'context-maintenance', configured_model_id: 'fixture', attempts: 2,
    reported_account_cost_usd: money('0'), configured_estimate_usd: money('0.000001'),
    reported_upstream_cost_usd: money('0.0000001'), tool_reported_estimate_usd: money(null),
    tokens: {prompt_tokens: token, completion_tokens: token}, known_local_api_no_charge_records: 0,
    reported_cost_currency_unavailable_records: 1};
  const session = {id: 'a', title: 'Synthetic usage', model: 'fixture', revision: 1,
    messages: [{id: 'm', role: 'assistant', content: 'A synthetic passage.', timestamp: '2026-10-16T12:00:00Z',
      accounting: {provider_id: 'route', model_id: 'model', reported_total_tokens: 20,
        reported_reasoning_tokens: 3, reported_cached_tokens: 5, cost_status: 'reported', cost_usd: 0}}]};
  let held: {release:()=>void, entered:boolean}|null = null;
  await page.route('**/*', async route => {
    const req = route.request(); if (req.resourceType() === 'document') return route.continue();
    const u = new URL(req.url()), p = u.pathname; let result: any = {};
    if (p === '/v1/workspaces') result = {default_workspace_id:'fixture',workspaces:[{id:'fixture',name:'Synthetic workspace',default_project_id:'fixture'}]};
    else if (p === '/v1/projects') result = {default_project_id:'fixture',projects:[{id:'fixture',name:'Synthetic project',workspace_id:'fixture',context_id:'fixture'}]};
    else if (p === '/v1/models') result = {default_model:'fixture',data:[{id:'fixture',label:'Fixture writer',available:true}]};
    else if (p === '/v1/system') result = {maintenance:{active:false},deployment:{version:'fixture',build_sha:'fixture'}};
    else if (p === '/v1/generation/settings') result = {available:true,enabled:true,version:0};
    else if (p === '/sessions/') result = {sessions:[session]};
    else if (p === '/sessions/a') result = session;
    else if (p === '/v1/generations') result = {generations:[]};
    else if (p === '/v1/prompt-drafts') result = {id:'draft',capability:'fixture',state:'editing',revision:0,content:''};
    else if (p === '/v1/markdown') result = {html:JSON.parse(req.postData()!).content};
    else if (p === '/v1/usage') {
      expect(req.method()).toBe('GET'); requests.push(u.search);
      if (held) { const h = held; held = null; h.entered = true; await new Promise<void>(resolve => h.release = resolve); }
      const conversation = u.searchParams.has('session_id');
      result = {totals:{...group, attempts:conversation?0:2, reported_account_cost_usd:money(conversation?null:'0')},groups:conversation?[]:[group],conflicting_execution_records:0};
    }
    else if (p === '/v1/chat/completions') throw new Error('Usage inspection must not submit a generation');
    else if (p.includes('characters')) result = {characters:[]};
    else if (p.includes('world-rules')) result = {rules:[]};
    else if (p.includes('forbidden')) result = {forbidden:[]};
    else if (p === '/v1/project') result = {version:1};
    else if (p.includes('artifacts')) result = {artifacts:[]};
    else if (p.includes('manuscript')) result = {nodes:[]};
    else if (p.includes('snapshots')) result = {snapshots:[]};
    await route.fulfill({json:result});
  });
  await page.goto('/'); await page.locator('button.session', {hasText:'Synthetic usage'}).click();
  return {requests, errors, hold(){const h={release:()=>{},entered:false}; held=h;return h;}};
}

test('usage distinguishes reported zero, estimates, upstream cost and missing coverage', async ({page}) => {
  const f = await fixture(page);
  await expect(page.locator('.message-accounting')).toContainText('3 reasoning within output');
  await expect(page.locator('.message-accounting')).toContainText('5 cached input');
  await expect(page.locator('.message-accounting')).toContainText('$0 (reported)');
  await page.getByRole('button', {name:'Usage',exact:true}).click();
  await expect(page.locator('#usage-overview')).toContainText('Reported account charges $0 (1 of 2 observed)');
  await expect(page.locator('#usage-groups')).toContainText('Context upkeep · Fixture writer');
  await expect(page.locator('#usage-groups')).toContainText('Upstream cost reported separately');
  await expect(page.locator('#usage-groups')).toContainText('excluded from USD totals');
  await page.screenshot({path:test.info().outputPath('usage-coverage.png')});
  await page.locator('#usage-scope').selectOption('conversation');
  await expect(page.locator('#usage-overview')).toContainText('0 recorded attempts');
  await expect(page.locator('#usage-overview')).toContainText('charges unavailable');
  expect(f.requests.at(-1)).toContain('session_id=a'); expect(f.errors).toEqual([]);
});

test('late project totals cannot replace a newer conversation response', async ({page}) => {
  const f = await fixture(page), held = f.hold();
  await page.locator('#open-usage').click();
  await expect.poll(()=>held.entered).toBe(true);
  await page.locator('#usage-scope').selectOption('conversation');
  await expect(page.locator('#usage-overview')).toContainText('0 recorded attempts');
  held.release();
  await expect(page.locator('#usage-groups')).toBeEmpty();
  await expect(page.locator('#usage-overview')).toContainText('0 recorded attempts');
  expect(f.errors).toEqual([]);
});
