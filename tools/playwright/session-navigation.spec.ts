import {expect, Page, test} from '@playwright/test';

async function navigationFixture(page:Page, options:{workerReady?:boolean}={}) {
  let workerReady=options.workerReady??true;
  const gates=new Map<string,{entered:boolean,status:number,release:()=>void,promise:Promise<void>}>();let chats=0;
  const sessions:any={a:{id:'a',title:'Earlier scene',model:'fixture',revision:0,messages:[{id:'au',role:'user',content:'Earlier prompt'},{id:'aa',role:'assistant',content:'Earlier passage'}]},b:{id:'b',title:'Later scene',model:'fixture',revision:0,messages:[{id:'bu',role:'user',content:'Later prompt'},{id:'ba',role:'assistant',content:'Later passage'}]}};
  const captureQueues:any={default:[],a:[],b:[]};
  const captureRequests:Array<{method:string,body:any}>=[];
  const scanGates=new Map<string,{entered:()=>void,promise:Promise<any>}>();
  function gate(id:string,status=200) {let release!:()=>void;const promise=new Promise<void>(resolve=>release=resolve);const g={entered:false,status,release,promise};gates.set(id,g);return g;}
  function deferredScan(projectId:string,capture:any) {
    let enteredResolve!:()=>void;let releaseResponse!:(body:any)=>void;
    const entered=new Promise<void>(resolve=>enteredResolve=resolve);
    const promise=new Promise<any>(resolve=>releaseResponse=(body:any)=>{
      if(!captureQueues[projectId].some((item:any)=>item.id===capture.id))captureQueues[projectId].push(capture);
      resolve(body);
    });
    scanGates.set(projectId,{entered:enteredResolve,promise});
    return {entered,release(body:any){scanGates.delete(projectId);releaseResponse(body);}};
  }
  await page.route('**/*',async route=>{
    const request=route.request();if(request.resourceType()==='document')return route.continue();
    const url=new URL(request.url());const path=url.pathname;const posted=JSON.parse(request.postData()||'{}');let body:any={};
    if(path.startsWith('/v1/story/capture'))captureRequests.push({method:request.method(),body:posted});
    if(path==='/v1/workspaces')body={default_workspace_id:'fixture',workspaces:[{id:'fixture',name:'Fixture',default_project_id:'default'}]};
    else if(path==='/v1/projects')body={default_project_id:'default',projects:[{id:'default',name:'Synthetic book',context_id:'fixture',workspace_id:'fixture'}]};
    else if(path==='/v1/models')body={default_model:'fixture',data:[{id:'fixture',label:'Fixture',available:true}]};
    else if(path==='/v1/generation/settings')body={available:workerReady,enabled:true,version:0};
    else if(path==='/health/ready')body={status:workerReady?'ready':'not_ready',generation_worker:{ready:workerReady}};
    else if(path==='/v1/backends')body={connected:true};
    else if(path==='/v1/system')body={maintenance:{active:false},deployment:{version:'fixture',build_sha:'fixture'}};
    else if(path==='/sessions/')body={sessions:Object.values(sessions).map((s:any)=>({...s,messages:undefined}))};
    else if(path.startsWith('/sessions/')) {
      const id=path.split('/').at(-1)!;const g=gates.get(id);
      if(g){g.entered=true;await g.promise;gates.delete(id);if(request.failure())return;if(g.status!==200)return route.fulfill({status:g.status,contentType:'application/json',body:JSON.stringify({detail:'Synthetic session load failure'})});}
      body=sessions[id];
    }
    else if(path==='/v1/chat/completions') {
      chats++;const s=sessions[posted.session_id];const pair=[{id:'continued-u',role:'user',content:posted.messages.at(-1).content},{id:'continued-a',role:'assistant',content:'The selected scene continues.'}];s.messages.push(...pair);s.revision++;body={outcome:'authored',request_id:'fixture-generation',committed_messages:pair};
    }
    else if(path==='/v1/markdown')body={html:posted.content};
    else if(path==='/v1/governed-chat/pending')body={pending:null};
    else if(path==='/v1/artifacts')body={artifacts:[]};
    else if(path==='/v1/project')body={project_brief:'',collaborator_stance:'',voice_style_guidance:'',version:1};
    else if(path==='/v1/prompt-drafts')return route.fulfill({status:503,contentType:'application/json',body:JSON.stringify({detail:'Fixture uses local draft recovery'})});
    else if(path==='/v1/story/capture/scan') {
      const scan=scanGates.get(posted.project_id);
      if(scan){scan.entered();body=await scan.promise;if(request.failure())return;}else body={captures:[]};
    }
    else if(path==='/v1/story/captures') {
      const projectId=url.searchParams.get('project_id')||'default';const captures=captureQueues[projectId]||[];
      body={captures,count:captures.length};
    }
    else if(path.startsWith('/v1/story/capture/')) {
      const captureId=decodeURIComponent(path.split('/')[4]);const projectId=posted.project_id||url.searchParams.get('project_id')||'default';
      const capture=captureQueues[projectId]?.find((item:any)=>item.id===captureId);
      if(!capture)return route.fulfill({status:404,contentType:'application/json',body:JSON.stringify({detail:'Capture not found.'})});
      if(path.endsWith('/accept')) {
        captureQueues[projectId]=captureQueues[projectId].filter((item:any)=>item.id!==captureId);
        body={success:true,message:`Canon: ${capture.subject}`,id:`char-${capture.subject}`};
      } else if(path.endsWith('/reject')) {
        captureQueues[projectId]=captureQueues[projectId].filter((item:any)=>item.id!==captureId);
        body={success:true,message:'Capture dismissed.'};
      } else if(request.method()==='PATCH') {
        Object.assign(capture,{subject:posted.subject,statement:posted.statement});body=capture;
      }
    }
    else if(path==='/v1/manuscript')body={nodes:[]};
    else if(path.includes('characters'))body={characters:[]};
    else if(path.includes('world-rules'))body={rules:[]};
    else if(path.includes('forbidden'))body={forbidden:[]};
    else if(path.includes('captures'))body={captures:[]};
    else if(path.includes('snapshots'))body={snapshots:[]};
    else if(path==='/v1/entities')body={entities:[]};
    await route.fulfill({status:200,contentType:'application/json',body:JSON.stringify(body)});
  });
  await page.goto('/');await expect(page.getByRole('button',{name:'Earlier scene',exact:true})).toBeVisible();
  return {gate,chats:()=>chats,sessions,captureQueues,deferredScan,captureRequests:()=>captureRequests,setWorkerReady(value:boolean){workerReady=value;}};
}

