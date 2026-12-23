import { expect, Page, test } from '@playwright/test';

async function mockWritingRoom(page: Page, available: boolean, enabled = false) {
  const savedSettings: Array<Record<string, unknown>> = [];
  let currentEnabled = enabled;
  let currentFallback: unknown = null;
  let currentVersion = 0;
  await page.route('**/*', async (route) => {
    const request = route.request();
    if (request.resourceType() === 'document') return route.continue();
    const path = new URL(request.url()).pathname;
    let body: Record<string, unknown> = {};
    if (path === '/v1/workspaces') {
      body = {
        default_workspace_id: 'writing',
        workspaces: [{ id: 'writing', name: 'Writing', default_project_id: 'default' }],
      };
    } else if (path === '/v1/projects') {
      body = {
        workspace_id: 'writing',
        default_project_id: 'default',
        projects: [{ id: 'default', name: 'Novel', context_id: 'test', workspace_id: 'writing' }],
      };
    } else if (path === '/v1/project') {
      body = request.method() === 'PUT' ? JSON.parse(request.postData() || '{}') : {
        version: 1,
        project_brief: '',
        collaborator_stance: '',
        voice_style_guidance: '',
        has_guidance: false,
      };
    } else if (path === '/v1/generation/settings') {
      if (request.method() === 'PUT') {
        const saved = JSON.parse(request.postData() || '{}');
        if (saved.expected_version !== currentVersion) {
          return route.fulfill({
            status: 409,
            contentType: 'application/json',
            body: JSON.stringify({ detail: { message: 'generation settings version conflict' } }),
          });
        }
        savedSettings.push(saved);
        currentEnabled = Boolean(saved.enabled);
        currentFallback = saved.fallback_model;
        currentVersion += 1;
      }
      body = {
        available,
        enabled: currentEnabled,
        version: currentVersion,
        policy_semantics: 'generation-enabled/v1',
        fallback_model: currentFallback,
        status: available ? 'ready' : 'The durable generation worker is unavailable.',
      };
    } else if (path === '/v1/models') {
      body = {
        default_model: 'primary',
        data: [
          { id: 'primary', label: 'Primary', available: true },
          { id: 'fallback', label: 'Fallback', available: true },
        ],
      };
    } else if (path === '/v1/backends') {
      body = { connected: true };
    } else if (path === '/v1/system') {
      body = { maintenance: { active: false }, deployment: { version: 'test', build_sha: 'test' } };
    } else if (path === '/sessions/') {
      body = { sessions: [] };
    } else if (path.includes('/compile')) {
      body = { node_count: 0, word_count: 0, missing_artifact_ids: [] };
    } else if (path === '/v1/manuscript') {
      body = { nodes: [] };
    } else if (path.includes('/v1/story/characters')) {
      body = { characters: [] };
    } else if (path.includes('/v1/story/world-rules')) {
      body = { rules: [] };
    } else if (path.includes('/v1/story/forbidden')) {
      body = { forbidden: [] };
    } else if (path === '/v1/entities') {
      body = { entities: [] };
    } else if (path.includes('/v1/story/captures')) {
      body = { captures: [] };
    } else if (path === '/v1/artifacts') {
      body = { artifacts: [] };
    } else if (path === '/v1/project/snapshots') {
      body = { snapshots: [] };
    } else if (path === '/v1/governed-chat/pending') {
      body = { pending: null };
    } else if (path === '/v1/markdown') {
      const posted = JSON.parse(request.postData() || '{}');
      body = { html: posted.content || '' };
    }
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
  });
  return savedSettings;
}

async function mockWorkingCopyArtifact(page: Page, shared: { content: string; revision: number }) {
  await page.route('**/v1/artifacts**', async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const artifact = {
      id: 'draft-1', title: 'Shared draft', kind: 'markdown', artifact_type: 'draft',
      project_id: 'default', provenance: {}, status: 'drafting', tags: [], trashed_at: null,
      working_copy_updated_at: shared.revision ? '2026-09-21T00:00:00Z' : null,
      working_copy_base_version: shared.revision ? 1 : null,
      working_copy_revision: shared.revision, language: '', current_version: 1,
      created_at: '2026-09-21T00:00:00Z', updated_at: '2026-09-21T00:00:00Z',
      versions: [{ version: 1, created_at: '2026-09-21T00:00:00Z' }],
    };
    if (path === '/v1/artifacts') {
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ artifacts: [artifact] }) });
    }
    if (path === '/v1/artifacts/draft-1' && request.method() === 'GET') {
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true, artifact, content: 'Committed', working_copy: shared.revision ? shared.content : null }) });
    }
    if (path === '/v1/artifacts/draft-1/working-copy' && request.method() === 'PUT') {
      const posted = JSON.parse(request.postData() || '{}');
      if (posted.expected_working_copy_revision !== shared.revision) {
        return route.fulfill({ status: 409, contentType: 'application/json', body: JSON.stringify({ ok: false, error: { code: 'stale_working_copy', message: 'This draft changed in another editor.' } }) });
      }
      shared.content = posted.content;
      shared.revision += 1;
      artifact.working_copy_revision = shared.revision;
      artifact.working_copy_updated_at = '2026-09-21T00:00:01Z';
      artifact.working_copy_base_version = 1;
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true, artifact }) });
    }
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({}) });
  });
}

async function mockNavigationArtifacts(page: Page, hold: { open?: Promise<void>; save?: Promise<void> }) {
  const writes: Array<{id: string; content: string}> = [];
  const revisions = new Map([['draft-a', 0], ['draft-b', 0]]);
  const artifact = (id: string) => ({
    id, title: id === 'draft-a' ? 'Draft A' : 'Draft B', kind: 'markdown',
    artifact_type: 'draft', project_id: 'default', provenance: {}, status: 'drafting',
    tags: [], trashed_at: null, working_copy_updated_at: null,
    working_copy_base_version: null, working_copy_revision: revisions.get(id),
    current_version: 1, versions: [{version: 1, created_at: '2026-10-22T00:00:00Z'}],
  });
  await page.route('**/v1/artifacts**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === '/v1/artifacts') return route.fulfill({json: {artifacts: [...revisions.keys()].map(artifact)}});
    const id = path.split('/')[3];
    if (request.method() === 'PUT') {
      const posted = request.postDataJSON();
      if (posted.expected_working_copy_revision !== revisions.get(id)) {
        return route.fulfill({status: 409, json: {error: {code: 'stale_working_copy', message: 'Working copy changed'}}});
      }
      writes.push({id, content: posted.content});
      revisions.set(id, (revisions.get(id) || 0) + 1);
      const saved = {...artifact(id), working_copy_updated_at: '2026-10-22T00:00:01Z'};
      if (id === 'draft-a' && hold.save) await hold.save;
      return route.fulfill({json: {artifact: saved}});
    }
    if (id === 'draft-a' && hold.open) await hold.open;
    return route.fulfill({json: {artifact: artifact(id), content: `Original ${id}`, working_copy: null}});
  });
  return writes;
}

test('late draft opening cannot replace the most recently selected artifact', async ({page}) => {
  await mockWritingRoom(page, true, true);
  let release!: () => void;
  const hold = {open: new Promise<void>(resolve => {release = resolve;})};
  await mockNavigationArtifacts(page, hold);
  await page.goto('/');
  await page.getByRole('button', {name: 'Exploration', exact: true}).click();
  const first = page.waitForRequest(request => new URL(request.url()).pathname === '/v1/artifacts/draft-a');
  await page.getByText('Draft A', {exact: true}).click();
  await first;
  await page.getByText('Draft B', {exact: true}).click();
  await expect(page.locator('#artifact-title')).toHaveValue('Draft B');
  release();
  await expect(page.locator('#artifact-title')).toHaveValue('Draft B');
  await page.waitForTimeout(150);
  await expect(page.locator('#artifact-content')).toHaveValue('Original draft-b');
});

test('late autosave acknowledgement cannot retarget the next artifact edit', async ({page}) => {
  await mockWritingRoom(page, true, true);
  let release!: () => void;
  const hold = {save: new Promise<void>(resolve => {release = resolve;})};
  const writes = await mockNavigationArtifacts(page, hold);
  await page.goto('/');
  await page.getByRole('button', {name: 'Exploration', exact: true}).click();
  await page.getByText('Draft A', {exact: true}).click();
  await page.locator('#artifact-content').fill('A saved text');
  await expect.poll(() => writes.length).toBe(1);
  await page.getByText('Draft B', {exact: true}).click();
  await expect(page.locator('#artifact-title')).toHaveValue('Draft B');
  const ack = page.waitForResponse(response => response.request().method() === 'PUT');
  release(); await ack;
  await page.locator('#artifact-content').fill('B must stay in B');
  await expect.poll(() => writes.length).toBe(2);
  expect(writes).toEqual([{id: 'draft-a', content: 'A saved text'}, {id: 'draft-b', content: 'B must stay in B'}]);
});

