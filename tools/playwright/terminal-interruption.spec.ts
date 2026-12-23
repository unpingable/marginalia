import {expect,Page,test} from '@playwright/test';

test('reported failure shows read-only review status and restores it after reload',async({page})=>{
  let reported=false, submissions=0;
  const f=await fixture(page,{existing:true,terminal:true});
  await page.route('**/v1/incidents**',async route=>{
    if(route.request().method()==='POST') {reported=true;submissions++;return route.fulfill({json:{incident_id:'incident-readable',created_at:'2026-10-06T12:00:00Z'}});}
    return route.fulfill({json:reported?{incident_id:'incident-readable',status:'needs_review',updated_at:'2026-10-06T12:00:01Z',message:'Your report has been saved for review. Automatic repair is not enabled.'}:{incident_id:null,status:null,updated_at:null,message:''}});
  });
  await page.getByRole('button',{name:'Report this failure',exact:true}).click();
  await page.locator('#save-incident').click();
  await expect(page.locator('#incident-result')).toContainText('Needs review');
  await page.locator('#close-incident').click();
  await expect(page.locator('.incident-status')).toContainText('Needs review');
  await expect(page.locator('.incident-status details')).not.toHaveAttribute('open');
  await expect(page.locator('.incident-status')).not.toContainText('Docket');
  await page.reload();await page.locator('button.session',{hasText:'Seaside clock'}).click();
  await expect(page.locator('.incident-status')).toContainText('Needs review');
  expect(submissions).toBe(1);expect(f.chats).toHaveLength(0);
});

test('status failure after capture keeps saved acknowledgment without another submission',async({page})=>{
  let submissions=0;
  await fixture(page,{existing:true,terminal:true});
  await page.route('**/v1/incidents**',async route=>{
    if(route.request().method()==='POST') {submissions++;return route.fulfill({json:{incident_id:'incident-readable',created_at:'2026-10-06T12:00:00Z'}});}
    return route.fulfill({status:503,json:{detail:'Report status is temporarily unavailable'}});
  });
  await page.getByRole('button',{name:'Report this failure',exact:true}).click();
  await page.locator('#save-incident').click();
  await expect(page.locator('#incident-result')).toContainText('Reported');
  await expect(page.locator('#incident-result')).toContainText('Your report is saved. Its latest status is unavailable.');
  await expect(page.locator('#incident-result')).not.toContainText('not saved');
  expect(submissions).toBe(1);
});