for (const width of [390,720,900,1120,1600,1920]) {
  test(`first input remains usable at ${width}px`,async({page})=>{
    await navigationFixture(page);
    await page.setViewportSize({width,height:900});
    expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
    const prompt=page.locator('#prompt'),send=page.locator('#send');
    await expect(prompt).toBeVisible();await expect(send).toBeVisible();
    await expect(prompt).toBeInViewport();await expect(send).toBeInViewport();
    expect(await send.evaluate((element:HTMLElement)=>{
      const box=element.getBoundingClientRect();
      const hit=document.elementFromPoint(box.x+box.width/2,box.y+box.height/2);
      return hit===element||element.contains(hit);
    })).toBe(true);
    await prompt.click();await prompt.fill('Synthetic first input');
    await expect(prompt).toHaveValue('Synthetic first input');
  });
}

test('worker progress disables and restores the composer without a reload',async({page})=>{
  const f=await navigationFixture(page,{workerReady:false});
  await expect(page.locator('#prompt')).toBeDisabled();
  await expect(page.locator('#send')).toBeDisabled();
  f.setWorkerReady(true);
  await expect(page.locator('#prompt')).toBeEnabled();
  await expect(page.locator('#send')).toBeEnabled();
});

test('worker settings polling preserves unsaved generation direction edits',async({page})=>{
  const f=await navigationFixture(page);let reads=0;
  await page.route('**/v1/generation/settings?**',route=>{reads++;return route.fallback();});
  await page.locator('#edit-project').click();
  await page.locator('#generation-enabled').uncheck();
  await expect.poll(()=>reads).toBeGreaterThan(1);
  await expect(page.locator('#generation-enabled')).not.toBeChecked();
  f.setWorkerReady(false);
  await expect.poll(()=>reads).toBeGreaterThan(2);
  await expect(page.locator('#generation-enabled')).not.toBeChecked();
});