test('queued prompt drafts keep their original project through navigation', async ({page}) => {
  await mockWritingRoom(page, true, true);
  await page.route('**/v1/projects?**', route => route.fulfill({json: {
    default_project_id: 'default', projects: [
      {id: 'default', name: 'Project A', workspace_id: 'writing'},
      {id: 'other', name: 'Project B', workspace_id: 'writing'},
    ],
  }}));
  let release!: () => void;
  const createHeld = new Promise<void>(resolve => {release = resolve;});
  const records = new Map<string, any>();
  const writes: Array<{project: string; content: string}> = [];
  await page.route('**/v1/prompt-drafts**', async route => {
    const request = route.request(); const url = new URL(request.url());
    if (request.method() === 'POST') {
      const project = request.postDataJSON().project_id;
      const draft = {id: `draft-${project}`, capability: `cap-${project}`, project_id: project, revision: 0, content: '', state: 'editing'};
      records.set(draft.id, draft);
      if (project === 'default') await createHeld;
      return route.fulfill({json: draft});
    }
    const draft = records.get(url.pathname.split('/').pop()!);
    if (!draft || draft.project_id !== url.searchParams.get('project_id')) return route.fulfill({status: 404, json: {}});
    if (request.method() === 'PUT') {
      const posted = request.postDataJSON(); writes.push({project: draft.project_id, content: posted.content});
      draft.content = posted.content; draft.revision += 1;
    }
    return route.fulfill({json: draft});
  });
  await page.goto('/');
  await page.locator('#prompt').fill('A first draft');
  await expect.poll(() => records.size).toBe(1);
  await page.locator('#prompt').fill('A latest draft');
  await page.locator('#project-select').selectOption('other');
  await expect(page.locator('#prompt')).toHaveValue('');
  await page.locator('#prompt').fill('B draft');
  release();
  await expect.poll(() => writes.some(write => write.project === 'other' && write.content === 'B draft')).toBe(true);
  expect(writes.filter(write => write.project === 'other').every(write => write.content === 'B draft')).toBe(true);
  await expect.poll(() => records.get('draft-default')?.content).toBe('A latest draft');
  expect(records.get('draft-other')?.content).toBe('B draft');
  await page.locator('#project-select').selectOption('default');
  await expect(page.locator('#prompt')).toHaveValue('A latest draft');
});

test('draft debounce retains the original destination after immediate navigation', async ({page}) => {
  await mockWritingRoom(page, true, true);
  const writes = await mockNavigationArtifacts(page, {});
  await page.goto('/');
  await page.getByRole('button', {name: 'Exploration', exact: true}).click();
  await page.getByText('Draft A', {exact: true}).click();
  await page.locator('#artifact-content').fill('A just before leaving');
  await page.getByText('Draft B', {exact: true}).click();
  await expect.poll(() => writes).toEqual([{id: 'draft-a', content: 'A just before leaving'}]);
  await expect(page.locator('#artifact-content')).toHaveValue('Original draft-b');
});

test('successive edits wait for the previous autosave revision', async ({page}) => {
  await mockWritingRoom(page, true, true);
  let release!: () => void;
  const writes = await mockNavigationArtifacts(page, {save: new Promise<void>(resolve => {release = resolve;})});
  await page.goto('/');
  await page.getByRole('button', {name: 'Exploration', exact: true}).click();
  await page.getByText('Draft A', {exact: true}).click();
  await page.locator('#artifact-content').fill('First edit');
  await expect.poll(() => writes.length).toBe(1);
  await page.locator('#artifact-content').fill('Latest edit');
  await page.waitForTimeout(1000);
  expect(writes).toHaveLength(1);
  release();
  await expect.poll(() => writes).toEqual([{id: 'draft-a', content: 'First edit'}, {id: 'draft-a', content: 'Latest edit'}]);
  await expect(page.locator('#working-copy-conflict')).toBeHidden();
  await expect(page.locator('#artifact-content')).toHaveValue('Latest edit');
});

test('navigation while send awaits a draft cannot create a conversation in another project', async ({page}) => {
  await mockWritingRoom(page, true, true);
  await page.route('**/v1/projects?**', route => route.fulfill({json: {default_project_id: 'default', projects: [
    {id: 'default', name: 'Project A', workspace_id: 'writing'}, {id: 'other', name: 'Project B', workspace_id: 'writing'},
  ]}}));
  const shared = {record: null as PromptRecord | null, puts: 0, deletes: 0, deleteBodies: [] as any[]};
  await mockPromptDraftLifecycle(page, shared);
  let release!: () => void;
  const held = new Promise<void>(resolve => {release = resolve;}); let started = false;
  await page.route('**/v1/prompt-drafts', async route => {
    if (route.request().method() === 'POST') {started = true; await held;}
    return route.fallback();
  });
  const conversations: string[] = []; let chats = 0;
  await page.route('**/sessions/**', route => {
    if (route.request().method() === 'POST') conversations.push(route.request().postDataJSON().project_id);
    return route.fulfill({json: {sessions: []}});
  });
  await page.route('**/v1/chat/completions', route => {chats += 1; return route.fulfill({status: 500, json: {}});});
  await page.goto('/');
  await page.locator('#prompt').fill('A request');
  await expect.poll(() => started).toBe(true);
  await page.locator('#send').click();
  await page.locator('#project-select').selectOption('other');
  release();
  await expect.poll(() => shared.puts).toBeGreaterThan(0);
  await page.waitForTimeout(150);
  expect(conversations).toEqual([]); expect(chats).toBe(0);
  await expect(page.locator('#prompt')).toHaveValue('');
});

test('slow project reads cannot replace the new project direction or conversation list', async ({page}) => {
  await mockWritingRoom(page, true, true);
  await page.route('**/v1/projects?**', route => route.fulfill({json: {default_project_id: 'default', projects: [
    {id: 'default', name: 'Project A', workspace_id: 'writing'},
    {id: 'other', name: 'Project B', workspace_id: 'writing'},
    {id: 'third', name: 'Project C', workspace_id: 'writing'},
  ]}}));
  let release!: () => void;
  const held = new Promise<void>(resolve => {release = resolve;});
  await page.route('**/v1/project?**', async route => {
    const project = new URL(route.request().url()).searchParams.get('project_id');
    if (project === 'other') await held;
    return route.fulfill({json: {version: 1, project_brief: `${project} direction`, collaborator_stance: '', voice_style_guidance: '', has_guidance: true}});
  });
  await page.route('**/sessions/?**', async route => {
    const project = new URL(route.request().url()).searchParams.get('project_id');
    if (project === 'other') await held;
    return route.fulfill({json: {sessions: [{id: `session-${project}`, title: `${project} conversation`}]}});
  });
  await page.goto('/');
  const started = page.waitForRequest(request => new URL(request.url()).pathname === '/v1/project' && new URL(request.url()).searchParams.get('project_id') === 'other');
  await page.locator('#project-select').selectOption('other'); await started;
  await page.locator('#project-select').selectOption('third');
  await expect(page.locator('#guidance-summary')).toHaveText('third direction');
  await expect(page.locator('#sessions')).toContainText('third conversation');
  const completed = page.waitForResponse(response => new URL(response.url()).pathname === '/v1/project' && new URL(response.url()).searchParams.get('project_id') === 'other');
  release(); await completed; await page.waitForTimeout(150);
  await expect(page.locator('#guidance-summary')).toHaveText('third direction');
  await expect(page.locator('#sessions')).toContainText('third conversation');
});

test('prompt save failure is visible while the typed text stays in place', async ({page}) => {
  await mockWritingRoom(page, true, true);
  await mockPromptDraftLifecycle(page, {record: null, puts: 0, deletes: 0, deleteBodies: []});
  await page.route('**/v1/prompt-drafts/**', route => {
    if (route.request().method() === 'PUT') return route.fulfill({status: 503, json: {detail: 'Temporarily unavailable'}});
    return route.fallback();
  });
  await page.goto('/');
  await page.locator('#prompt').fill('Keep this unsaved prompt');
  await expect(page.locator('#toast')).toContainText('Your prompt could not be saved');
  await expect(page.locator('#prompt')).toHaveValue('Keep this unsaved prompt');
});

