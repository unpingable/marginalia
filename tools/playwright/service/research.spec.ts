import { test, expect, type Page } from '@playwright/test';

const premise = 'Transatlantic passenger airships are commonplace in our alternate 1910.';
const question = 'In actual history, what German passenger airships operated in 1910 around the time of our scene?';
const publicTerms = 'DELAG Deutschland 1910 passenger airship';

async function send(page: Page, question: string) {
  await page.locator('#prompt').fill(question);
  await expect(page.getByRole('button', {name: 'Send', exact: true})).toBeEnabled();
  await page.getByRole('button', {name: 'Send', exact: true}).click();
}

test('airship writer moves between writing and real sources in one conversation', async ({page}) => {
  await page.goto('/');
  const projectId = await page.locator('#project-select').inputValue();
  const title = `Synthetic 1910 airport ${Date.now()}`;
  const creation = await page.request.post('/sessions/', {data: {
    project_id: projectId, model: 'fixture-writer', title,
  }});
  expect(creation.ok()).toBeTruthy();
  const session = await creation.json();
  for (const [index, detail] of ['deck routines', 'baggage tags', 'boarding bell', 'cabin lists', 'Atlantic weather', 'landing fields', 'port schedule', 'porter dialogue'].entries()) {
    for (const role of ['user', 'assistant']) {
      const response = await page.request.post(`/sessions/${session.id}/messages`, {
        data: {role, outcome: 'authored', content: `Scene ${index + 1}. ${premise} We track ${detail}.`},
      });
      expect(response.ok()).toBeTruthy();
    }
  }
  await page.reload();
  await page.getByRole('button', {name: title, exact: true}).click();
  const mode = page.getByLabel('Mode', {exact: true});
  await expect(mode).toHaveValue('writing');

  await send(page, 'What passenger aviation existed around the time of our scene?');
  await expect(page.getByRole('button', {name: 'Keep writing'})).toBeVisible();
  await page.getByRole('button', {name: 'Keep writing'}).click();
  await expect(page.locator('article.assistant').last()).toContainText(
    'Transatlantic airship passengers were commonplace in 1910.',
    {timeout: 30_000},
  );
  await expect(page.getByRole('button', {name: 'Inspect source 1'})).toHaveCount(0);

  await send(page, question);
  const response = page.locator('article.assistant').last();
  await expect(response).toContainText('Possible fictional application', {timeout: 35_000});
  await expect(response).toContainText('routine Atlantic crossings in the alternate 1910');
  const citation = response.getByRole('button', {name: /^Inspect source /}).first();
  await expect(citation).toBeVisible();
  await citation.click();
  await expect(response.locator('details[open] a')).toHaveAttribute('href', /^https:\/\/en\.wikipedia\.org\/\?curid=/);
  await expect(response.locator('details[open] blockquote')).toContainText('1910');
  await response.getByRole('button', {name: 'Save research'}).click();
  await expect(response.getByRole('button', {name: 'Research saved'})).toBeVisible();

  await page.getByRole('button', {name:'Exploration', exact:true}).click();
  await page.getByRole('searchbox', {name:'Search artifacts'}).fill('passenger aviation');
  await page.locator('.artifact-card').getByText(question, {exact:true}).click();
  await page.getByRole('button', {name:'Use in next message'}).click();
  await send(page, 'In actual history, how did the R.34 differ from the ocean crossing in our scene?');
  await expect(page.locator('article.assistant').filter({hasText: 'Possible fictional application'})).toHaveCount(2, {timeout: 35_000});
  await expect(page.locator('article.assistant').last()).toContainText('Uncertainty');
  await expect(page.locator('article.assistant').last().locator('.research-finding').first()).toContainText('1919');

  await page.reload();
  if (await page.locator('#conversation-title').textContent() !== title) {
    await page.getByRole('button', {name: title, exact: true}).click();
  }
  await expect(mode).toHaveValue('writing');
  await expect(page.locator('#public-search')).toBeHidden();
  await page.getByRole('button', {name:'Exploration', exact:true}).click();
  await page.getByRole('searchbox', {name:'Search artifacts'}).fill('passenger aviation');
  await page.locator('.artifact-card').getByText(question, {exact:true}).click();
  await expect(page.locator('#artifact-content')).toHaveValue(/Sources/);
  await page.getByRole('button', {name:'Use in next message'}).click();
  await expect(page.locator('#clear-research-note')).toBeVisible();
  await send(page, 'Please draft the gangway with the detail we kept.');
  await expect(page.locator('article.assistant').last()).toContainText(
    'regular crossing.', {timeout:30_000},
  );
  await expect(page.locator('article.assistant').last()).toContainText('Writing');

  const committed = await (await page.request.get(`/sessions/${session.id}`)).json();
  const researchTurns = committed.messages.filter(message => message.research);
  expect(researchTurns).toHaveLength(2);
  expect(researchTurns[0].research.lookup.query).toBe('DELAG passenger airships 1910');
  expect(researchTurns[1].research.lookup.query).toBe('R33-class airship');
  const fork = await (await page.request.post(`/sessions/${session.id}/fork`, {data:{
    title: `Synthetic branch ${Date.now()}`, message_id: researchTurns[0].id,
  }})).json();
  expect(fork.messages.at(-1).research).toEqual(researchTurns[0].research);
  const project = await (await page.request.get(`/v1/project/export?project_id=${projectId}`)).json();
  const note = project.artifacts.find(item => item.artifact_type === 'research' && item.title === question);
  expect(note.research).toEqual(researchTurns[0].research);
  expect(project.manuscript.nodes).toHaveLength(0);
  expect(project.story_bible.world_rules).toHaveLength(0);
  expect(note.research.origin.session_id).toBe(session.id);
  const otherTitle = `Synthetic note reuse ${Date.now()}`;
  const other = await page.request.post('/sessions/', {data:{
    project_id: projectId, model:'fixture-writer', title:otherTitle,
  }});
  expect(other.ok()).toBeTruthy();
  await page.reload();
  await page.getByRole('button', {name:otherTitle, exact:true}).click();
  await page.getByRole('button', {name:'Exploration', exact:true}).click();
  await page.getByRole('searchbox', {name:'Search artifacts'}).fill('passenger aviation');
  await page.locator('.artifact-card').getByText(question, {exact:true}).click();
  await page.getByRole('button', {name:'Use in next message'}).click();
  await send(page, 'Draft the gangway here using our saved finding.');
  await expect(page.locator('article.assistant').last()).toContainText('regular crossing.', {timeout:30_000});

  const workspaces = await (await page.request.get('/v1/workspaces')).json();
  const backupRoute = `/v1/workspaces/${workspaces.workspaces[0].id}/backups`;
  const backup = await page.request.post(backupRoute);
  expect(backup.ok(), await backup.text()).toBeTruthy();
  const {filename} = await backup.json();
  const restored = await page.request.post(`${backupRoute}/${encodeURIComponent(filename)}/restore-test`);
  expect(restored.ok(), await restored.text()).toBeTruthy();

});