test('pending conversation selection disables typing and delivery until the selected session is bound',async({page})=>{
  const f=await navigationFixture(page);const g=f.gate('a');
  await page.getByRole('button',{name:'Earlier scene',exact:true}).click();await expect.poll(()=>g.entered).toBe(true);
  await expect(page.locator('#prompt')).toBeDisabled();await expect(page.locator('#send')).toBeDisabled();
  // Programmatic form submission must enforce the same boundary as disabled controls.
  await page.locator('#prompt').evaluate((input:HTMLTextAreaElement)=>input.value='Programmatic premature draft');
  await page.locator('#composer').evaluate((form:HTMLFormElement)=>form.requestSubmit());expect(f.chats()).toBe(0);
  g.release();await expect(page.locator('#conversation-title')).toHaveText('Earlier scene');await expect(page.locator('#prompt')).toBeEnabled();
  await page.locator('#prompt').fill('Continue the selected earlier scene.');await page.locator('#send').click();
  await expect(page.getByText('The selected scene continues.',{exact:true})).toBeVisible();expect(f.chats()).toBe(1);expect(f.sessions.a.messages.at(-2).content).toBe('Continue the selected earlier scene.');
});

test('failed conversation load reports the error and releases the composer without clearing its existing draft',async({page})=>{
  const f=await navigationFixture(page);await page.locator('#prompt').fill('Keep my existing draft while selection fails.');const g=f.gate('a',503);
  await page.getByRole('button',{name:'Earlier scene',exact:true}).click();await expect.poll(()=>g.entered).toBe(true);await expect(page.locator('#prompt')).toBeDisabled();g.release();
  await expect(page.locator('#prompt')).toBeEnabled();await expect(page.locator('#send')).toBeEnabled();await expect(page.locator('#prompt')).toHaveValue('Keep my existing draft while selection fails.');
  await expect(page.locator('#toast')).toContainText('The conversation could not be opened');expect(f.chats()).toBe(0);
});

test('one completed selection does not enable delivery while another selection remains pending',async({page})=>{
  const f=await navigationFixture(page);const first=f.gate('a',503);const second=f.gate('b');
  await page.getByRole('button',{name:'Earlier scene',exact:true}).click();await expect.poll(()=>first.entered).toBe(true);
  await page.getByRole('button',{name:'Later scene',exact:true}).click();await expect.poll(()=>second.entered).toBe(true);
  first.release();await expect(page.locator('#toast')).toBeEmpty();await expect(page.locator('#prompt')).toBeDisabled();await expect(page.locator('#send')).toBeDisabled();
  second.release();await expect(page.locator('#conversation-title')).toHaveText('Later scene');await expect(page.locator('#prompt')).toBeEnabled();expect(f.chats()).toBe(0);
});

test('session-open deadline aborts a stalled read and preserves the existing draft without delivery',async({page})=>{
  const f=await navigationFixture(page);await page.clock.install();
  await page.locator('#prompt').fill('Retain this draft when session loading times out.');const g=f.gate('a');
  await page.getByRole('button',{name:'Earlier scene',exact:true}).click();await expect.poll(()=>g.entered).toBe(true);
  await expect(page.locator('#prompt')).toBeDisabled();await page.clock.fastForward(30_001);
  await expect(page.locator('#prompt')).toBeEnabled();await expect(page.locator('#send')).toBeEnabled();
  await expect(page.locator('#prompt')).toHaveValue('Retain this draft when session loading times out.');
  await expect(page.locator('#toast')).toContainText('The request took too long');expect(f.chats()).toBe(0);g.release();
});

test('the same session-open deadline bounds its following session-list refresh',async({page})=>{
  const f=await navigationFixture(page);await page.clock.install();let entered=false;let release!:()=>void;
  const hold=new Promise<void>(resolve=>release=resolve);
  await page.route('**/sessions/?**',async route=>{entered=true;await hold;if(!route.request().failure())await route.fulfill({status:200,contentType:'application/json',body:JSON.stringify({sessions:Object.values(f.sessions)})});});
  await page.getByRole('button',{name:'Earlier scene',exact:true}).click();await expect.poll(()=>entered).toBe(true);
  await expect(page.locator('#conversation-title')).toHaveText('Earlier scene');await expect(page.locator('#prompt')).toBeDisabled();
  await page.clock.fastForward(30_001);await expect(page.locator('#prompt')).toBeEnabled();await expect(page.locator('#send')).toBeEnabled();
  await expect(page.locator('#toast')).toContainText('The request took too long');expect(f.sessions.a.messages).toHaveLength(2);expect(f.chats()).toBe(0);release();
});