test('prompt save status waits for the latest acknowledged text', async ({page}) => {
  await mockWritingRoom(page, true, true);
  const shared = {record: null as PromptRecord | null, puts: 0, deletes: 0, deleteBodies: [] as any[]};
  await mockPromptDraftLifecycle(page, shared);
  let releaseFirst!: () => void, releaseSecond!: () => void;
  const first = new Promise<void>(resolve => {releaseFirst = resolve;});
  const second = new Promise<void>(resolve => {releaseSecond = resolve;}); let entered = 0;
  await page.route('**/v1/prompt-drafts/**', async route => {
    if (route.request().method() === 'PUT') {entered += 1; await (entered === 1 ? first : second);}
    return route.fallback();
  });
  await page.goto('/'); await page.locator('#prompt').fill('Earlier text');
  await expect.poll(() => entered).toBe(1);
  await expect(page.locator('#prompt-save-status')).toHaveText('Saving…');
  await page.locator('#prompt').fill('Latest text'); releaseFirst();
  await expect.poll(() => entered).toBe(2);
  await expect(page.locator('#prompt-save-status')).toHaveText('Saving…');
  expect(shared.record?.content).toBe('Earlier text');
  releaseSecond(); await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  expect(shared.record?.content).toBe('Latest text');
});

test('explicit prompt retry reads the current revision after a lost acknowledgement', async ({page}) => {
  await mockWritingRoom(page, true, true);
  const shared = {record: null as PromptRecord | null, puts: 0, deletes: 0, deleteBodies: [] as any[]};
  await mockPromptDraftLifecycle(page, shared);
  let lost = false; const requests: string[] = [];
  await page.route('**/v1/prompt-drafts/**', async route => {
    const request = route.request(); requests.push(request.method());
    if (request.method() === 'PUT' && !lost) {
      lost = true; shared.record!.content = request.postDataJSON().content; shared.record!.revision += 1;
      return route.abort('connectionreset');
    }
    return route.fallback();
  });
  await page.goto('/'); await page.locator('#prompt').fill('Exact retained text');
  await expect(page.locator('#prompt-save-status')).toContainText('Not saved');
  await expect(page.locator('#retry-prompt-save')).toBeVisible();
  await page.locator('#retry-prompt-save').click();
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  expect(requests).toEqual(['PUT', 'GET', 'PUT']);
  expect(shared.record?.content).toBe('Exact retained text');
  expect(shared.record?.revision).toBe(2);
  await expect(page.locator('#retry-prompt-save')).toBeHidden();
});

test('clearing a saved prompt persists the empty text through reload', async ({page}) => {
  await mockWritingRoom(page, true, true);
  const shared = {record: null as PromptRecord | null, puts: 0, deletes: 0, deleteBodies: [] as any[]};
  await mockPromptDraftLifecycle(page, shared);
  await page.goto('/'); await page.locator('#prompt').fill('Delete this draft text');
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  await page.locator('#prompt').fill('');
  await expect.poll(() => shared.record?.content).toBe('');
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  await page.reload(); await expect(page.locator('#prompt')).toHaveValue('');
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
});

test('a stalled prompt save becomes visibly unsaved at its deadline', async ({page}) => {
  await mockWritingRoom(page, true, true);
  await mockPromptDraftLifecycle(page, {record: null, puts: 0, deletes: 0, deleteBodies: []});
  let release!: () => void; const held = new Promise<void>(resolve => {release = resolve;}); let entered = false;
  await page.route('**/v1/prompt-drafts/**', async route => {
    if (route.request().method() === 'PUT') {entered = true; await held; if (route.request().failure()) return;}
    return route.fallback();
  });
  await page.goto('/'); await page.clock.install();
  await page.locator('#prompt').fill('Keep this timed-out draft');
  await expect.poll(() => entered).toBe(true); await page.clock.fastForward(15_001);
  await expect(page.locator('#prompt-save-status')).toContainText('Not saved');
  await expect(page.locator('#retry-prompt-save')).toBeEnabled();
  await expect(page.locator('#prompt')).toHaveValue('Keep this timed-out draft'); release();
});

test('unsaved direction changes require an explicit discard on Close and Escape', async ({page}) => {
  await mockWritingRoom(page, true, true); await page.goto('/');
  await page.locator('#edit-project').click(); await page.locator('#project-brief').fill('Unsaved direction');
  page.once('dialog', dialog => dialog.dismiss()); await page.locator('#close-project').click();
  await expect(page.locator('#project-settings')).toBeVisible();
  await expect(page.locator('#project-brief')).toHaveValue('Unsaved direction');
  expect(await page.evaluate(() => {const event = new Event('beforeunload', {cancelable: true}); return window.dispatchEvent(event);})).toBe(false);
  page.once('dialog', dialog => dialog.accept()); await page.keyboard.press('Escape');
  await expect(page.locator('#project-settings')).toBeHidden();
  await page.locator('#edit-project').click(); await expect(page.locator('#project-brief')).toHaveValue('');
});

test('late conversation creation failure cannot restore another project prompt', async ({page}) => {
  await mockWritingRoom(page, true, true);
  await page.route('**/v1/projects?**', route => route.fulfill({json: {default_project_id: 'default', projects: [
    {id: 'default', name: 'Project A', workspace_id: 'writing'}, {id: 'other', name: 'Project B', workspace_id: 'writing'},
  ]}}));
  await mockPromptDraftLifecycle(page, {record: null, puts: 0, deletes: 0, deleteBodies: []});
  let release!: () => void;
  const held = new Promise<void>(resolve => {release = resolve;}); let started = false; let chats = 0;
  await page.route('**/sessions/**', async route => {
    if (route.request().method() === 'POST') {started = true; await held; return route.fulfill({status: 503, json: {detail: 'Old project setup failed'}});}
    return route.fulfill({json: {sessions: []}});
  });
  await page.route('**/v1/chat/completions', route => {chats += 1; return route.fulfill({status: 503, json: {}});});
  await page.goto('/'); await page.locator('#prompt').fill('Only Project A text');
  await page.locator('#send').click(); await expect.poll(() => started).toBe(true);
  await page.locator('#project-select').selectOption('other');
  await expect(page.locator('#prompt')).toHaveValue('');
  const response = page.waitForResponse(response => response.request().method() === 'POST' && new URL(response.url()).pathname === '/sessions/');
  release(); await response; await page.waitForTimeout(150);
  expect(chats).toBe(0);
  await expect(page.locator('#prompt')).toHaveValue('');
  await expect(page.locator('#messages')).not.toContainText('Old project setup failed');
});

test('conflict refresh preserves text typed while the fresh observation is pending', async ({page}) => {
  await mockWritingRoom(page, true, true);
  const shared = {content: '', revision: 0};
  await mockWorkingCopyArtifact(page, shared);
  let release!: () => void;
  const held = new Promise<void>(resolve => {release = resolve;}); let gets = 0; let started = false;
  await page.route('**/v1/artifacts/draft-1?**', async route => {
    if (route.request().method() === 'GET' && ++gets > 1) {started = true; await held;}
    return route.fallback();
  });
  await page.goto('/'); await page.getByRole('button', {name: 'Exploration', exact: true}).click();
  await page.getByText('Shared draft', {exact: true}).click();
  shared.content = 'Other saved text'; shared.revision = 1;
  await page.locator('#artifact-content').fill('My first text');
  await expect.poll(() => started).toBe(true);
  await page.locator('#artifact-content').fill('My latest text during the fresh read');
  release(); await expect(page.locator('#working-copy-conflict')).toBeVisible();
  await expect(page.locator('#artifact-content')).toHaveValue('My latest text during the fresh read');
  await page.locator('#artifact-content').fill('An explicit final choice');
  await page.getByRole('button', {name: 'Retry saving my text'}).click();
  await expect.poll(() => shared.content).toBe('An explicit final choice');
});