async function fixture(page:Page, options:{existing?:boolean,terminal?:boolean,proof?:any,newer?:boolean,admission?:any,multiple?:boolean}={}) {
  const input='Ada puts the brass gear beside the seaside clock. 🌊';let terminal=options.terminal??false;let hold:any=null;
  const sessions:any={a:{id:'a',project_id:'fixture',title:'Seaside clock',model:'fixture',revision:0,messages:[]},b:{id:'b',project_id:'fixture',title:'Other scene',model:'fixture',revision:1,messages:[{id:'bu',role:'user',content:'Earlier other prompt'},{id:'ba',role:'assistant',content:'Earlier other answer'}]}};
  const chats:any[]=[],drafts=new Map<string,any>();let n=0;
  const old:any={outcome:'unknown',request_id:'old-generation',client_request_id:'old-client',project_id:'fixture',session_id:'a',submitted_content:input,request_created_at:'2026-10-04T03:59:59Z',execution_terminal:terminal,continuation_allowed:terminal,interrupted_at:null,interruption_reason:null,message:'The provider outcome is still unknown; another generation is not yet safe.'};
  let existing=options.existing??false;let newer=options.newer??false;
  function oldResult(){return {...old,execution_terminal:options.proof??terminal,continuation_allowed:Object.hasOwn(options,'admission')?options.admission:terminal&&!newer,interrupted_at:terminal?'2026-10-04T04:00:00Z':null,interruption_reason:terminal?'provider_response_body_incomplete':null};}
  const next={outcome:'pending',request_id:'newer-generation',client_request_id:'newer-client',message:'A later request is active.'};
  await page.route('**/*',async route=>{const req=route.request();if(req.resourceType()==='document')return route.continue();const u=new URL(req.url()),p=u.pathname,body=req.postData()?JSON.parse(req.postData()!):{};let result:any={};
    if(p==='/v1/workspaces')result={default_workspace_id:'fixture',workspaces:[{id:'fixture',name:'Synthetic workspace',default_project_id:'fixture'}]};
    else if(p==='/v1/projects')result={default_project_id:'fixture',projects:[{id:'fixture',name:'Synthetic project',workspace_id:'fixture',context_id:'fixture'}]};
    else if(p==='/v1/models')result={default_model:'fixture',data:[{id:'fixture',label:'Fixture',available:true}]};
    else if(p==='/v1/generation/settings')result={available:true,enabled:true,version:0};
    else if(p==='/v1/backends')result={connected:true};
    else if(p==='/v1/system')result={maintenance:{active:false},deployment:{version:'fixture',build_sha:'fixture'}};
    else if(p==='/sessions/')result={sessions:Object.values(sessions)};
    else if(p.startsWith('/sessions/'))result=sessions[p.split('/').at(-1)!];
    else if(p==='/v1/generations')result={generations:u.searchParams.get('session_id')==='a'&&existing?[oldResult(),...(options.multiple?[{...oldResult(),request_id:'other-interruption',client_request_id:'other-old-client',submitted_content:'Another distinct interrupted input.'}]:[]),...(newer?[next]:[])]:[]};
    else if(p==='/v1/generations/old-generation') {if(hold){const g=hold;hold=null;g.entered=true;await g.promise;result=g.result;}else result=oldResult();}
    else if(p==='/v1/generations/newer-generation')result=next;
    else if(p==='/v1/chat/completions'){
      chats.push(body);const content=body.messages.at(-1).content;
      if(chats.length===1&&!existing){existing=true;old.client_request_id=body.client_request_id;old.submitted_content=content;result={outcome:'pending',request_id:old.request_id,client_request_id:body.client_request_id};}
      else {const s=sessions[body.session_id];const pair=[{id:'new-u',role:'user',content,timestamp:'2026-10-04T04:05:00Z'},{id:'new-a',role:'assistant',content:'The clock keeps ticking.',timestamp:'2026-10-04T04:05:01Z'}];s.messages.push(...pair);s.revision++;result={outcome:'authored',request_id:'authored-generation',client_request_id:body.client_request_id,committed_messages:pair};}
    }
    else if(p==='/v1/prompt-drafts') {const draft={id:'draft-'+(++n),capability:'cap-'+n,project_id:'fixture',state:'editing',revision:0,content:''};drafts.set(draft.id,draft);result=draft;}
    else if(p.startsWith('/v1/prompt-drafts/')) {const id=p.split('/')[3],draft=drafts.get(id);if(!draft)return route.fulfill({status:404,contentType:'application/json',body:'{}'});if(req.method()==='PUT')Object.assign(draft,{content:body.content,revision:draft.revision+1});else if(p.endsWith('/submit'))Object.assign(draft,{state:'submitted',session_id:body.session_id,client_request_id:body.client_request_id,revision:draft.revision+1});else if(req.method()==='DELETE')drafts.delete(id);result=draft;}
    else if(p==='/v1/markdown')result={html:body.content};
    else if(p==='/v1/project')result={version:1};
    else if(p==='/v1/governed-chat/pending')result={pending:null};
    else if(p==='/v1/artifacts')result={artifacts:[]};
    else if(p==='/v1/manuscript')result={nodes:[]};
    else if(p.includes('characters'))result={characters:[]};
    else if(p.includes('world-rules'))result={rules:[]};
    else if(p.includes('forbidden'))result={forbidden:[]};
    else if(p.includes('captures')||p.includes('capture/scan'))result={captures:[]};
    else if(p.includes('snapshots'))result={snapshots:[]};
    await route.fulfill({status:200,contentType:'application/json',body:JSON.stringify(result)});
  });
  await page.goto('/');await page.locator('button.session',{hasText:'Seaside clock'}).click();
  return {input,chats,drafts,sessions,oldResult,occupy(){existing=true;terminal=false;},prove(){terminal=true;},holdOld(result:any){let release!:()=>void;const promise=new Promise<void>(resolve=>release=resolve);const g={entered:false,promise,release,result};hold=g;return g;},startNewer(){newer=true;},stopNewer(){newer=false;}};
}