test('a delayed canon scan cannot render or accept into a different project',async({page})=>{
  const f=await navigationFixture(page);
  const capture={id:'cap-1',project_id:'a',kind:'character',subject:'A',statement:'Only A'};
  const scan=f.deferredScan('a',capture);
  const settled=page.evaluate(()=>{
    state.activeProjectId='a';state.activeSession={id:'session-a'};
    return scanForCanon('A source','message-a');
  });
  await scan.entered;
  await page.evaluate(()=>{state.activeProjectId='b';state.activeSession={id:'session-b'};});
  scan.release({captures:[capture]});
  await settled;
  await expect(page.locator('#suggestions')).toBeEmpty();
  expect(f.captureRequests().every(request=>request.body.project_id!=='b')).toBe(true);
  expect(f.captureRequests().find(request=>request.body.text==='A source')?.body).toMatchObject({text:'A source',conversation_id:'session-a',message_id:'message-a',project_id:'a'});
});

test('a stale canon cap-1 cannot accept into the current project colliding cap-1',async({page})=>{
  const f=await navigationFixture(page);
  const current={id:'cap-1',project_id:'b',kind:'character',subject:'B',statement:'Only B'};
  const stale={id:'cap-1',project_id:'a',kind:'character',subject:'A',statement:'Only A'};
  f.captureQueues.b.push(current);
  const scan=f.deferredScan('a',stale);
  const settled=page.evaluate(()=>{state.activeProjectId='a';state.activeSession={id:'session-a'};return scanForCanon('A source','message-a');});
  await scan.entered;
  await page.evaluate(()=>{state.activeProjectId='b';state.activeSession={id:'session-b'};});
  scan.release({captures:[stale]});await settled;
  const accept=page.getByRole('button',{name:'Add to canon',exact:true});
  if(await accept.count()){
    await accept.click();
    await expect.poll(()=>f.captureRequests().filter(request=>request.method==='POST'&&Object.hasOwn(request.body,'description')).length).toBe(1);
  }
  expect(f.captureRequests().filter(request=>request.method==='POST'&&Object.hasOwn(request.body,'description'))).toEqual([]);
  expect(f.captureQueues.b).toEqual([current]);
});

test('a current canon scan reloads the complete pending queue',async({page})=>{
  const f=await navigationFixture(page);
  const pending={id:'cap-existing',project_id:'a',kind:'character',subject:'Existing',statement:'Already queued'};
  const scanned={id:'cap-new',project_id:'a',kind:'world_rule',subject:'New',statement:'Fresh from scan'};
  f.captureQueues.a.push(pending);
  const scan=f.deferredScan('a',scanned);
  const settled=page.evaluate(()=>{state.activeProjectId='a';state.activeSession={id:'session-a'};return scanForCanon('New source','message-a');});
  await scan.entered;scan.release({captures:[scanned]});await settled;
  await expect(page.locator('#suggestions .item-card')).toHaveCount(2);
  await expect(page.locator('#suggestions')).toContainText('Already queued');
  await expect(page.locator('#suggestions')).toContainText('Fresh from scan');
});

test('a delayed canon scan cannot reject into a different project',async({page})=>{
  const f=await navigationFixture(page);
  const capture={id:'cap-1',project_id:'a',kind:'character',subject:'A',statement:'Only A'};
  const scan=f.deferredScan('a',capture);
  const settled=page.evaluate(()=>{state.activeProjectId='a';state.activeSession={id:'session-a'};return scanForCanon('A source','message-a');});
  await scan.entered;
  await page.evaluate(()=>{state.activeProjectId='b';state.activeSession={id:'session-b'};});
  scan.release({captures:[capture]});await settled;
  const reject=page.getByRole('button',{name:'Dismiss',exact:true});
  if(await reject.count()){
    await reject.click();
    await expect.poll(()=>f.captureRequests().filter(request=>request.method==='POST'&&Object.keys(request.body).length===0).length).toBe(1);
  }
  expect(f.captureRequests().filter(request=>request.method==='POST'&&Object.keys(request.body).length===0)).toEqual([]);
});