test('conflict retry acknowledgement keeps newer edits unsaved until an explicit choice', async ({page}) => {
  await mockWritingRoom(page, true, true);
  const shared = {content: '', revision: 0};
  await mockWorkingCopyArtifact(page, shared);
  await page.goto('/'); await page.getByRole('button', {name: 'Exploration', exact: true}).click();
  await page.getByText('Shared draft', {exact: true}).click();
  shared.content = 'Other saved text'; shared.revision = 1;
  await page.locator('#artifact-content').fill('My first choice');
  await expect(page.locator('#working-copy-conflict')).toBeVisible();
  let release!: () => void;
  const held = new Promise<void>(resolve => {release = resolve;});
  await page.route('**/v1/artifacts/draft-1/working-copy?**', async route => {
    const posted = route.request().postDataJSON();
    expect(posted.expected_working_copy_revision).toBe(shared.revision);
    shared.content = posted.content; shared.revision += 1;
    const artifact = {id: 'draft-1', working_copy_revision: shared.revision, working_copy_updated_at: '2026-10-22T00:00:02Z'};
    await held; return route.fulfill({json: {artifact}});
  });
  await page.getByRole('button', {name: 'Retry saving my text'}).click();
  await expect.poll(() => shared.content).toBe('My first choice');
  await page.locator('#artifact-content').fill('Newer edit while retry was pending');
  const ack = page.waitForResponse(response => response.request().method() === 'PUT');
  release(); await ack;
  await expect(page.locator('#working-copy-conflict')).toBeVisible();
  await expect(page.locator('#artifact-content')).toHaveValue('Newer edit while retry was pending');
  await expect(page.locator('#artifact-save-state')).toContainText('newer edits are still here');
  expect(shared.content).toBe('My first choice');
  await page.getByRole('button', {name: 'Retry saving my text'}).click();
  await expect.poll(() => shared.content).toBe('Newer edit while retry was pending');
  await expect(page.locator('#working-copy-conflict')).toBeHidden();
});

test('stale draft autosave retains mine and requires an explicit fresh retry', async ({ browser }) => {
  const shared = { content: '', revision: 0 };
  const first = await browser.newPage();
  const second = await browser.newPage();
  for (const page of [first, second]) {
    await mockWritingRoom(page, true, true);
    await mockWorkingCopyArtifact(page, shared);
    await page.goto('/');
    await page.getByRole('button', { name: 'Exploration' }).click();
    await page.getByText('Shared draft', { exact: true }).click();
  }
  await first.locator('#artifact-content').fill('TAB A durable text');
  await first.waitForTimeout(1100);
  await second.locator('#artifact-content').fill('TAB B local text');
  await second.waitForTimeout(1100);
  await expect(second.locator('#working-copy-conflict')).toBeVisible();
  await expect(second.locator('#artifact-content')).toHaveValue('TAB B local text');
  await expect(second.locator('#working-copy-conflict-current')).toContainText('TAB A durable text');
  await second.getByRole('button', { name: 'Retry saving my text' }).click();
  await expect(second.locator('#working-copy-conflict')).toBeHidden();
  expect(shared.content).toBe('TAB B local text');
  await first.close();
  await second.close();
});

test('preconversation server draft restores only its capability tab and never creates a conversation', async ({ browser }) => {
  const records = new Map<string, any>(); let sessions = 0; let chats = 0;
  async function drafts(page: Page) {
    await page.route('**/v1/prompt-drafts**', async (route) => {
      const request = route.request(); const url = new URL(request.url()); const path = url.pathname;
      if (request.method() === 'POST') {
        const id = 'draft-a'; const capability = 'capability-a'; records.set(id, {id, capability, project_id: 'default', revision: 0, content: '', state: 'editing'});
        return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(records.get(id))});
      }
      const id = path.split('/').pop()!; const saved = records.get(id);
      if (!saved || request.headers()['x-marginalia-draft-capability'] !== saved.capability || url.searchParams.get('project_id') !== 'default') return route.fulfill({status: 404, body: '{}'});
      if (request.method() === 'GET') return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(saved)});
      if (request.method() === 'PUT') { const body = JSON.parse(request.postData() || '{}'); if (body.expected_revision !== saved.revision) return route.fulfill({status: 409, contentType: 'application/json', body: JSON.stringify({detail: {code: 'stale_prompt_draft'}})}); saved.content = body.content; saved.revision += 1; }
      return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(saved)});
    });
  }
  const first = await browser.newPage(); await mockWritingRoom(first, true, true); await drafts(first);
  await first.route('**/sessions/**', async (route) => { if (route.request().method() === 'POST') sessions += 1; await route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({sessions: []})}); });
  await first.route('**/v1/chat/completions', async (route) => { chats += 1; await route.fulfill({status: 500, body: '{}'}); });
  await first.goto('/'); await first.locator('#prompt').fill('Sanitized preconversation text');
  await expect.poll(() => records.get('draft-a')?.content).toBe('Sanitized preconversation text');
  const restoredUrl = first.url(); await first.reload(); await expect(first.locator('#prompt')).toHaveValue('Sanitized preconversation text');
  expect(chats).toBe(0); expect(sessions).toBe(0);
  const blank = await browser.newPage(); await mockWritingRoom(blank, true, true); await drafts(blank); await blank.goto('/'); await expect(blank.locator('#prompt')).toHaveValue('');
  expect(blank.url()).not.toContain('prompt-draft='); expect(restoredUrl).toContain('prompt-draft=draft-a.capability-a');
  await first.close();
  const reopened = await browser.newPage(); await mockWritingRoom(reopened, true, true); await drafts(reopened);
  await reopened.goto(restoredUrl); await expect(reopened.locator('#prompt')).toHaveValue('Sanitized preconversation text');
  expect(sessions).toBe(0); expect(chats).toBe(0);
  await reopened.close(); await blank.close();
});

type PromptRecord = {id: string; capability: string; project_id: string; revision: number; content: string; state: 'editing' | 'submitted'; session_id?: string; client_request_id?: string};

async function mockPromptDraftLifecycle(page: Page, shared: {record: PromptRecord | null; puts: number; deletes: number; deleteBodies: any[]}) {
  await page.route('**/v1/prompt-drafts**', async (route) => {
    const request = route.request(); const url = new URL(request.url()); const path = url.pathname;
    if (path === '/v1/prompt-drafts' && request.method() === 'POST') {
      shared.record = {id: 'draft-life', capability: 'cap-life', project_id: 'default', revision: 0, content: '', state: 'editing'};
      return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(shared.record)});
    }
    const record = shared.record;
    if (!record || request.headers()['x-marginalia-draft-capability'] !== record.capability || url.searchParams.get('project_id') !== record.project_id) {
      return route.fulfill({status: 404, contentType: 'application/json', body: JSON.stringify({detail: 'not found'})});
    }
    if (path.endsWith('/submit') && request.method() === 'POST') {
      const body = JSON.parse(request.postData() || '{}');
      if (body.expected_revision !== record.revision) return route.fulfill({status: 409, contentType: 'application/json', body: JSON.stringify({detail: {code: 'stale_prompt_draft', current_revision: record.revision}})});
      record.state = 'submitted'; record.session_id = body.session_id; record.client_request_id = body.client_request_id; record.revision += 1;
      return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(record)});
    }
    if (request.method() === 'GET') return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(record)});
    if (request.method() === 'PUT') {
      const body = JSON.parse(request.postData() || '{}'); shared.puts += 1;
      if (body.expected_revision !== record.revision || record.state !== 'editing') return route.fulfill({status: 409, contentType: 'application/json', body: JSON.stringify({detail: {code: 'stale_prompt_draft', current_revision: record.revision}})});
      record.content = body.content; record.revision += 1;
      return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(record)});
    }
    if (request.method() === 'DELETE') {
      const body = JSON.parse(request.postData() || '{}'); shared.deleteBodies.push(body);
      if (body.expected_revision !== record.revision) return route.fulfill({status: 409, contentType: 'application/json', body: JSON.stringify({detail: {code: 'stale_prompt_draft', current_revision: record.revision}})});
      shared.deletes += 1; shared.record = null;
      return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({deleted: true})});
    }
    return route.fulfill({status: 405, body: '{}'});
  });
}