test('private overlap, fabricated citation, and cancellation preserve the ordinary conversation', async ({page}) => {
  await page.goto('/');
  const projectId = await page.locator('#project-select').inputValue();
  const title = `Synthetic controls ${Date.now()}`;
  const created = await (await page.request.post('/sessions/', {data:{
    project_id:projectId, model:'fixture-writer', title,
  }})).json();
  const user = await page.request.post(`/sessions/${created.id}/messages`, {data:{role:'user', content:premise}});
  expect(user.ok()).toBeTruthy();
  await page.reload();
  await page.getByRole('button', {name:title, exact:true}).click();
  const submissions: string[] = [];
  page.on('request', request => {
    if (new URL(request.url()).pathname === '/v1/chat/completions') submissions.push(request.url());
  });
  await send(page, 'Who was Hatshepsut?');
  await expect(page.getByLabel('Proposed Wikipedia search')).toHaveValue('Hatshepsut');
  await expect(page.getByRole('button', {name: 'Search Wikipedia'})).toBeEnabled();
  expect(submissions).toHaveLength(0);
  await page.locator('#prompt').fill('Continue the scene.');
  await expect(page.getByLabel('Proposed Wikipedia search')).toBeHidden();
  const mode = page.getByLabel('Mode', {exact:true});
  await mode.selectOption('research');
  await expect(page.locator('#public-search')).toBeEnabled();
  await page.locator('#public-search').fill('Blue doors concealed the silent Merrow');
  await send(page, 'Blue doors concealed the silent Merrow. How were bulkheads designed?');
  await expect(page.locator('#messages')).toContainText('repeats a passage');

  await page.locator('#public-search').fill(publicTerms);
  await send(page, 'Invent a citation');
  await expect(page.locator('#messages')).toContainText('outside the retrieved evidence', {timeout:35_000});
  await expect(page.locator('article.assistant')).toHaveCount(0);

  const queued = page.waitForResponse(response =>
    new URL(response.url()).pathname === '/v1/chat/completions' && response.status() === 202);
  await send(page, 'Wait for cancellation');
  await queued;
  await expect(mode).toBeDisabled();
  await page.getByRole('button', {name:'Cancel research', exact:true}).click();
  await expect(page.locator('#messages')).toContainText('Research cancelled.');
  await expect(page.locator('#prompt')).toHaveValue('Wait for cancellation', {timeout:35_000});
  await expect(mode).toBeEnabled();
  await mode.selectOption('writing');
  await send(page, 'Continue the scene.');
  await expect(page.locator('article.assistant').last()).toContainText(premise, {timeout:30_000});
});