test('originating browser interruption preserves input outside canon and permits a fresh ordinary turn',async({page})=>{
 const f=await fixture(page);await expect(page.locator('#prompt')).toBeEnabled();await page.locator('#prompt').fill(f.input);await page.locator('#send').click();await expect(page.locator('#send')).toBeDisabled();await expect.poll(()=>f.chats.length).toBe(1);f.prove();
 await expect(page.getByText('Response interrupted',{exact:true})).toBeVisible();await expect(page.locator('.interrupted-input')).toHaveText(f.input);await expect(page.locator('#prompt')).toBeEnabled();await expect(page.locator('#send')).toBeEnabled();expect(f.sessions.a.messages).toEqual([]);expect(f.drafts.get('draft-1').state).toBe('submitted');expect(f.oldResult().outcome).toBe('unknown');
 const original=f.chats[0].client_request_id;await expect.poll(()=>page.evaluate(()=>localStorage.getItem('marginalia.durable-generation.fixture.a'))).toBeNull();
 await page.locator('#prompt').fill('Ada tries a different gear.');await page.locator('#send').click();await expect(page.getByText('The clock keeps ticking.',{exact:true})).toBeVisible();expect(f.chats).toHaveLength(2);expect(f.chats[1].client_request_id).not.toBe(original);expect(f.sessions.a.messages).toHaveLength(2);await expect(page.locator('.interrupted-input')).toHaveText(f.input);expect(f.oldResult().outcome).toBe('unknown');
 await page.reload();await page.locator('button.session',{hasText:'Seaside clock'}).click();await expect(page.locator('.interrupted-input')).toHaveText(f.input);await expect(page.locator('#send')).toBeEnabled();expect(f.chats).toHaveLength(2);
 expect(await page.locator('[data-interrupted-request]').evaluate(e=>!!(e.compareDocumentPosition(document.querySelector('[data-message-id="new-u"]')!)&Node.DOCUMENT_POSITION_FOLLOWING))).toBe(true);
 await page.screenshot({path:test.info().outputPath('interrupted-reload-and-new-turn.png')});
});

test('reload of a closed UNKNOWN needs no local request and preserves its distinct reportable input',async({page})=>{
 const f=await fixture(page,{existing:true,terminal:true});await expect(page.getByText('Response interrupted',{exact:true})).toBeVisible();await expect(page.locator('.interrupted-input')).toHaveText(f.input);await expect(page.locator('#prompt')).toHaveValue('');await expect(page.locator('#send')).toBeEnabled();await expect(page.getByRole('button',{name:'Report this failure',exact:true})).toBeVisible();
 await page.reload();await page.locator('button.session',{hasText:'Seaside clock'}).click();await expect(page.locator('.interrupted-input')).toHaveCount(1);await expect(page.locator('#send')).toBeEnabled();expect(f.chats).toHaveLength(0);expect(f.sessions.a.messages).toEqual([]);
});

test('a transient generation-status read failure retries and restores the composer',async({page})=>{
 const f=await fixture(page,{existing:true,terminal:true});
 let reads=0,allowRead=false;
 await page.route('**/v1/generations?*',async route=>{
   reads++;
   if(!allowRead)return route.fulfill({status:503,contentType:'application/json',body:JSON.stringify({detail:'temporary read failure'})});
   return route.fallback();
 });
 await page.locator('button.session',{hasText:'Seaside clock'}).click();
 await expect(page.locator('#prompt')).toBeDisabled();
 await expect(page.getByText('Marginalia could not check the previous response.',{exact:false})).toBeVisible();
 await expect(page.getByRole('button',{name:'Check again'})).toBeVisible();
 const failedReads=reads;
 allowRead=true;
 await expect.poll(()=>reads,{timeout:6000}).toBeGreaterThan(failedReads);
 await expect(page.locator('#prompt')).toBeEnabled();
 await expect(page.locator('.interrupted-input')).toHaveText(f.input);
 await expect(page.getByRole('button',{name:'Check again'})).toHaveCount(0);
 expect(f.chats).toHaveLength(0);
});