test('a delayed canon scan cannot edit into a different project',async({page})=>{
  const f=await navigationFixture(page);
  const capture={id:'cap-1',project_id:'a',kind:'character',subject:'A',statement:'Only A'};
  const scan=f.deferredScan('a',capture);
  const settled=page.evaluate(()=>{state.activeProjectId='a';state.activeSession={id:'session-a'};return scanForCanon('A source','message-a');});
  await scan.entered;
  await page.evaluate(()=>{state.activeProjectId='b';state.activeSession={id:'session-b'};});
  scan.release({captures:[capture]});await settled;
  await page.evaluate(()=>{window.prompt=()=> 'Edited statement';});
  const edit=page.locator('#suggestions').getByRole('button',{name:'Edit',exact:true});
  if(await edit.count()){
    await edit.click();
    await expect.poll(()=>f.captureRequests().filter(request=>request.method==='PATCH').length).toBe(1);
  }
  expect(f.captureRequests().filter(request=>request.method==='PATCH')).toEqual([]);
});

test('canon edit navigation during a prompt prevents the request',async({page})=>{
  const f=await navigationFixture(page);
  f.captureQueues.a.push({id:'cap-1',project_id:'a',kind:'character',subject:'A',statement:'Only A'});
  await page.evaluate(()=>{state.activeProjectId='a';state.activeSession={id:'session-a'};return loadCanonReviews();});
  await page.evaluate(()=>{
    (window as any).canonPromptCalls=0;
    window.prompt=()=>{
      const call=++(window as any).canonPromptCalls;
      if(call===1){state.activeProjectId='b';state.activeSession={id:'session-b'};return 'Edited A';}
      return 'Edited statement';
    };
  });
  await page.locator('#suggestions').getByRole('button',{name:'Edit',exact:true}).click();
  const promptCalls=await page.evaluate(()=>(window as any).canonPromptCalls);
  if(promptCalls===2)await expect.poll(()=>f.captureRequests().filter(request=>request.method==='PATCH').length).toBe(1);
  expect(f.captureRequests().filter(request=>request.method==='PATCH')).toEqual([]);
  expect(promptCalls).toBe(1);
});

test('canon pending responses must match their origin project IDs',async({page})=>{
  const f=await navigationFixture(page);
  f.captureQueues.a.push(
    {id:'cap-a',project_id:'a',kind:'character',subject:'A',statement:'Only A'},
    {id:'cap-b',project_id:'b',kind:'character',subject:'B',statement:'Wrong project response'},
  );
  await page.evaluate(()=>{state.activeProjectId='a';state.activeSession={id:'session-a'};return loadCanonReviews();});
  await expect(page.locator('#suggestions')).toBeEmpty();
});

