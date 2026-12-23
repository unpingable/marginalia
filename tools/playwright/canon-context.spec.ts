import {expect, Page, test} from '@playwright/test';

async function fixture(page: Page) {
  const writes: any[] = [], errors: string[] = [];
  let conflict = false;
  let anchorToken = 'a'.repeat(64);
  let document: any = {schema_version:1,context_id:'fixture',version:0,events:[],world_before:[],narrative_before:[],claims:[]};
  const session = {id:'a',title:'Timeline fixture',model:'fixture',revision:1,messages:[]};
  page.on('pageerror', error => errors.push(error.message));
  await page.route('**/*', async route => {
    const req = route.request(); if (req.resourceType() === 'document') return route.continue();
    const p = new URL(req.url()).pathname; let result: any = {};
    if (p === '/v1/workspaces') result = {default_workspace_id:'fixture',workspaces:[{id:'fixture',name:'Synthetic workspace',default_project_id:'fixture'}]};
    else if (p === '/v1/projects') result = {default_project_id:'fixture',projects:[{id:'fixture',name:'Synthetic project',workspace_id:'fixture',context_id:'fixture'}]};
    else if (p === '/v1/models') result = {default_model:'fixture',data:[{id:'fixture',label:'Fixture writer',available:true}]};
    else if (p === '/v1/system') result = {maintenance:{active:false},deployment:{version:'fixture',build_sha:'fixture'}};
    else if (p === '/v1/generation/settings') result = {available:true,enabled:true,version:0};
    else if (p === '/sessions/') result = {sessions:[session]};
    else if (p === '/sessions/a') result = session;
    else if (p === '/v1/generations') result = {generations:[]};
    else if (p === '/v1/prompt-drafts') result = {id:'draft',capability:'fixture',state:'editing',revision:0,content:''};
    else if (p === '/v1/story/canon-context') {
      if (req.method() === 'PUT') {
        const body = req.postDataJSON(); writes.push(body);
        if (conflict) { await route.fulfill({status:409,json:{detail:'Canon context changed. Reload before saving.'}}); return; }
        if (body.claims.some((claim:any) => claim.source_sha256 !== anchorToken)) { await route.fulfill({status:422,json:{detail:'A linked fact changed. Reload and re-enter its metadata.'}}); return; }
        expect(body.expected_version).toBe(document.version);
        document = {...document,...body,version:document.version+1};
      }
      result = {document,anchors:[{id:'world-1',description:'Halo is Sergeant until the promotion.',source_sha256:anchorToken}],stale_claims:[],diagnostics:document.claims.length?[{classification:'temporal_transition',claims:[document.claims[0].id]}]:[]};
    }
    else if (p.includes('characters')) result = {characters:[]};
    else if (p.includes('world-rules')) result = {rules:[{id:'world-1',rule:'Halo is Sergeant until the promotion.'}]};
    else if (p.includes('forbidden')) result = {forbidden:[]};
    else if (p === '/v1/project') result = {version:1};
    else if (p.includes('artifacts')) result = {artifacts:[]};
    else if (p.includes('manuscript')) result = {nodes:[]};
    else if (p.includes('snapshots')) result = {snapshots:[]};
    else if (p === '/v1/chat/completions') throw new Error('Timeline editing must not generate');
    await route.fulfill({json:result});
  });
  await page.goto('/');
  await page.locator('button.session',{hasText:'Timeline fixture'}).click();
  await page.locator('#open-canon-context').click();
  await expect(page.locator('#canon-context-status')).toContainText('Saved context');
  return {writes,errors,conflict(){conflict=true;},changeSource(){anchorToken='b'.repeat(64);}};
}

test('author can save independent orders and claim context, then clear without altering canon',async ({page}) => {
  const f = await fixture(page);
  expect(f.writes).toEqual([]);
  for (const name of ['Before promotion','After promotion']) {
    await page.locator('#canon-event-label').fill(name);
    await page.locator('#canon-event-form button').click();
  }
  await page.locator('#canon-order-first').selectOption({label:'Before promotion'});
  await page.locator('#canon-order-second').selectOption({label:'After promotion'});
  await page.locator('#canon-order-form button').click();
  await page.locator('#canon-order-kind').selectOption('narrative_before');
  await page.locator('#canon-order-first').selectOption({label:'After promotion'});
  await page.locator('#canon-order-second').selectOption({label:'Before promotion'});
  await page.locator('#canon-order-form button').click();
  await page.locator('#canon-claim-subject').fill('Halo');
  await page.locator('#canon-claim-predicate').fill('rank');
  await page.locator('#canon-claim-value').fill('Sergeant');
  await page.locator('#canon-claim-until').selectOption({label:'After promotion'});
  await page.locator('#canon-add-claim').click();
  expect(f.writes).toHaveLength(0);
  await page.locator('#save-canon-context').click();
  await expect(page.locator('#canon-diagnostics')).toContainText('temporal transition');
  expect(f.writes[0].claims[0]).toMatchObject({anchor_id:'world-1',subject:'Halo',predicate:'rank',value:'Sergeant',source_sha256:'a'.repeat(64)});
  expect(f.writes[0].world_before[0]).toEqual([...f.writes[0].narrative_before[0]].reverse());
  await page.screenshot({path:test.info().outputPath('canon-context.png')});
  await page.locator('#clear-canon-context').click();
  await expect(page.locator('#canon-claims')).toBeEmpty();
  expect(f.writes).toHaveLength(1);
  await page.locator('#save-canon-context').click();
  await expect.poll(()=>f.writes.length).toBe(2);
  expect(f.writes[1]).toMatchObject({expected_version:1,events:[],claims:[]});
  expect(f.errors).toEqual([]);
});

test('a stale save retains draft edits and does not silently retry',async ({page}) => {
  const f = await fixture(page); f.conflict();
  await page.locator('#canon-event-label').fill('Unsaved arrival');
  await page.locator('#canon-event-form button').click();
  await page.locator('#save-canon-context').click();
  await expect(page.locator('#canon-context-status')).toContainText('Reload before saving');
  await expect(page.locator('#canon-events')).toContainText('Unsaved arrival');
  expect(f.writes).toHaveLength(1);
  expect(f.errors).toEqual([]);
});

test('new metadata saves the displayed source token and refuses a changed source',async ({page}) => {
  const f = await fixture(page);
  await page.locator('#canon-claim-subject').fill('Halo');
  await page.locator('#canon-claim-predicate').fill('rank');
  await page.locator('#canon-claim-value').fill('Sergeant');
  await page.locator('#canon-add-claim').click();
  f.changeSource();
  await page.locator('#save-canon-context').click();
  await expect(page.locator('#canon-context-status')).toContainText('A linked fact changed');
  expect(f.writes).toHaveLength(1);
  expect(f.writes[0].claims[0].source_sha256).toBe('a'.repeat(64));
  await expect(page.locator('#canon-claims')).toContainText('Sergeant');
  expect(f.errors).toEqual([]);
});