test('failed status inspection never permits submission before an affirmative continuation',async({page})=>{
 test.setTimeout(30_000);
 const f=await fixture(page,{existing:true,terminal:true,admission:false});
 let reads=0,allowRead=false;
 await page.route('**/v1/generations?*',async route=>{
   reads++;
   if(!allowRead)return route.fulfill({status:503,contentType:'application/json',body:JSON.stringify({detail:'temporary read failure'})});
   return route.fallback();
 });
 await page.locator('button.session',{hasText:'Seaside clock'}).click();
 await expect(page.getByRole('button',{name:'Check again'})).toBeVisible();
 await expect(page.locator('#prompt')).toBeDisabled();
 allowRead=true;
 // The page also checks again by itself three seconds after a failed read. If that automatic check lands
 // between allowing reads and the click, it succeeds and removes the button; either route is a real re-check.
 await page.getByRole('button',{name:'Check again'}).click({timeout:5_000}).catch(()=>{});
 await expect.poll(()=>reads).toBeGreaterThan(1);
 await expect(page.getByText('Response interrupted',{exact:true})).toBeVisible();
 await expect(page.locator('#prompt')).toBeDisabled();
 await page.locator('#composer').evaluate((form:HTMLFormElement)=>form.requestSubmit());
 expect(f.chats).toHaveLength(0);
});

test('active UNKNOWN stays blocked after reload until exact terminal proof arrives',async({page})=>{
 const f=await fixture(page,{existing:true});await expect(page.locator('[data-generation-outcome="unknown"]')).toBeVisible();await expect(page.locator('#prompt')).toBeDisabled();await expect(page.locator('#send')).toBeDisabled();
 await page.locator('#prompt').evaluate((e:HTMLTextAreaElement)=>e.value='Premature input');await page.locator('#composer').evaluate((e:HTMLFormElement)=>e.requestSubmit());expect(f.chats).toHaveLength(0);
 await page.reload();await page.locator('button.session',{hasText:'Seaside clock'}).click();await expect(page.locator('#send')).toBeDisabled();f.prove();await expect(page.getByText('Response interrupted',{exact:true})).toBeVisible();await expect(page.locator('#send')).toBeEnabled();expect(f.chats).toHaveLength(0);
});

test('a string proof cannot unlock UNKNOWN',async({page})=>{
 const f=await fixture(page,{existing:true,terminal:true,proof:'true'});await expect(page.locator('[data-generation-outcome="unknown"]')).toBeVisible();await expect(page.locator('#send')).toBeDisabled();await expect(page.getByText('Response interrupted',{exact:true})).toHaveCount(0);expect(f.chats).toHaveLength(0);
});

test('a closed older UNKNOWN cannot hide a later active request in the same session',async({page})=>{
 const f=await fixture(page,{existing:true,terminal:true,newer:true});await expect(page.locator('.interrupted-input')).toHaveText(f.input);await expect(page.locator('#send')).toBeDisabled();await expect(page.getByText('Writing…',{exact:true})).toBeVisible();expect(f.chats).toHaveLength(0);
});

test('late old-session poll cannot render an interrupted input or change the selected session',async({page})=>{
 const f=await fixture(page,{existing:true});await expect(page.locator('#send')).toBeDisabled();const g=f.holdOld({...f.oldResult(),execution_terminal:true,continuation_allowed:true});await expect.poll(()=>g.entered).toBe(true);
 await page.locator('button.session',{hasText:'Other scene'}).click();await expect(page.locator('#conversation-title')).toHaveText('Other scene');await expect(page.locator('#send')).toBeEnabled();await page.locator('#prompt').fill('Keep this other-session draft.');g.release();await page.waitForTimeout(100);await expect(page.locator('#prompt')).toHaveValue('Keep this other-session draft.');await expect(page.locator('.interrupted-input')).toHaveCount(0);await expect(page.locator('#conversation-title')).toHaveText('Other scene');expect(f.chats).toHaveLength(0);
});