async function mockPromptSessionAndChat(page: Page, outcome: 'authored' | 'blocked' | 'timeout' | 'interrupted', counts: {sessions: number; chats: number}) {
  const session = {id: 'session-life', title: 'New conversation', model: 'primary', messages: [], message_count: 0, revision: 0};
  await page.route('**/sessions/**', async (route) => {
    const request = route.request(); const path = new URL(request.url()).pathname;
    if (path === '/sessions/' && request.method() === 'POST') { counts.sessions += 1; return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(session)}); }
    if (path === '/sessions/') return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({sessions: [session]})});
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(session)});
  });
  await page.route('**/v1/chat/completions', async (route) => {
    counts.chats += 1;
    if (outcome === 'interrupted') return route.abort('connectionreset');
    if (outcome === 'timeout') return route.fulfill({status: 504, contentType: 'application/json', body: JSON.stringify({detail: 'timed out'})});
    if (outcome === 'blocked') return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({outcome: 'blocked', failure_type: 'stale_context', message: 'refused'})});
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({outcome: 'authored', committed_messages: [{id: 'user-life', role: 'user', content: 'Lifecycle prompt'}, {id: 'assistant-life', role: 'assistant', content: 'Deterministic answer'}]})});
  });
}

test('preconversation draft clears once on authored success and explicit discard targets only itself', async ({browser}) => {
  const shared = {record: null as PromptRecord | null, puts: 0, deletes: 0, deleteBodies: [] as any[]};
  const counts = {sessions: 0, chats: 0};
  const page = await browser.newPage(); await mockWritingRoom(page, true, true); await mockPromptDraftLifecycle(page, shared); await mockPromptSessionAndChat(page, 'authored', counts);
  await page.goto('/'); await page.locator('#prompt').fill('Lifecycle prompt'); await expect.poll(() => shared.record?.content).toBe('Lifecycle prompt');
  await page.locator('#send').click(); await expect.poll(() => shared.deletes).toBe(1);
  await expect(page.locator('#prompt')).toHaveValue(''); expect(page.url()).not.toContain('prompt-draft=');
  expect(counts).toEqual({sessions: 1, chats: 1}); expect(shared.deleteBodies).toHaveLength(1);

  await page.locator('#prompt').fill('Discard only this'); await expect.poll(() => shared.record?.content).toBe('Discard only this');
  await page.locator('#discard-prompt-draft').click(); await expect.poll(() => shared.deletes).toBe(2);
  await expect(page.locator('#prompt')).toHaveValue(''); expect(counts).toEqual({sessions: 1, chats: 1});
  await page.close();
});

test('refusal timeout and interruption retain the submitted prompt draft', async ({browser}) => {
  for (const outcome of ['blocked', 'timeout', 'interrupted'] as const) {
    const shared = {record: null as PromptRecord | null, puts: 0, deletes: 0, deleteBodies: [] as any[]};
    const counts = {sessions: 0, chats: 0};
    const page = await browser.newPage(); await mockWritingRoom(page, true, true); await mockPromptDraftLifecycle(page, shared); await mockPromptSessionAndChat(page, outcome, counts);
    await page.goto('/'); await page.locator('#prompt').fill('Lifecycle prompt'); await expect.poll(() => shared.record?.content).toBe('Lifecycle prompt');
    const retainedUrl = page.url(); await page.locator('#send').click(); await expect.poll(() => shared.record?.state).toBe('submitted');
    await expect(page.locator('#prompt')).toHaveValue('Lifecycle prompt'); expect(shared.deletes).toBe(0); expect(counts).toEqual({sessions: 1, chats: 1});
    await page.reload(); await expect(page.locator('#prompt')).toHaveValue('Lifecycle prompt'); expect(page.url()).toBe(retainedUrl);
    await page.close();
  }
});

test('duplicated prompt-draft writer cannot overwrite and a fresh edit retries from observed revision', async ({browser}) => {
  const shared = {record: null as PromptRecord | null, puts: 0, deletes: 0, deleteBodies: [] as any[]};
  const first = await browser.newPage(); await mockWritingRoom(first, true, true); await mockPromptDraftLifecycle(first, shared); await first.goto('/');
  await first.locator('#prompt').fill('base'); await expect.poll(() => shared.record?.content).toBe('base'); const sharedUrl = first.url();
  const stale = await browser.newPage(); await mockWritingRoom(stale, true, true); await mockPromptDraftLifecycle(stale, shared); await stale.goto(sharedUrl); await expect(stale.locator('#prompt')).toHaveValue('base');
  await first.locator('#prompt').fill('winner'); await expect.poll(() => shared.record?.content).toBe('winner');
  await stale.locator('#prompt').fill('loser retained'); await expect(stale.locator('#prompt')).toHaveValue('loser retained');
  await expect.poll(() => shared.record?.content).toBe('winner');
  await stale.locator('#prompt').fill('explicit fresh retry'); await expect.poll(() => shared.record?.content).toBe('explicit fresh retry');
  await first.close(); await stale.close();
});

test('generated outline revision requires explicit choice and never retries a stale base', async ({ page }) => {
  await mockWritingRoom(page, true, true);
  const promptDraft = {record: null as PromptRecord | null, puts: 0, deletes: 0, deleteBodies: [] as any[]};
  await mockPromptDraftLifecycle(page, promptDraft);
  const artifact = { id: 'draft-1', title: 'Existing section', kind: 'markdown', artifact_type: 'draft', project_id: 'default', provenance: {}, status: 'drafting', tags: [], trashed_at: null, working_copy_updated_at: null, working_copy_base_version: null, working_copy_revision: 0, language: '', current_version: 1, created_at: '2026-09-21T00:00:00Z', updated_at: '2026-09-21T00:00:00Z', versions: [{version: 1, created_at: '2026-09-21T00:00:00Z'}] };
  let generatedPosts = 0; let genericPosts = 0; let manuscriptPatches = 0; let generatedPayload: Record<string, unknown> | null = null;
  await page.route('**/sessions/**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/sessions/' && route.request().method() === 'POST') return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({id: 'draft-session', title: 'Draft: Existing section', model: 'primary', messages: [], message_count: 0, revision: 0})});
    await route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({sessions: []})});
  });
  await page.route('**/v1/chat/completions', async (route) => route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({outcome: 'authored', committed_messages: [{id: 'u1', role: 'user', content: 'revise'}, {id: 'a1', role: 'assistant', content: 'generated revision'}]})}));
  await page.route('**/v1/manuscript**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (route.request().method() === 'PATCH') manuscriptPatches += 1;
    const body = path.includes('/compile') ? {node_count: 1, word_count: 1, missing_artifact_ids: []} : {nodes: [{id: 'node-1', kind: 'scene', title: 'Existing section', parent_id: null, position: 0, artifact_id: 'draft-1', status: 'drafting'}]};
    await route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify(body)});
  });
  await page.route('**/v1/artifacts**', async (route) => {
    const request = route.request(); const path = new URL(request.url()).pathname;
    if (path.endsWith('/generated-revision')) { generatedPosts += 1; generatedPayload = JSON.parse(request.postData() || '{}'); return route.fulfill({status: 409, contentType: 'application/json', body: JSON.stringify({ok: false, error: {code: 'stale_generated_revision_base', message: 'stale', details: {proposal: {source_message_id: 'a1'}}}})}); }
    if (path === '/v1/artifacts' && request.method() === 'POST') { genericPosts += 1; return route.fulfill({status: 201, contentType: 'application/json', body: JSON.stringify({ok: true, artifact: {...artifact, id: 'separate'}, content: 'generated revision'})}); }
    if (path === '/v1/artifacts') return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({artifacts: [artifact]})});
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({ok: true, artifact, content: 'base', working_copy: null})});
  });
  await page.on('dialog', dialog => dialog.dismiss());
  await page.goto('/');
  await page.getByRole('button', {name: 'Manuscript'}).click();
  await page.getByRole('button', {name: 'Draft', exact: true}).click();
  await expect(page.getByText('generated revision')).toBeVisible();
  await page.getByRole('button', {name: 'Keep this'}).click();
  await expect(page.locator('#generated-revision-choice')).toBeVisible();
  await page.locator('#generated-revision-destination').selectOption('revise');
  await page.locator('#artifact-create-form').evaluate((form: HTMLFormElement) => form.requestSubmit());
  await expect.poll(() => generatedPosts).toBe(1);
  await page.waitForTimeout(250);
  expect(generatedPayload).toEqual({base_artifact_id: 'draft-1', base_version: 1, expected_current_version: 1, expected_working_copy_revision: 0, source_conversation_id: 'draft-session', source_message_id: 'a1'});
  expect(generatedPosts).toBe(1); expect(genericPosts).toBe(0); expect(manuscriptPatches).toBe(0);
  await expect(page.locator('#artifact-create-dialog')).toBeVisible();
  await expect(page.locator('#new-artifact-content')).toHaveValue('generated revision');
  await page.locator('#generated-revision-destination').selectOption('separate');
  await page.locator('#artifact-create-form').evaluate((form: HTMLFormElement) => form.requestSubmit());
  await expect.poll(() => genericPosts).toBe(1);
  expect(manuscriptPatches).toBe(0);
});