test('current canon decisions preserve their origin request bodies and capture IDs',async({page})=>{
  const f=await navigationFixture(page);
  f.captureQueues.a.push(
    {id:'cap-accept',project_id:'a',kind:'character',subject:'Accept',statement:'Accept this'},
    {id:'cap-edit',project_id:'a',kind:'character',subject:'Edit',statement:'Edit this'},
    {id:'cap-reject',project_id:'a',kind:'character',subject:'Reject',statement:'Reject this'},
  );
  await page.evaluate(()=>{state.activeProjectId='a';state.activeSession={id:'session-a'};return loadCanonReviews();});
  const acceptCard=page.locator('#suggestions .item-card').filter({hasText:'Accept this'});
  await acceptCard.getByRole('button',{name:'Add to canon',exact:true}).click();
  await expect(acceptCard).toHaveCount(0);
  expect(f.captureRequests().filter(request=>Object.hasOwn(request.body,'description'))).toEqual([{method:'POST',body:{name:'Accept',description:'Accept this',capture_type:'character',project_id:'a',closes_category:''}}]);
  await page.evaluate(()=>{let calls=0;window.prompt=()=>++calls===1?'Edited subject':'Edited statement';});
  const editCard=page.locator('#suggestions .item-card').filter({hasText:'Edit this'});
  await editCard.getByRole('button',{name:'Edit',exact:true}).click();
  await expect(page.locator('#suggestions')).toContainText('Edited statement');
  expect(f.captureRequests().filter(request=>request.method==='PATCH')).toEqual([{method:'PATCH',body:{subject:'Edited subject',statement:'Edited statement',project_id:'a'}}]);
  const rejectCard=page.locator('#suggestions .item-card').filter({hasText:'Reject this'});
  await rejectCard.getByRole('button',{name:'Dismiss',exact:true}).click();
  await expect(rejectCard).toHaveCount(0);
  expect(f.captureRequests().filter(request=>request.method==='POST'&&Object.keys(request.body).length===0)).toHaveLength(1);
  expect(f.captureQueues.a.map((capture:any)=>capture.id)).toEqual(['cap-edit']);
  expect(f.captureQueues.a[0]).toMatchObject({id:'cap-edit',project_id:'a',subject:'Edited subject',statement:'Edited statement'});
});

async function installModelChoices(page:Page) {
  await page.evaluate(()=>{
    state.models=[
      {id:'fixture',label:'Fixture',available:true},
      {id:'model-one',label:'Model one',available:true},
      {id:'model-two',label:'Model two',available:true},
    ];
    syncModelPicker();
  });
}

function modelPatchGate() {
  let enteredResolve!:()=>void;let release!:()=>void;
  const entered=new Promise<void>(resolve=>enteredResolve=resolve);
  const hold=new Promise<void>(resolve=>release=resolve);
  return {entered,get hold(){enteredResolve();return hold;},release};
}

test('a delayed model PATCH for Earlier scene cannot replace Later scene',async({page})=>{
  const f=await navigationFixture(page);
  await page.getByRole('button',{name:'Earlier scene',exact:true}).click();
  await expect(page.locator('#conversation-title')).toHaveText('Earlier scene');
  await installModelChoices(page);
  const gate=modelPatchGate();
  await page.route('**/sessions/a',async route=>{
    if(route.request().method()!=='PATCH')return route.fallback();
    await gate.hold;if(route.request().failure())return;
    const posted=route.request().postDataJSON();
    const updated={...f.sessions.a,model:posted.model,revision:f.sessions.a.revision+1};
    f.sessions.a=updated;
    await route.fulfill({json:updated});
  });
  const patched=page.waitForResponse(response=>new URL(response.url()).pathname==='/sessions/a'&&response.request().method()==='PATCH');
  await page.locator('#model-select').selectOption('model-one');await gate.entered;
  await page.getByRole('button',{name:'Later scene',exact:true}).click();
  await expect(page.locator('#conversation-title')).toHaveText('Later scene');
  gate.release();await patched;
  await expect(page.locator('#conversation-title')).toHaveText('Later scene');
  await expect.poll(()=>page.evaluate(()=>({sessionId:state.activeSession?.id,model:state.model}))).toEqual({sessionId:'b',model:'fixture'});
});

test('rapid model selections serialize PATCH requests and retain the latest current model',async({page})=>{
  const f=await navigationFixture(page);
  await page.getByRole('button',{name:'Earlier scene',exact:true}).click();
  await installModelChoices(page);
  const first=modelPatchGate(),second=modelPatchGate();const requests:string[]=[];
  await page.route('**/sessions/a',async route=>{
    if(route.request().method()!=='PATCH')return route.fallback();
    const posted=route.request().postDataJSON();requests.push(posted.model);
    const gate=posted.model==='model-one'?first:second;
    await gate.hold;if(route.request().failure())return;
    const updated={...f.sessions.a,model:posted.model,revision:f.sessions.a.revision+1};
    f.sessions.a=updated;await route.fulfill({json:updated});
  });
  await page.locator('#model-select').selectOption('model-one');await first.entered;
  await page.locator('#model-select').selectOption('model-two');
  await page.waitForTimeout(100);
  expect(requests).toEqual(['model-one']);
  first.release();await second.entered;
  expect(requests).toEqual(['model-one','model-two']);
  const patched=page.waitForResponse(response=>new URL(response.url()).pathname==='/sessions/a'&&response.request().method()==='PATCH');
  second.release();await patched;
  await expect.poll(()=>page.evaluate(()=>({sessionId:state.activeSession?.id,model:state.model,sessionModel:state.activeSession?.model}))).toEqual({sessionId:'a',model:'model-two',sessionModel:'model-two'});
});