test('proven closure without an affirmative admission hint stays blocked',async({page})=>{
 const f=await fixture(page,{existing:true,terminal:true,admission:null});await expect(page.getByText('Response interrupted',{exact:true})).toBeVisible();await expect(page.locator('#send')).toBeDisabled();expect(f.chats).toHaveLength(0);
});

test('distinct interrupted occurrences survive reload without replacing their inputs',async({page})=>{
 const f=await fixture(page,{existing:true,terminal:true,multiple:true});await expect(page.locator('.interrupted-input')).toHaveCount(2);await expect(page.locator('.interrupted-input')).toHaveText([f.input,'Another distinct interrupted input.']);await page.reload();await page.locator('button.session',{hasText:'Seaside clock'}).click();await expect(page.locator('.interrupted-input')).toHaveCount(2);await expect(page.getByRole('button',{name:'Report this failure',exact:true})).toHaveCount(2);expect(f.sessions.a.messages).toEqual([]);expect(f.chats).toHaveLength(0);
});

test('a concurrent admission refusal blocks new work and retains the refused input until earlier closure',async({page})=>{
 const f=await fixture(page);let attempts=0;await page.route('**/v1/chat/completions',async route=>{attempts++;f.occupy();const body=route.request().postDataJSON();await route.fulfill({status:409,contentType:'application/json',body:JSON.stringify({outcome:'blocked',failure_type:'generation_in_progress',blocking_request_id:'old-generation',client_request_id:body.client_request_id,message:'The previous response is still being checked. Your new input has not been submitted.',retryable:false})});});
 await expect(page.locator('#send')).toBeEnabled();const refused='Ada keeps this new input while the previous response is checked.';await page.locator('#prompt').fill(refused);await page.locator('#send').click();await expect(page.locator('#send')).toBeDisabled();await expect(page.locator('#prompt')).toHaveValue(refused);await expect(page.getByRole('button',{name:'Try again',exact:true})).toHaveCount(0);await expect.poll(()=>attempts).toBe(1);await expect(page.getByText('Checking response…',{exact:true})).toBeVisible();f.prove();await expect(page.getByText('Response interrupted',{exact:true})).toBeVisible();await expect(page.locator('#send')).toBeEnabled();await expect(page.locator('#prompt')).toHaveValue(refused);expect(attempts).toBe(1);expect(f.sessions.a.messages).toEqual([]);await expect.poll(()=>[...f.drafts.values()].some(d=>d.state==='editing'&&d.content===refused)).toBe(true);
});


test('a session-list timeout cannot release a bound session with an unproven UNKNOWN',async({page})=>{
 const f=await fixture(page);await expect(page.locator('#send')).toBeEnabled();f.occupy();await page.clock.install();let entered=false;let release!:()=>void;const hold=new Promise<void>(resolve=>release=resolve);
 await page.route('**/sessions/?**',async route=>{entered=true;await hold;if(!route.request().failure())await route.fulfill({status:200,contentType:'application/json',body:JSON.stringify({sessions:Object.values(f.sessions)})});});
 await page.locator('button.session',{hasText:'Seaside clock'}).click();await expect.poll(()=>entered).toBe(true);await page.clock.fastForward(30001);await expect(page.locator('#toast')).toContainText('The conversation could not be opened');await expect(page.locator('[data-generation-outcome="unknown"]')).toBeVisible();await expect(page.locator('#send')).toBeDisabled();expect(f.chats).toHaveLength(0);release();
});