test('generation control is prominent and unavailable state is explicit', async ({ page }) => {
  await mockWritingRoom(page, false);
  await page.goto('/');
  await expect(page.locator('#generation-switch')).toHaveText('Generation unavailable');
  await page.locator('#generation-switch').click();

  await expect(page.getByRole('heading', { name: 'Generation', exact: true })).toBeVisible();
  await expect(page.locator('#generation-enabled')).toBeDisabled();
  await expect(page.locator('#generation-reliability-status')).toContainText('unavailable');
  await expect(page.locator('#generation-unavailable-control')).toBeVisible();
  await expect(page.locator('#prompt')).toBeDisabled();
  await expect(page.locator('#send')).toBeDisabled();
  await expect(page.getByText('What does this change?')).toBeVisible();
});

test('paused composer exposes authorized enablement before submission', async ({ page }) => {
  const saved = await mockWritingRoom(page, true);
  await page.goto('/');
  await expect(page.locator('#generation-switch')).toHaveText('Generation paused');
  await expect(page.locator('#prompt')).toBeDisabled();
  await expect(page.locator('#send')).toBeDisabled();
  const paused = page.locator('#generation-paused-control');
  await expect(paused).toBeVisible();
  await expect(paused).toHaveText('Generation is paused for this project. Enable generation');
  await paused.click();

  await expect(page.locator('#generation-enabled')).toBeFocused();
  await page.locator('#generation-enabled').check();
  await expect(page.locator('#fallback-model')).toBeEnabled();
  await page.locator('#fallback-model').selectOption('fallback');
  await page.locator('#save-project').click();

  await expect.poll(() => saved.length).toBe(1);
  expect(saved[0]).toMatchObject({
    enabled: true, expected_version: 0, fallback_model: 'fallback',
  });
  await expect(page.locator('#generation-switch')).toHaveText('Generation enabled');
  await expect(page.locator('#generation-paused-control')).toBeHidden();
  await expect(page.locator('#prompt')).toBeEnabled();
  await expect(page.locator('#send')).toBeEnabled();
});

async function mockExistingSession(page: Page, messages: Array<Record<string, unknown>> = []) {
  const session = {
    id: 'session-1', title: 'Interrupted scene', model: 'primary', messages,
    message_count: messages.length, revision: messages.length ? 1 : 0,
  };
  await page.route('**/sessions/**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    const body = path === '/sessions/'
      ? { sessions: [{ ...session, messages: undefined }] }
      : session;
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
  });
  return session;
}

test('reload reconciles a lost acknowledgement and separates configured from observed identity', async ({ page }) => {
  await mockWritingRoom(page, true, true);
  const messages = [
    { id: 'user-1', role: 'user', content: 'Continue once.', timestamp: '2026-09-07T00:00:00Z' },
    {
      id: 'assistant-1', role: 'assistant', content: 'Exactly one continuation.',
      timestamp: '2026-09-07T00:00:01Z', provider_id: 'openrouter', model_id: 'configured/route',
      accounting: {
        configured_provider_id: 'openrouter', configured_model_id: 'configured/route',
        observed_provider_id: 'openrouter', observed_model_id: 'actual/model',
        observed_identity_status: 'attested',
        reported_total_tokens: 321, cost_status: 'estimated', cost_usd: 0.0042,
        cost_note: 'Estimated from configured token rates.',
      },
    },
  ];
  await mockExistingSession(page, messages);
  await page.route('**/v1/generations**', async (route) => {
    await route.fulfill({
      status: 200, contentType: 'application/json',
      body: JSON.stringify({ generations: [{
        outcome: 'authored', request_id: 'generation-1', client_request_id: 'delivery-1',
        committed_messages: messages,
      }] }),
    });
  });
  await page.addInitScript(() => {
    localStorage.setItem('marginalia.project', 'default');
    localStorage.setItem(
      'marginalia.durable-generation.default.session-1',
      JSON.stringify({ id: 'delivery-1', content: 'Continue once.' }),
    );
    localStorage.setItem('marginalia:draft:default:session-1', 'Continue once.');
  });

  await page.goto('/');
  await page.locator('button.session', { hasText: 'Interrupted scene' }).click();
  await expect(page.getByText('Exactly one continuation.')).toBeVisible();
  await expect(page.getByText('Marginalia · configured openrouter / configured/route')).toBeVisible();
  await expect(page.locator('.message-accounting')).toHaveText(
    'Observed openrouter / actual/model · 321 tokens reported · Provider cost $0.0042 (estimated)',
  );
  await expect(page.locator('#prompt')).toHaveValue('');
  await expect.poll(() => page.evaluate(() => localStorage.getItem(
    'marginalia.durable-generation.default.session-1',
  ))).toBeNull();
});

test('command provenance does not promote a configured label into observed identity', async ({ page }) => {
  await mockWritingRoom(page, true, true);
  await mockExistingSession(page, [{
    id: 'assistant-command', role: 'assistant', content: 'Command-backed continuation.',
    timestamp: '2026-09-07T00:00:01Z', provider_id: 'kimi-code-local', model_id: 'kimi-code/k3-256k',
    accounting: {
      configured_provider_id: 'kimi-code-local', configured_model_id: 'kimi-code/k3-256k',
      observed_provider_id: null, observed_model_id: null,
      observed_identity_status: 'unavailable', reported_total_tokens: null,
      cost_status: 'unavailable', cost_usd: null,
    },
  }]);

  await page.goto('/');
  await page.locator('button.session', { hasText: 'Interrupted scene' }).click();
  await expect(page.getByText(
    'Marginalia · configured kimi-code-local / kimi-code/k3-256k',
  )).toBeVisible();
  await expect(page.locator('.message-accounting')).toHaveText(
    'Observed provider/model unavailable · Token usage unavailable · Provider cost unavailable',
  );
});

test('rapid double submit creates one browser delivery', async ({ page }) => {
  await mockWritingRoom(page, true, true);
  await mockExistingSession(page);
  const drafts = {record: null as PromptRecord | null, puts: 0, deletes: 0, deleteBodies: [] as any[]};
  await mockPromptDraftLifecycle(page, drafts);
  let posts = 0;
  await page.route('**/v1/chat/completions', async (route) => {
    posts += 1;
    await new Promise((resolve) => setTimeout(resolve, 100));
    await page.evaluate(() => {
      localStorage.setItem(
        'marginalia.durable-generation.default.session-1',
        JSON.stringify({ id: 'other-tab-delivery', content: 'Other tab prompt.' }),
      );
      localStorage.setItem('marginalia:draft:default:session-1', 'Other tab draft.');
    });
    await route.fulfill({
      status: 200, contentType: 'application/json',
      body: JSON.stringify({
        outcome: 'authored',
        committed_messages: [
          { id: 'u', role: 'user', content: 'One click too many.' },
          { id: 'a', role: 'assistant', content: 'One accepted result.' },
        ],
      }),
    });
  });

  await page.goto('/');
  await page.locator('button.session', { hasText: 'Interrupted scene' }).click();
  await page.locator('#prompt').fill('One click too many.');
  await page.evaluate(() => {
    const form = document.querySelector<HTMLFormElement>('#composer');
    form?.requestSubmit();
    form?.requestSubmit();
  });
  await expect(page.getByText('One accepted result.')).toBeVisible();
  expect(posts).toBe(1);
  await expect.poll(() => page.evaluate(() => JSON.parse(localStorage.getItem(
    'marginalia.durable-generation.default.session-1',
  ) || 'null')?.id)).toBe('other-tab-delivery');
  await expect.poll(() => page.evaluate(() => localStorage.getItem(
    'marginalia:draft:default:session-1',
  ))).toBe('Other tab draft.');
});

// --- 2026-09-17 qualification repairs -----------------------------------
// F1b: a definite server refusal must render as an actionable failure, never
// as the uncertain-custody notice reserved for work whose fate is unknown.