test('a stale model error cannot restore a previous value over a newer selection',async({page})=>{
  const f=await navigationFixture(page);
  await page.getByRole('button',{name:'Earlier scene',exact:true}).click();
  await installModelChoices(page);
  const first=modelPatchGate(),second=modelPatchGate();
  await page.route('**/sessions/a',async route=>{
    if(route.request().method()!=='PATCH')return route.fallback();
    const posted=route.request().postDataJSON();const gate=posted.model==='model-one'?first:second;
    await gate.hold;if(route.request().failure())return;
    if(posted.model==='model-one')return route.fulfill({status:409,json:{detail:'Synthetic stale model write'}});
    const updated={...f.sessions.a,model:posted.model,revision:f.sessions.a.revision+1};
    f.sessions.a=updated;await route.fulfill({json:updated});
  });
  await page.locator('#model-select').selectOption('model-one');await first.entered;
  await page.locator('#model-select').selectOption('model-two');
  const firstError=page.waitForResponse(response=>new URL(response.url()).pathname==='/sessions/a'&&response.request().method()==='PATCH'&&response.status()===409);
  first.release();await second.entered;await firstError;
  await expect.poll(()=>page.evaluate(()=>state.model)).toBe('model-two');
  second.release();
  await expect.poll(()=>page.evaluate(()=>({model:state.model,sessionModel:state.activeSession?.model}))).toEqual({model:'model-two',sessionModel:'model-two'});
});

async function installOutlineRoutes(page:Page,f:any) {
  let artifactEnteredResolve!:()=>void;let artifactRelease!:()=>void;
  const artifactEntered=new Promise<void>(resolve=>artifactEnteredResolve=resolve);
  const artifactHold=new Promise<void>(resolve=>artifactRelease=resolve);
  const sessionPosts:Array<{body:any,session:any}>=[];
  await page.route('**/v1/artifacts/artifact-1?**',async route=>{
    artifactEnteredResolve();await artifactHold;if(route.request().failure())return;
    await route.fulfill({json:{artifact:{id:'artifact-1',current_version:1,working_copy_revision:0},content:'Existing outline draft',working_copy:null}});
  });
  await page.route('**/sessions/',async route=>{
    if(route.request().method()!=='POST')return route.fallback();
    const body=route.request().postDataJSON();const id=`created-${sessionPosts.length+1}`;
    const session={id,project_id:body.project_id,title:body.title,model:body.model,revision:0,messages:[]};
    sessionPosts.push({body,session});f.sessions[id]=session;
    await route.fulfill({json:session});
  });
  return {artifactEntered,artifactRelease,sessionPosts};
}

async function startOutline(page:Page,node:any) {
  return page.evaluate(n=>{
    state.activeProjectId='a';state.activeSession={id:'a',title:'Earlier scene',model:'fixture',revision:0,messages:[]};
    state.manuscript={nodes:[n],version:1};state.busy=false;state.continuationBlocked=false;
    (window as any).outlineSubmits=0;
    const form=document.querySelector('#composer') as HTMLFormElement;
    const submit=form.requestSubmit;
    form.requestSubmit=function(){(window as any).outlineSubmits+=1;return submit.call(this);};
    return generateFromOutline(n);
  },node);
}

test('a delayed outline artifact read cannot create or submit a session in another project',async({page})=>{
  const f=await navigationFixture(page);const routes=await installOutlineRoutes(page,f);
  const node={id:'node-a',artifact_id:'artifact-1',title:'Old section',kind:'scene',parent_id:null};
  const settled=startOutline(page,node);await routes.artifactEntered;
  await page.evaluate(()=>{state.activeProjectId='b';state.projectEpoch+=1;state.activeSession={id:'b',title:'Later scene',model:'fixture',revision:0,messages:[]};});
  routes.artifactRelease();await settled;
  expect(routes.sessionPosts).toEqual([]);
  expect(f.chats()).toBe(0);
  expect(await page.evaluate(()=>(window as any).outlineSubmits)).toBe(0);
});