test('newer authored recovery discards the older interrupted admission snapshot',async({page})=>{
 const f=await fixture(page,{existing:true,terminal:true,newer:true});
 await expect(page.locator('.interrupted-input')).toHaveText(f.input);
 await expect(page.locator('#send')).toBeDisabled();
 await expect(page.getByText('Writing…',{exact:true})).toBeVisible();
 expect(f.oldResult().continuation_allowed).toBe(false);
 const pair=[{id:'recovered-u',role:'user',content:'Ada selects a different gear.',timestamp:'2026-10-04T04:05:00Z'},
 {id:'recovered-a',role:'assistant',content:'A newer response was authored.',timestamp:'2026-10-04T04:05:01Z'}];
 f.sessions.a.messages.push(...pair);f.sessions.a.revision++;f.stopNewer();
 await page.route('**/v1/generations/newer-generation*',async route=>route.fulfill({status:200,contentType:'application/json',body:JSON.stringify({outcome:'authored',request_id:'newer-generation',client_request_id:'newer-client',committed_messages:pair})}));
 await expect(page.getByText('A newer response was authored.',{exact:true})).toBeVisible();
 await page.screenshot({path:test.info().outputPath('newer-authored-with-older-interruption.png')});
 await expect(page.locator('#send')).toBeEnabled();await expect(page.locator('#prompt')).toBeEnabled();
 await expect(page.locator('.interrupted-input')).toHaveText(f.input);expect(f.oldResult().outcome).toBe('unknown');expect(f.chats).toHaveLength(0);
 const fresh='Ada checks the repaired escapement.';await page.locator('#prompt').fill(fresh);await page.locator('#send').click();
 await expect(page.getByText('The clock keeps ticking.',{exact:true})).toBeVisible();
 expect(f.chats).toHaveLength(1);expect(f.chats[0].messages.at(-1).content).toBe(fresh);
 expect(f.chats[0].client_request_id).not.toBe('old-client');expect(f.chats[0].client_request_id).not.toBe('newer-client');
 expect(f.sessions.a.messages.slice(0,2)).toEqual(pair);expect(f.sessions.a.messages).toHaveLength(4);
 await expect(page.locator('.interrupted-input')).toHaveText(f.input);expect(f.oldResult().outcome).toBe('unknown');
 await page.reload();await page.locator('button.session',{hasText:'Seaside clock'}).click();
 await expect(page.locator('#send')).toBeEnabled();await expect(page.locator('.interrupted-input')).toHaveText(f.input);expect(f.chats).toHaveLength(1);
});

test('late status from a closed report cannot overwrite the next report dialog',async({page})=>{
  await fixture(page,{existing:true,terminal:true,multiple:true});
  let reported=false, entered=false;let release!:()=>void;
  const held=new Promise<void>(resolve=>release=resolve);
  await page.route('**/v1/incidents**',async route=>{
    if(route.request().method()==='POST') {reported=true;return route.fulfill({json:{incident_id:'incident-first',created_at:'2026-10-06T12:00:00Z'}});}
    if(reported) {entered=true;await held;return route.fulfill({json:{incident_id:'incident-first',status:'needs_review',updated_at:'2026-10-06T12:00:01Z',message:'First report saved for review.'}});}
    return route.fulfill({json:{incident_id:null,status:null,updated_at:null,message:''}});
  });
  await page.getByRole('button',{name:'Report this failure',exact:true}).first().click();
  await page.locator('#save-incident').click();await expect.poll(()=>entered).toBe(true);
  await page.locator('#close-incident').click();
  await page.getByRole('button',{name:'Report this failure',exact:true}).nth(1).click();
  release();await expect(page.locator('.incident-status').first()).toContainText('Needs review');
  await expect(page.locator('#incident-result')).toBeEmpty();await expect(page.locator('#save-incident')).toBeEnabled();
});