test('a received refusal is a failure card, not a lost acknowledgement', async ({ page }) => {
  await mockWritingRoom(page, true, true);
  await mockExistingSession(page);
  await page.route('**/v1/chat/completions', async (route) => {
    await route.fulfill({
      status: 409,
      contentType: 'application/json',
      body: JSON.stringify({
        outcome: 'failure',
        failure_type: 'project_paused',
        message: 'Generation is paused for this project. Enable generation to continue.',
        retryable: false,
        incident_id: 'gen-test-0001',
      }),
    });
  });

  await page.goto('/');
  await page.locator('button.session', { hasText: 'Interrupted scene' }).click();
  await page.locator('#prompt').fill('Write the next scene.');
  await page.locator('#composer').evaluate((form: HTMLFormElement) => form.requestSubmit());

  // Scope to the rendered message card; the hidden #generation-paused-control
  // button carries similar wording.
  await expect(
    page.locator('.message-body', { hasText: 'Generation is paused for this project.' }),
  ).toBeVisible();
  await expect(page.getByText('Incident: gen-test-0001')).toBeVisible();
  // The reserved uncertainty wording must not appear for an answered request.
  await expect(page.getByText('browser lost the acknowledgement')).toHaveCount(0);
  await expect(page.getByText('Delivery not yet confirmed')).toHaveCount(0);
});

test('an untyped server refusal still avoids the uncertain-custody notice', async ({ page }) => {
  // The exact pre-repair first-run shape: HTTP 409 with only `detail`.
  await mockWritingRoom(page, true, true);
  await mockExistingSession(page);
  await page.route('**/v1/chat/completions', async (route) => {
    await route.fulfill({
      status: 409,
      contentType: 'application/json',
      body: JSON.stringify({ detail: 'new dispatches are disabled for this project' }),
    });
  });

  await page.goto('/');
  await page.locator('button.session', { hasText: 'Interrupted scene' }).click();
  await page.locator('#prompt').fill('Write the next scene.');
  await page.locator('#composer').evaluate((form: HTMLFormElement) => form.requestSubmit());

  await expect(page.getByText('new dispatches are disabled for this project')).toBeVisible();
  await expect(page.getByText('browser lost the acknowledgement')).toHaveCount(0);
  await expect(page.getByText('Delivery not yet confirmed')).toHaveCount(0);
});

// F4: a stale-context block explains itself and does not imply that blindly
// resubmitting is safe.

test('a stale-context block explains itself without inviting a blind resubmit', async ({ page }) => {
  await mockWritingRoom(page, true, true);
  await mockExistingSession(page);
  await page.route('**/v1/chat/completions', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        outcome: 'blocked',
        request_id: 'gen-blocked-1',
        client_request_id: 'cr-1',
        message: 'session revision changed',
        failure_type: 'stale_context',
      }),
    });
  });

  await page.goto('/');
  await page.locator('button.session', { hasText: 'Interrupted scene' }).click();
  await page.locator('#prompt').fill('Write the next scene.');
  await page.locator('#composer').evaluate((form: HTMLFormElement) => form.requestSubmit());

  await expect(page.getByText('This conversation changed while Marginalia was writing')).toBeVisible();
  await expect(page.getByText('Nothing was saved from it')).toBeVisible();
  // The raw internal reason is not the writer-facing copy.
  await expect(page.getByText('session revision changed')).toHaveCount(0);
  // The prompt is preserved for a deliberate decision, not discarded.
  await expect(page.locator('#prompt')).toHaveValue('Write the next scene.');
});

test('failure report freezes the displayed occurrence and shows an honest saved handle', async ({ page }) => {
  await mockWritingRoom(page, true, true);
  await mockExistingSession(page);
  const submissions: any[] = [];
  let reportAttempts = 0;
  await page.route('**/v1/chat/completions', async (route) => route.fulfill({
    status: 503, contentType: 'application/json', body: JSON.stringify({
      outcome: 'failure', failure_type: 'provider_execution', retryable: true,
      message: 'The provider could not complete this turn.', request_id: 'generation-original',
      report_occurrence_id: 'generation-original',
    }),
  }));
  await page.route('**/v1/incidents', async (route) => {
    const posted = JSON.parse(route.request().postData() || '{}');
    submissions.push(posted);
    reportAttempts += 1;
    if (reportAttempts === 1) return route.fulfill({status: 503, contentType: 'application/json', body: JSON.stringify({detail: 'temporary report-store failure'})});
    return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({incident_id: 'incident-fixture-42', status: 'saved_for_diagnosis'})});
  });
  await page.goto('/');
  await page.locator('button.session', {hasText: 'Interrupted scene'}).click();
  await page.locator('#prompt').fill('Private writing prompt');
  await page.locator('#composer').evaluate((form: HTMLFormElement) => form.requestSubmit());
  await page.getByRole('button', {name: 'Report this failure', exact: true}).click();
  await page.locator('#incident-note').fill('It stopped after the second input.');
  await expect(page.locator('#incident-dialog')).toContainText('Story text is not attached');
  await page.getByRole('button', {name: 'Save report', exact: true}).click();
  await expect(page.locator('#incident-result')).toContainText('Report was not saved');
  await page.getByRole('button', {name: 'Save report', exact: true}).click();
  await expect(page.locator('#incident-result')).toContainText('Reported');
  await expect(page.locator('#incident-result')).toContainText('Your report has been saved.');
  await expect(page.locator('#incident-result details')).toContainText('incident-fixture-42');
  expect(submissions).toHaveLength(2);
  expect(submissions[0]).toEqual(submissions[1]);
  expect(submissions[0].project_id).toBe('default');
  expect(submissions[0].session_id).toBe('session-1');
  expect(submissions[0].occurrence_id).toBe('generation-original');
  expect(submissions[0].testimony).toBe('It stopped after the second input.');
  expect(JSON.stringify(submissions[0])).not.toContain('Private writing prompt');
  await expect(page.locator('#prompt')).toHaveValue('Private writing prompt');
});

test('context progress reads checkpoints and refreshes without submitting writing', async ({page}) => {
  await mockWritingRoom(page, true, true);
  let status = 'queued';
  let submissions = 0;
  let reads = 0;
  await page.route('**/sessions/**', async route => {
    const url = new URL(route.request().url());
    if (url.pathname === '/sessions/') return route.fulfill({json:{sessions:[{id:'story', title:'Story', messages:[], model:'primary'}]}});
    if (url.pathname.endsWith('/context-preparation')) {
      reads++;
      expect(route.request().method()).toBe('GET');
      return route.fulfill({json:{project_id:'default', session_id:'story', status, sections_completed:3}});
    }
    return route.fulfill({json:{id:'story', project_id:'default', title:'Story', messages:[], model:'primary'}});
  });
  page.on('request', req => { if (new URL(req.url()).pathname === '/v1/chat/completions') submissions++; });
  await page.goto('/');
  await page.getByRole('button', {name:'Story', exact:true}).click();
  await expect(page.locator('#context-preparation-status')).toContainText('3 sections saved');
  status = 'failed';
  await page.locator('#refresh-context-preparation').click();
  await expect(page.locator('#context-preparation-status')).toContainText('stopped');
  status = 'prepared';
  await page.locator('#refresh-context-preparation').click();
  await expect(page.locator('#context-preparation-status')).toContainText('next send will check');
  expect(reads).toBe(3);
  expect(submissions).toBe(0);
});

test('a late context status cannot appear in a newly selected conversation', async ({page}) => {
  await mockWritingRoom(page, true, true);
  let release: (()=>void) | undefined;
  await page.route('**/sessions/**', async route => {
    const url = new URL(route.request().url());
    if (url.pathname === '/sessions/') return route.fulfill({json:{sessions:['one','two'].map(id=>({id,title:id,messages:[],model:'primary'}))}});
    const id = url.pathname.split('/')[2];
    if (url.pathname.endsWith('/context-preparation')) {
      if (id === 'one') await new Promise<void>(resolve => { release = resolve; });
      return route.fulfill({json:{project_id:'default',session_id:id,status:id==='one'?'failed':'prepared'}});
    }
    return route.fulfill({json:{id,project_id:'default',title:id,messages:[],model:'primary'}});
  });
  await page.goto('/');
  await page.getByRole('button',{name:'one',exact:true}).click();
  await expect.poll(()=>Boolean(release)).toBe(true);
  await page.getByRole('button',{name:'two',exact:true}).click();
  await expect(page.locator('#context-preparation-status')).toContainText('Prepared context');
  release!();
  await expect(page.locator('#context-preparation-status')).toContainText('Prepared context');
  await expect(page.locator('#context-preparation-status')).not.toContainText('stopped');
});

