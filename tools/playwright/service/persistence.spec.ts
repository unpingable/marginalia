import { test, expect } from '@playwright/test';
import { spawn, ChildProcess } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';

let server: ChildProcess | undefined;
let data: string;
let logs = '';
async function start() {
  const command: string[] = process.env.MARGINALIA_TEST_SERVICE_COMMAND
    ? JSON.parse(process.env.MARGINALIA_TEST_SERVICE_COMMAND)
    : ['python3', 'tools/playwright/service_fixture.py'];
  server = spawn(command[0], command.slice(1), {
    cwd: path.resolve(__dirname, '../../..'),
    env: {...process.env, PYTHONPATH: 'src', MARGINALIA_BROWSER_DATA: data},
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  server.stdout?.on('data', chunk => { logs += chunk; });
  server.stderr?.on('data', chunk => { logs += chunk; });
  await expect.poll(async () => {
    if (server?.exitCode !== null) throw new Error(logs);
    try { return (await fetch('http://127.0.0.1:18767/')).status; } catch { return 0; }
  }, {timeout: 20_000}).toBe(200);
}
async function stop() {
  if (!server || server.exitCode !== null) return;
  const done = new Promise<void>(resolve => server!.once('exit', () => resolve()));
  server.kill('SIGTERM');
  await Promise.race([done, new Promise((_, reject) => setTimeout(() => reject(new Error('fixture failed to stop')), 10_000))]);
  server = undefined;
}
test.beforeAll(async () => { data = process.env.MARGINALIA_BROWSER_DATA || await mkdtemp(path.join(os.tmpdir(), 'marginalia-browser-')); await start(); });
test.afterAll(async () => { await stop(); if (!process.env.MARGINALIA_BROWSER_DATA) await rm(data, {recursive:true}); });

test('real service retains prompts and direction through offline saves, lost acknowledgement and restart', async ({page}) => {
  let generations = 0;
  page.on('request', req => { if (new URL(req.url()).pathname === '/v1/chat/completions') generations++; });
  // Provider availability is outside this storage journey. Every persistence
  // endpoint, revision conflict and context-status response uses the real server.
  await page.route('**/v1/models', route => route.fulfill({json: {default_model:'fixture', data:[{id:'fixture',label:'Fixture',available:true}]}}));
  await page.route('**/v1/backends', route => route.fulfill({json: {connected:true}}));
  await page.goto('/');
  await expect(page.locator('#prompt')).toBeEnabled();
  await page.locator('#prompt').fill('A synthetic scene before the storm.');
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  const fragment = new URL(page.url()).hash;
  expect(fragment).toContain('draft=');
  await page.locator('#edit-project').click();
  await page.locator('#project-brief').fill('Synthetic direction survives restart.');
  await page.locator('#save-project').click();
  await expect(page.locator('#project-settings')).not.toBeVisible();
  await page.context().setOffline(true);
  await page.locator('#prompt').fill('Synthetic unsaved text while offline.');
  await expect(page.locator('#prompt-save-status')).toContainText('Not saved');
  await page.context().setOffline(false);
  await page.locator('#retry-prompt-save').click();
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  const projectId = await page.locator('#project-select').inputValue();
  for (const title of ['Synthetic first conversation', 'Synthetic second conversation']) {
    const created = await page.request.post('/sessions/', {data:{project_id:projectId, model:'fixture', title}});
    expect(created.status()).toBe(200);
  }
  await page.reload();
  for (const title of ['Synthetic first conversation', 'Synthetic second conversation']) {
    await page.getByRole('button', {name:title, exact:true}).click();
    await expect(page.locator('#conversation-title')).toHaveText(title);
    await expect(page.locator('#prompt')).toHaveValue('Synthetic unsaved text while offline.');
    await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
    await expect(page.locator('#context-preparation')).toBeHidden();
  }
  let lost = false;
  await page.route('**/v1/prompt-drafts/*?*', async route => {
    if (!lost && route.request().method() === 'PUT') {
      lost = true;
      const saved = await route.fetch();
      expect(saved.status()).toBe(200);
      return route.abort('connectionreset');
    }
    return route.continue();
  });
  await page.locator('#prompt').fill('The server saved this exact synthetic text before disconnect.');
  await expect(page.locator('#prompt-save-status')).toContainText('Not saved');
  await page.locator('#retry-prompt-save').click();
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  await stop();
  await start();
  await page.reload();
  await expect(page.locator('#prompt')).toHaveValue('The server saved this exact synthetic text before disconnect.');
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  expect(new URL(page.url()).hash).toBe(fragment);
  await page.locator('#edit-project').click();
  await expect(page.locator('#project-brief')).toHaveValue('Synthetic direction survives restart.');
  await page.locator('#close-project').click();
  await page.locator('#prompt').fill('');
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  await page.reload();
  await expect(page.locator('#prompt')).toHaveValue('');
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  expect(generations).toBe(0);
});

async function stubProvider(pageOrContext:any) {
  await pageOrContext.route('**/v1/models',(route:any)=>route.fulfill({json:{default_model:'fixture',data:[{id:'fixture',label:'Fixture',available:true}]}}));
  await pageOrContext.route('**/v1/backends',(route:any)=>route.fulfill({json:{connected:true}}));
}

async function createArtifact(page:any,title:string,content:string) {
  const projects=await page.request.get('/v1/projects');
  expect(projects.ok()).toBe(true);
  const projectId=(await projects.json()).default_project_id;
  const created=await page.request.post('/v1/artifacts',{data:{
    title,content,kind:'markdown',artifact_type:'draft',project_id:projectId,
    source:'manual',status:'idea',tags:[],
  }});
  expect(created.ok()).toBe(true);
  return {projectId,artifact:(await created.json()).artifact};
}

async function openArtifact(page:any,id:string) {
  await expect(page.locator('#project-select')).toHaveValue(/.+/);
  await page.evaluate((artifactId:string)=>window.eval(`openArtifact(${JSON.stringify(artifactId)})`),id);
  await expect(page.locator('#artifact-editor')).toBeVisible();
}

async function observeRevisionChannels(context:any) {
  await context.addInitScript(()=>{
    const global=window as any;
    global.receivedMessages=[];global.postedMessages=[];
    const prototype=global.BroadcastChannel.prototype;
    const post=prototype.postMessage;
    prototype.postMessage=function(message:any){
      global.postedMessages.push(JSON.parse(JSON.stringify(message)));
      return post.call(this,message);
    };
    const add=prototype.addEventListener;
    prototype.addEventListener=function(type:string,listener:any,options:any){
      if(type!=='message')return add.call(this,type,listener,options);
      return add.call(this,type,function(event:any){
        global.receivedMessages.push(JSON.parse(JSON.stringify(event.data)));
        return listener.call(this,event);
      },options);
    };
  });
}

test('two pages use revision-only invalidation and retain exact dirty artifact text',async({context,page})=>{
  let generations=0;
  const countGeneration=(request:any)=>{if(new URL(request.url()).pathname==='/v1/chat/completions')generations++;};
  page.on('request',countGeneration);
  await stubProvider(context);await observeRevisionChannels(context);
  const {artifact}=await createArtifact(page,'Two-page synthetic draft','Initial committed text');
  const dirtyPage=await context.newPage();dirtyPage.on('request',countGeneration);
  await Promise.all([page.goto('/'),dirtyPage.goto('/')]);
  await Promise.all([openArtifact(page,artifact.id),openArtifact(dirtyPage,artifact.id)]);
  await expect(page.locator('#artifact-content')).toHaveValue('Initial committed text');
  await expect(dirtyPage.locator('#artifact-content')).toHaveValue('Initial committed text');
  const originalUnsavedText='Exact unsaved text: keep *this* draft\nwith its second line.';
  await dirtyPage.locator('#artifact-content').fill(originalUnsavedText);
  await dirtyPage.evaluate(()=>window.eval('clearTimeout(state.activeArtifact.autosaveTimer)'));
  await page.locator('#artifact-content').fill('First remote committed text');
  await page.locator('#save-artifact').click();
  await expect(dirtyPage.locator('#working-copy-conflict')).toBeVisible();
  await expect(dirtyPage.locator('#artifact-content')).toHaveValue(originalUnsavedText);
  await expect(dirtyPage.locator('#working-copy-conflict-current')).toHaveText('First remote committed text');
  const receivedMessages=await dirtyPage.evaluate(()=>(window as any).receivedMessages);
  expect(receivedMessages.length).toBeGreaterThan(0);
  expect(receivedMessages.every((message:any)=>
    Object.keys(message).sort().join(',')==='projectId,resource,resourceId,revision'
  )).toBe(true);
  await expect(page.locator('#artifact-content')).toHaveValue('First remote committed text');
  await dirtyPage.getByRole('button',{name:'Use current saved text'}).click();
  await dirtyPage.locator('#artifact-content').fill('Second remote committed text');
  await dirtyPage.locator('#save-artifact').click();
  await expect(page.locator('#artifact-content')).toHaveValue('Second remote committed text');
  const postedMessages=(await page.evaluate(()=>(window as any).postedMessages))
    .concat(await dirtyPage.evaluate(()=>(window as any).postedMessages));
  expect(postedMessages.length).toBeGreaterThan(0);
  expect(postedMessages.every((message:any)=>
    Object.keys(message).sort().join(',')==='projectId,resource,resourceId,revision'
  )).toBe(true);
  expect(generations).toBe(0);
  await dirtyPage.close();
});

test('two pages preserve a title-only unsaved edit during remote invalidation',async({context,page})=>{
  await stubProvider(context);await observeRevisionChannels(context);
  const {artifact}=await createArtifact(page,'Original saved title','Committed scene text');
  const dirtyPage=await context.newPage();
  await Promise.all([page.goto('/'),dirtyPage.goto('/')]);
  await Promise.all([openArtifact(page,artifact.id),openArtifact(dirtyPage,artifact.id)]);
  await dirtyPage.locator('#artifact-title').fill('Unsaved local title');
  await page.locator('#artifact-content').fill('Remote committed scene text');
  await page.locator('#save-artifact').click();

  await expect(dirtyPage.locator('#working-copy-conflict')).toBeVisible();
  await expect(dirtyPage.locator('#artifact-title')).toHaveValue('Unsaved local title');
  await expect(dirtyPage.locator('#artifact-content')).toHaveValue('Committed scene text');
  await expect(dirtyPage.locator('#working-copy-conflict-current')).toHaveText('Remote committed scene text');
  await dirtyPage.close();
});

test('BroadcastChannel-disabled page retains normal save reload and CAS behavior',async({page})=>{
  let generations=0;
  page.on('request',request=>{if(new URL(request.url()).pathname==='/v1/chat/completions')generations++;});
  await page.addInitScript(()=>Object.defineProperty(window,'BroadcastChannel',{value:undefined,configurable:true}));
  await stubProvider(page);
  const {projectId,artifact}=await createArtifact(page,'No-channel synthetic draft','Initial no-channel text');
  await page.goto('/');await openArtifact(page,artifact.id);
  await page.locator('#artifact-content').fill('Saved normally without a channel');
  await page.locator('#save-artifact').click();
  await expect(page.locator('#toast')).toContainText('New revision saved');
  await page.reload();await openArtifact(page,artifact.id);
  await expect(page.locator('#artifact-content')).toHaveValue('Saved normally without a channel');
  const current=await page.evaluate(()=>window.eval('({version:state.activeArtifact.artifact.current_version,revision:state.activeArtifact.artifact.working_copy_revision})'));
  const other=await page.request.put(`/v1/artifacts/${artifact.id}/working-copy?project_id=${projectId}`,{data:{
    content:'Other editor saved this working copy',base_version:current.version,expected_working_copy_revision:current.revision,
  }});
  expect(other.status()).toBe(200);
  await page.locator('#artifact-content').fill('My no-channel text must survive CAS');
  await expect(page.locator('#working-copy-conflict')).toBeVisible();
  await expect(page.locator('#artifact-content')).toHaveValue('My no-channel text must survive CAS');
  await expect(page.locator('#working-copy-conflict-current')).toHaveText('Other editor saved this working copy');
  await page.getByRole('button',{name:'Retry saving my text'}).click();
  await expect(page.locator('#working-copy-conflict')).toBeHidden();
  await page.reload();await openArtifact(page,artifact.id);
  await expect(page.locator('#artifact-content')).toHaveValue('My no-channel text must survive CAS');
  expect(generations).toBe(0);
});

async function createSession(page:any,title:string) {
  const projects=await page.request.get('/v1/projects');
  const projectId=(await projects.json()).default_project_id;
  const created=await page.request.post('/sessions/',{data:{project_id:projectId,model:'fixture',title}});
  expect(created.ok()).toBe(true);
  return {projectId,session:await created.json()};
}

async function openSession(page:any,id:string) {
  await expect(page.locator('#project-select')).toHaveValue(/.+/);
  await page.evaluate((sessionId:string)=>window.eval(`openSession(${JSON.stringify(sessionId)})`),id);
  await expect.poll(()=>page.evaluate(()=>window.eval('state.sessionLoadsPending'))).toBe(0);
  await expect.poll(()=>page.evaluate(()=>window.eval('state.resumingGeneration===null'))).toBe(true);
}

function routeGate() {
  let enteredResolve!:()=>void;let release!:()=>void;
  const entered=new Promise<void>(resolve=>enteredResolve=resolve);
  const hold=new Promise<void>(resolve=>release=resolve);
  return {entered,get hold(){enteredResolve();return hold;},release};
}

async function commitControlledTurn(page:any,sessionId:string,userText:string,assistantText:string) {
  const user=await page.request.post(`/sessions/${sessionId}/messages`,{data:{role:'user',content:userText,model:'fixture'}});
  expect(user.ok()).toBe(true);
  const assistant=await page.request.post(`/sessions/${sessionId}/messages`,{data:{role:'assistant',content:assistantText,outcome:'authored',model:'fixture'}});
  expect(assistant.ok()).toBe(true);
  const current=await page.request.get(`/sessions/${sessionId}`);
  expect(current.ok()).toBe(true);
  const session=await current.json();
  return {messages:[await user.json(),await assistant.json()],revision:session.revision};
}

function trackResourceReads(page:any) {
  const reads:string[]=[];
  page.on('request',(request:any)=>{
    if(request.method()!=='GET')return;
    const path=new URL(request.url()).pathname;
    const resource=path.startsWith('/sessions')?'session'
      :path.startsWith('/v1/artifacts')?'artifact'
      :path.startsWith('/v1/manuscript')?'manuscript'
      :path.startsWith('/v1/story')||path.startsWith('/v1/entities')?'canon':null;
    if(resource)reads.push(resource);
  });
  return reads;
}

function expectMetadata(messages:any[],expected:{projectId:string,resource:string,resourceId:string,revision:any}) {
  expect(messages.length).toBeGreaterThan(0);
  for(const message of messages){
    expect(Object.keys(message).sort().join(',')).toBe('projectId,resource,resourceId,revision');
    expect(message.projectId).toBe(expected.projectId);
  }
  expect(messages).toContainEqual(expected);
}

test('two pages refresh a pending-to-authored durable session completion',async({context,page})=>{
  await stubProvider(context);await observeRevisionChannels(context);
  const {projectId,session}=await createSession(page,'Durable pending peer session');
  const peer=await context.newPage();const peerReads=trackResourceReads(peer);
  await Promise.all([page.goto('/'),peer.goto('/')]);
  await Promise.all([openSession(page,session.id),openSession(peer,session.id)]);
  const gate=routeGate();let controlledChats=0,clientRequestId='';let committed:any=null;
  const userText='Controlled pending prompt',assistantText='Controlled pending answer visible in the clean peer';
  await page.route('**/v1/chat/completions',async route=>{
    controlledChats+=1;const posted=route.request().postDataJSON();clientRequestId=posted.client_request_id;
    await route.fulfill({json:{outcome:'pending',request_id:'controlled-pending',client_request_id:clientRequestId}});
  });
  await page.route('**/v1/generations/controlled-pending?**',async route=>{
    await gate.hold;if(route.request().failure())return;
    committed=await commitControlledTurn(page,session.id,userText,assistantText);
    await route.fulfill({json:{outcome:'authored',request_id:'controlled-pending',client_request_id:clientRequestId,committed_messages:committed.messages}});
  });
  await page.locator('#prompt').fill(userText);
  await expect(page.locator('#prompt-save-status')).toHaveText('Saved');
  peerReads.length=0;
  await page.locator('#send').click();await gate.entered;
  expect(await peer.evaluate(()=>(window as any).receivedMessages.filter((message:any)=>message.resource==='session'))).toEqual([]);
  gate.release();
  await expect(peer.getByText(assistantText,{exact:true})).toBeVisible();
  expect(committed.revision).toBe(2);
  const messages=await peer.evaluate(()=>(window as any).receivedMessages);
  expectMetadata(messages,{projectId,resource:'session',resourceId:session.id,revision:2});
  const completion=messages.find((message:any)=>message.resource==='session');
  expect(typeof completion.revision).toBe('number');
  expect([...new Set(peerReads)]).toEqual(['session']);
  expect(controlledChats).toBe(1);
  await peer.close();
});

test('two pages refresh a resumed durable authored session',async({context,page})=>{
  await stubProvider(context);await observeRevisionChannels(context);
  const {projectId,session}=await createSession(page,'Durable resumed peer session');
  const peer=await context.newPage();const peerReads=trackResourceReads(peer);
  await Promise.all([page.goto('/'),peer.goto('/')]);await openSession(peer,session.id);
  const gate=routeGate();let committed:any=null;
  const userText='Controlled resumed prompt',assistantText='Controlled resumed answer visible after reopen';
  await page.route(/\/v1\/generations\?.*session_id=/,async route=>{
    await route.fulfill({json:{generations:[{outcome:'pending',request_id:'controlled-resume',client_request_id:'controlled-resume-client'}]}});
  });
  await page.route('**/v1/generations/controlled-resume?**',async route=>{
    await gate.hold;if(route.request().failure())return;
    committed=await commitControlledTurn(page,session.id,userText,assistantText);
    await route.fulfill({json:{outcome:'authored',request_id:'controlled-resume',client_request_id:'controlled-resume-client',committed_messages:committed.messages}});
  });
  await page.evaluate((sessionId:string)=>window.eval(`openSession(${JSON.stringify(sessionId)})`),session.id);
  await gate.entered;peerReads.length=0;gate.release();
  await expect(peer.getByText(assistantText,{exact:true})).toBeVisible();
  expect(committed.revision).toBe(2);
  const messages=await peer.evaluate(()=>(window as any).receivedMessages);
  expectMetadata(messages,{projectId,resource:'session',resourceId:session.id,revision:2});
  expect([...new Set(peerReads)]).toEqual(['session']);
  await peer.close();
});

test('two pages refresh canon for a proposal without invalidating the source artifact',async({context,page})=>{
  await stubProvider(context);await observeRevisionChannels(context);
  const {projectId,artifact}=await createArtifact(page,'Canon proposal source artifact','Source artifact text');
  const peer=await context.newPage();const peerReads=trackResourceReads(peer);
  await Promise.all([page.goto('/'),peer.goto('/')]);
  await Promise.all([openArtifact(page,artifact.id),openArtifact(peer,artifact.id)]);
  const originalUnsavedText='Dirty source text must not conflict with a canon proposal';
  await peer.locator('#artifact-content').fill(originalUnsavedText);
  await peer.evaluate(()=>window.eval('clearTimeout(state.activeArtifact.autosaveTimer);setWorkspaceTab("bible")'));
  const response=page.waitForResponse(response=>new URL(response.url()).pathname===`/v1/artifacts/${artifact.id}/canon-proposal`&&response.request().method()==='POST');
  peerReads.length=0;
  await page.locator('#propose-canon').click();
  await page.locator('#canon-proposal-subject').fill('Proposal subject');
  await page.locator('#canon-proposal-statement').fill('Proposal enters only the canon review queue');
  await page.locator('#canon-proposal-form').evaluate((form:HTMLFormElement)=>form.requestSubmit());
  const candidate=(await (await response).json()).candidate;
  await expect(peer.locator('#suggestions')).toContainText('Proposal enters only the canon review queue');
  await expect(peer.locator('#working-copy-conflict')).toBeHidden();
  await expect(peer.locator('#artifact-content')).toHaveValue(originalUnsavedText);
  expect(candidate.id).toMatch(/^cap-/);
  expect(typeof candidate.updated_at).toBe('string');
  const messages=await peer.evaluate(()=>(window as any).receivedMessages);
  expectMetadata(messages,{projectId,resource:'canon',resourceId:candidate.id,revision:candidate.updated_at});
  expect(messages.every((message:any)=>message.resource!=='artifact')).toBe(true);
  expect([...new Set(peerReads)]).toEqual(['canon']);
  await peer.close();
});

test('two pages publish nothing for an empty canon scan',async({context,page})=>{
  await stubProvider(context);await observeRevisionChannels(context);
  const peer=await context.newPage();
  await Promise.all([page.goto('/'),peer.goto('/')]);
  await page.route('**/v1/story/capture/scan',async route=>{
    await route.fulfill({json:{captures:[],already_resolved:0}});
  });
  await page.evaluate(()=>window.eval('scanForCanon("No candidate is produced by this controlled scan.","message-empty")'));
  await page.waitForTimeout(100);
  const posted=(await page.evaluate(()=>(window as any).postedMessages))
    .concat(await peer.evaluate(()=>(window as any).postedMessages));
  expect(posted.filter((message:any)=>message.resource==='canon')).toEqual([]);
  const received=await peer.evaluate(()=>(window as any).receivedMessages);
  expect(received.filter((message:any)=>message.resource==='canon')).toEqual([]);
  for(const message of [...posted,...received])expect(Object.keys(message).sort().join(',')).toBe('projectId,resource,resourceId,revision');
  await peer.close();
});

test('two pages refresh manuscript with the committed node identity and revision',async({context,page})=>{
  await stubProvider(context);await observeRevisionChannels(context);
  const peer=await context.newPage();const peerReads=trackResourceReads(peer);
  await Promise.all([page.goto('/'),peer.goto('/')]);
  await Promise.all([
    page.evaluate(()=>window.eval('setWorkspaceTab("manuscript")')),
    peer.evaluate(()=>window.eval('setWorkspaceTab("manuscript")')),
  ]);
  await expect(page.locator('#manuscript-stats')).toHaveText('No manuscript structure yet.');
  await expect(peer.locator('#manuscript-stats')).toHaveText('No manuscript structure yet.');
  peerReads.length=0;
  await page.evaluate(()=>{window.prompt=()=> 'Shared manuscript scene';return window.eval('createManuscriptNode("scene")');});
  await expect(peer.getByText('Shared manuscript scene',{exact:true})).toBeVisible();
  const node=await page.evaluate(()=>window.eval('state.manuscript.nodes.find(node=>node.title==="Shared manuscript scene")'));
  const projects=await page.request.get('/v1/projects');const projectId=(await projects.json()).default_project_id;
  expect(node.id).toBeTruthy();expect(typeof node.updated_at).toBe('string');
  const messages=await peer.evaluate(()=>(window as any).receivedMessages);
  expectMetadata(messages,{projectId,resource:'manuscript',resourceId:node.id,revision:node.updated_at});
  expect([...new Set(peerReads)]).toEqual(['manuscript']);
  await peer.close();
});