test('Attempt repair is explicit, deduplicated and restores its result after reload',async({page})=>{
  await fixture(page,{existing:true,terminal:true});
  let reported=false,submissions=0,attempts=0,requested=false,status='investigating';
  await page.route('**/v1/incidents**',async route=>{
    const req=route.request(),path=new URL(req.url()).pathname;
    if(path.endsWith('/attempt-repair')) {
      attempts++;requested=true;
      expect(req.postDataJSON()).toEqual({project_id:'fixture',session_id:'a',occurrence_id:'old-generation'});
    } else if(req.method()==='POST') {reported=true;submissions++;return route.fulfill({json:{incident_id:'incident-readable',created_at:'2026-10-06T12:00:00Z'}});}
    return route.fulfill({json:reported?{incident_id:'incident-readable',status:requested?status:'needs_review',repair_requested:requested,updated_at:'2026-10-06T12:00:01Z',message:requested?'Your reported failure is being investigated.':'Your report has been saved for review.'}:{incident_id:null,status:null,updated_at:null,message:''}});
  });
  await page.getByRole('button',{name:'Report this failure',exact:true}).click();await page.locator('#save-incident').click();
  await expect(page.locator('#incident-result')).toContainText('Needs review');expect(attempts).toBe(0);
  await page.locator('#incident-result').getByRole('button',{name:'Attempt repair',exact:true}).click();
  await expect(page.locator('#incident-result')).toContainText('Investigating');
  await expect(page.locator('#incident-result .attempt-repair')).toHaveCount(0);expect(attempts).toBe(1);
  expect(submissions).toBe(1);
  await page.locator('#close-incident').click();status='fixed';
  await page.reload();await page.locator('button.session',{hasText:'Seaside clock'}).click();
  await expect(page.locator('.incident-status')).toContainText('Fixed');
  await expect(page.locator('.incident-status .attempt-repair')).toHaveCount(0);expect(attempts).toBe(1);
});

test('ineligible Attempt repair shows Needs review and never automatically retries',async({page})=>{
  await fixture(page,{existing:true,terminal:true});let requested=false,attempts=0;
  await page.route('**/v1/incidents**',async route=>{
    if(new URL(route.request().url()).pathname.endsWith('/attempt-repair')){requested=true;attempts++;}
    return route.fulfill({json:{incident_id:'incident-readable',status:'needs_review',repair_requested:requested,updated_at:'2026-10-06T12:00:01Z',message:requested?'Your repair request is saved. A governed repair is not enrolled for this incident.':'Your report has been saved for review.'}});
  });
  await expect(page.locator('.incident-status')).toContainText('Needs review');expect(attempts).toBe(0);
  await page.locator('.incident-status').getByRole('button',{name:'Attempt repair',exact:true}).click();
  await expect(page.locator('.incident-status')).toContainText('not enrolled');
  await expect(page.locator('.incident-status .attempt-repair')).toHaveCount(0);
  await page.reload();await page.locator('button.session',{hasText:'Seaside clock'}).click();
  await expect(page.locator('.incident-status')).toContainText('Needs review');expect(attempts).toBe(1);
});

test('a late Attempt repair response cannot overwrite a different report dialog',async({page})=>{
  await fixture(page,{existing:true,terminal:true,multiple:true});let entered=false;let release!:()=>void;
  const held=new Promise<void>(resolve=>release=resolve);
  await page.route('**/v1/incidents**',async route=>{
    if(new URL(route.request().url()).pathname.endsWith('/attempt-repair')) {
      entered=true;await held;return route.fulfill({json:{incident_id:'incident-first',status:'fixed',repair_requested:true,updated_at:'2026-10-06T12:00:01Z',message:'Old repair completed.'}});
    }
    return route.fulfill({json:{incident_id:'incident-first',status:'needs_review',updated_at:'2026-10-06T12:00:00Z',message:'Report saved.'}});
  });
  await page.getByRole('button',{name:'Report this failure',exact:true}).first().click();await page.locator('#save-incident').click();
  await page.locator('#incident-result').getByRole('button',{name:'Attempt repair',exact:true}).click();await expect.poll(()=>entered).toBe(true);
  await page.locator('#close-incident').click();await page.getByRole('button',{name:'Report this failure',exact:true}).nth(1).click();
  release();await expect(page.locator('#incident-result')).toBeEmpty();await expect(page.locator('#save-incident')).toBeEnabled();
});