test('edits made while direction saves remain open and unsaved', async ({page}) => {
  await mockWritingRoom(page, true, true);
  let release: (()=>void) | undefined;
  await page.route('**/v1/project', async route => {
    if (route.request().method() !== 'PUT') return route.fallback();
    const body = JSON.parse(route.request().postData() || '{}');
    await new Promise<void>(resolve => { release = resolve; });
    return route.fulfill({json: {...body, version:2}});
  });
  await page.goto('/');
  await page.locator('#edit-project').click();
  await page.locator('#project-brief').fill('Submitted first');
  await page.locator('#save-project').click();
  await expect.poll(()=>Boolean(release)).toBe(true);
  await page.locator('#project-brief').fill('Newer unsaved direction');
  release!();
  await expect(page.locator('.toast')).toContainText('newer changes still need saving');
  await expect(page.locator('#project-settings')).toBeVisible();
  await expect(page.locator('#project-brief')).toHaveValue('Newer unsaved direction');
});

test('edits during direction save readback remain open and unsaved', async ({page}) => {
  await mockWritingRoom(page, true, true);
  let saved = false;
  let release: (()=>void) | undefined;
  await page.route('**/v1/project*', async route => {
    if (route.request().method() === 'PUT') { saved = true; return route.fallback(); }
    if (!saved) return route.fallback();
    await new Promise<void>(resolve => { release = resolve; });
    return route.fulfill({json:{version:2,project_brief:'Submitted first',collaborator_stance:'',voice_style_guidance:''}});
  });
  await page.goto('/');
  await page.locator('#edit-project').click();
  await page.locator('#project-brief').fill('Submitted first');
  await page.locator('#save-project').click();
  await expect.poll(()=>Boolean(release)).toBe(true);
  await page.locator('#project-brief').fill('Typed during readback');
  release!();
  await expect(page.locator('.toast')).toContainText('newer changes still need saving');
  await expect(page.locator('#project-settings')).toBeVisible();
  await expect(page.locator('#project-brief')).toHaveValue('Typed during readback');
});

test('discard acknowledgement preserves and saves prompt edits made while deletion is pending', async ({page}) => {
  await mockWritingRoom(page, true, true);
  const shared = {record:null as PromptRecord|null, puts:0, deletes:0, deleteBodies:[] as any[]};
  await mockPromptDraftLifecycle(page, shared);
  let release: (()=>void) | undefined;
  await page.route('**/v1/prompt-drafts/**', async route => {
    if (route.request().method() !== 'DELETE') return route.fallback();
    shared.record = null;
    await new Promise<void>(resolve => { release = resolve; });
    return route.fulfill({json:{deleted:true}});
  });
  await page.goto('/');
  await page.locator('#prompt').fill('Original prompt to discard');
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  await page.locator('#discard-prompt-draft').click();
  await expect.poll(()=>Boolean(release)).toBe(true);
  await page.locator('#prompt').fill('Newer local text after discard began');
  release!();
  await expect(page.locator('#prompt')).toHaveValue('Newer local text after discard began');
  await expect.poll(()=>shared.record?.content).toBe('Newer local text after discard began');
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
});

for (const timing of ['before cleanup', 'during cleanup']) {
  test(`authored acknowledgement preserves the next prompt typed ${timing}`, async ({page}) => {
    await mockWritingRoom(page, true, true);
    const shared = {record:null as PromptRecord|null, puts:0, deletes:0, deleteBodies:[] as any[]};
    await mockPromptDraftLifecycle(page, shared);
    const counts = {sessions:0, chats:0};
    await mockPromptSessionAndChat(page, 'authored', counts);
    let releaseChat: (()=>void) | undefined, releaseDelete: (()=>void) | undefined;
    await page.route('**/v1/chat/completions', async route => {
      counts.chats++;
      await new Promise<void>(resolve => { releaseChat = resolve; });
      return route.fulfill({json:{outcome:'authored',committed_messages:[{id:'u',role:'user',content:'Lifecycle prompt'},{id:'a',role:'assistant',content:'Synthetic answer'}]}});
    });
    await page.route('**/v1/prompt-drafts/**', async route => {
      if (route.request().method() !== 'DELETE') return route.fallback();
      shared.record = null;
      await new Promise<void>(resolve => { releaseDelete = resolve; });
      return route.fulfill({json:{deleted:true}});
    });
    await page.goto('/');
    await page.locator('#prompt').fill('Lifecycle prompt');
    await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
    await page.locator('#send').click();
    await expect.poll(()=>Boolean(releaseChat)).toBe(true);
    if (timing === 'before cleanup') await page.locator('#prompt').fill('Next synthetic prompt');
    releaseChat!();
    await expect.poll(()=>Boolean(releaseDelete)).toBe(true);
    if (timing === 'during cleanup') await page.locator('#prompt').fill('Next synthetic prompt');
    releaseDelete!();
    await expect(page.locator('#prompt')).toHaveValue('Next synthetic prompt');
    await expect.poll(()=>shared.record?.content).toBe('Next synthetic prompt');
    await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
    expect(counts).toEqual({sessions:1, chats:1});
  });
}

test('recovered authored acknowledgement cannot clear a later local prompt', async ({page}) => {
  await mockWritingRoom(page, true, true);
  const shared = {record:null as PromptRecord|null, puts:0, deletes:0, deleteBodies:[] as any[]};
  await mockPromptDraftLifecycle(page, shared);
  const counts = {sessions:0, chats:0};
  await mockPromptSessionAndChat(page, 'authored', counts);
  let release: (()=>void) | undefined;
  await page.route('**/v1/prompt-drafts/**', async route => {
    if (route.request().method() !== 'DELETE') return route.fallback();
    shared.record = null;
    await new Promise<void>(resolve => { release = resolve; });
    return route.fulfill({json:{deleted:true}});
  });
  await page.goto('/');
  await page.locator('#prompt').fill('Lifecycle prompt');
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  const draft = shared.record!;
  draft.state = 'submitted'; draft.session_id = 'session-life'; draft.client_request_id = 'recovered-request';
  await page.evaluate(() => localStorage.setItem('marginalia.durable-generation.default.session-life', JSON.stringify({id:'recovered-request',content:'Lifecycle prompt'})));
  await page.route('**/v1/generations?*', route => route.fulfill({json:{generations:[{request_id:'retained-request',client_request_id:'recovered-request',outcome:'authored'}]}}));
  await page.reload();
  await page.locator('button.session').click();
  await expect.poll(()=>Boolean(release)).toBe(true);
  // A local input event during recovery must be retained even if another UI
  // operation populated the composer while continuation inspection disabled it.
  await page.locator('#prompt').evaluate((input:HTMLTextAreaElement) => {
    input.value = 'Later local recovery prompt'; input.dispatchEvent(new Event('input',{bubbles:true}));
  });
  release!();
  await expect(page.locator('#prompt')).toHaveValue('Later local recovery prompt');
  await expect.poll(()=>shared.record?.content).toBe('Later local recovery prompt');
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  expect(counts.chats).toBe(0);
});

test('settled authored recovery preserves an unrelated editing draft and enables the composer', async ({page}) => {
  await mockWritingRoom(page, true, true);
  const shared = {record:null as PromptRecord|null, puts:0, deletes:0, deleteBodies:[] as any[]};
  await mockPromptDraftLifecycle(page, shared);
  const counts = {sessions:0, chats:0};
  await mockPromptSessionAndChat(page, 'authored', counts);
  let deletes = 0;
  page.on('request', request => { if (request.method() === 'DELETE') deletes++; });
  await page.route('**/v1/generations?*', route => route.fulfill({json:{generations:[{request_id:'prior-result',client_request_id:'prior-request',outcome:'authored'}]}}));
  await page.goto('/');
  await page.locator('#prompt').fill('An editing prompt unrelated to the prior response');
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  const draftId = shared.record!.id;
  await page.evaluate(() => localStorage.setItem('marginalia.durable-generation.default.session-life', JSON.stringify({id:'prior-request',content:'Prior input'})));
  await page.locator('button.session').click();
  await expect(page.locator('#toast')).toHaveText('Recovered generation added to the conversation');
  await expect(page.locator('#prompt')).toHaveValue('An editing prompt unrelated to the prior response');
  await expect(page.locator('#prompt')).toBeEnabled();
  await expect(page.locator('#send')).toBeEnabled();
  expect(shared.record!.id).toBe(draftId);
  expect(deletes).toBe(0);
  expect(counts.chats).toBe(0);
});