test('outline Send uses the session and generation binding returned by createSession',async({page})=>{
  const f=await navigationFixture(page);const routes=await installOutlineRoutes(page,f);
  const node={id:'node-a',artifact_id:'artifact-1',title:'Current section',kind:'scene',parent_id:null};
  const settled=startOutline(page,node);await routes.artifactEntered;routes.artifactRelease();await settled;
  await expect.poll(()=>f.chats()).toBe(1);
  expect(routes.sessionPosts).toHaveLength(1);
  expect(routes.sessionPosts[0].body.project_id).toBe('a');
  expect(routes.sessionPosts[0].session.messages).toHaveLength(2);
  expect(routes.sessionPosts[0].session.messages[0].content).toContain('Draft the scene “Current section”.');
  expect(routes.sessionPosts[0].session.messages[1].content).toBe('The selected scene continues.');
  expect(f.sessions.a.messages).toHaveLength(2);
  expect(await page.evaluate(()=>(window as any).outlineSubmits)).toBe(1);
});

test('direction partial save refreshes the successful side and retry preserves failed edits',async({page})=>{
  await navigationFixture(page);
  let projectVersion=1,settingsVersion=0,settingsAttempts=0;
  let project={project_brief:'',collaborator_stance:'',voice_style_guidance:'',has_guidance:false,version:1};
  let settings={available:true,enabled:true,version:0,fallback_model:null};
  const projectPuts:any[]=[],settingsPuts:any[]=[];
  await page.route(/\/v1\/project(?:\?.*)?$/,async route=>{
    if(route.request().method()!=='PUT')return route.fulfill({json:project});
    const posted=route.request().postDataJSON();projectPuts.push(posted);
    project={project_brief:posted.project_brief,collaborator_stance:posted.collaborator_stance,voice_style_guidance:posted.voice_style_guidance,has_guidance:true,version:++projectVersion};
    await route.fulfill({json:project});
  });
  await page.route(/\/v1\/generation\/settings(?:\?.*)?$/,async route=>{
    if(route.request().method()!=='PUT')return route.fulfill({json:settings});
    const posted=route.request().postDataJSON();settingsPuts.push(posted);settingsAttempts+=1;
    if(settingsAttempts===1)return route.fulfill({status:409,json:{detail:'Synthetic generation settings conflict'}});
    settings={available:true,enabled:posted.enabled,version:++settingsVersion,fallback_model:posted.fallback_model};
    await route.fulfill({json:settings});
  });
  await page.locator('#edit-project').click();
  await page.locator('#project-brief').fill('Direction saved on the successful side.');
  await page.locator('#generation-enabled').uncheck();
  await page.locator('#save-project').click();
  await expect.poll(()=>projectPuts.length).toBe(1);
  await expect.poll(()=>settingsPuts.length).toBe(1);
  await expect(page.locator('#project-settings')).toBeVisible();
  await expect(page.locator('#generation-enabled')).not.toBeChecked();
  await expect(page.locator('#project-brief')).toHaveValue('Direction saved on the successful side.');
  await expect.poll(()=>page.evaluate(()=>state.project?.version)).toBe(2);
  const baseline=JSON.parse(await page.evaluate(()=>projectDirectionBaseline));
  expect(baseline).toMatchObject({brief:'Direction saved on the successful side.',enabled:true});
  expect(await page.evaluate(()=>projectDirectionDirty())).toBe(true);
  await expect(page.locator('#toast')).toContainText('Project direction saved; generation settings were not saved');
  await page.locator('#save-project').click();
  await expect.poll(()=>projectPuts.length).toBe(2);
  await expect.poll(()=>settingsPuts.length).toBe(2);
  await expect(page.locator('#project-settings')).not.toBeVisible();
  await expect(page.locator('#generation-enabled')).not.toBeChecked();
  expect(projectPuts.map(body=>body.expected_version)).toEqual([1,2]);
  expect(settingsPuts.map(body=>body.expected_version)).toEqual([0,0]);
  expect(settingsPuts[1].enabled).toBe(false);
});
