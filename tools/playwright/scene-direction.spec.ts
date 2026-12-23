import {expect, Page, test} from '@playwright/test';

const DIRECTION='She wants absolution without inviting questions. Neither of them says so.';

async function directionFixture(page:Page) {
  const calls:Array<{kind:string,body:any}>=[];
  const sessions:any={
    a:{id:'a',title:'The rite',model:'fixture',revision:0,messages:[{id:'au',role:'user',content:'Open the rite'},{id:'aa',role:'assistant',content:'The lamp was lit.'}]},
    b:{id:'b',title:'The harbour',model:'fixture',revision:4,scene_direction:'Play it plainly.',messages:[{id:'bu',role:'user',content:'Harbour prompt'},{id:'ba',role:'assistant',content:'Harbour passage'}]},
  };
  await page.route('**/*',async route=>{
    const request=route.request();if(request.resourceType()==='document')return route.continue();
    const url=new URL(request.url());const path=url.pathname;const posted=JSON.parse(request.postData()||'{}');let body:any={};
    if(path==='/v1/workspaces')body={default_workspace_id:'fixture',workspaces:[{id:'fixture',name:'Fixture',default_project_id:'default'}]};
    else if(path==='/v1/projects')body={default_project_id:'default',projects:[{id:'default',name:'Synthetic book',context_id:'fixture',workspace_id:'fixture'}]};
    else if(path==='/v1/models')body={default_model:'fixture',data:[{id:'fixture',label:'Fixture',available:true}]};
    else if(path==='/v1/generation/settings')body={available:true,enabled:true,version:0};
    else if(path==='/health/ready')body={status:'ready',generation_worker:{ready:true}};
    else if(path==='/v1/backends')body={connected:true};
    else if(path==='/v1/system')body={maintenance:{active:false},deployment:{version:'fixture',build_sha:'fixture'}};
    else if(path==='/sessions/')body={sessions:Object.values(sessions).map((s:any)=>({...s,messages:undefined}))};
    else if(path.endsWith('/direction')&&request.method()==='PUT') {
      const s=sessions[path.split('/')[2]];calls.push({kind:'direction',body:posted});
      if(posted.expected_revision!==s.revision)return route.fulfill({status:409,contentType:'application/json',body:JSON.stringify({detail:'Conversation changed. Reload it before trying again.'})});
      if(posted.scene_direction)s.scene_direction=posted.scene_direction;else delete s.scene_direction;
      if(posted.craft_note)s.craft_note=true;else delete s.craft_note;
      s.revision++;body=s;
    }
    else if(path.startsWith('/sessions/'))body=sessions[path.split('/').at(-1)!];
    else if(path==='/v1/chat/completions') {
      calls.push({kind:'chat',body:posted});const s=sessions[posted.session_id];
      const pair=[{id:'next-u',role:'user',content:posted.messages.at(-1).content},{id:'next-a',role:'assistant',content:'The scene continues.'}];
      s.messages.push(...pair);s.revision++;body={outcome:'authored',request_id:'fixture-generation',committed_messages:pair};
    }
    else if(path==='/v1/markdown')body={html:posted.content};
    else if(path==='/v1/governed-chat/pending')body={pending:null};
    else if(path==='/v1/artifacts')body={artifacts:[]};
    else if(path==='/v1/project')body={project_brief:'',collaborator_stance:'',voice_style_guidance:'',version:1};
    else if(path==='/v1/prompt-drafts')return route.fulfill({status:503,contentType:'application/json',body:JSON.stringify({detail:'Fixture uses local draft recovery'})});
    else if(path==='/v1/story/captures')body={captures:[],count:0};
    else if(path==='/v1/story/capture/scan')body={captures:[]};
    else if(path==='/v1/manuscript')body={nodes:[]};
    else if(path.includes('characters'))body={characters:[]};
    else if(path.includes('world-rules'))body={rules:[]};
    else if(path.includes('forbidden'))body={forbidden:[]};
    else if(path.includes('snapshots'))body={snapshots:[]};
    else if(path==='/v1/entities')body={entities:[]};
    await route.fulfill({status:200,contentType:'application/json',body:JSON.stringify(body)});
  });
  await page.goto('/');
  await page.getByRole('button',{name:'The rite',exact:true}).click();
  await expect(page.locator('#messages')).toContainText('The lamp was lit.');
  return {calls,sessions};
}

test('direction stays out of the way until the writer opens it, then saves against the observed revision',async({page})=>{
  const f=await directionFixture(page);
  const toggle=page.locator('#direction-toggle'),panel=page.locator('#direction-panel');
  await expect(toggle).toHaveText('Scene direction');
  await expect(panel).toBeHidden();
  await toggle.click();
  await expect(panel).toBeVisible();
  await expect(page.locator('#save-direction')).toBeDisabled();
  await page.locator('#scene-direction').fill(DIRECTION);
  await expect(page.locator('#direction-status')).toContainText('Not saved yet');
  await page.locator('#save-direction').click();
  await expect(toggle).toHaveText('Scene direction · on');
  await expect(page.locator('#direction-status')).toContainText('In use');
  expect(f.calls).toEqual([{kind:'direction',body:{expected_revision:0,scene_direction:DIRECTION,craft_note:false}}]);
  await expect(page.locator('#messages')).not.toContainText(DIRECTION);
});

test('direction typed but not saved is saved before the turn that follows it',async({page})=>{
  const f=await directionFixture(page);
  await page.locator('#direction-toggle').click();
  await page.locator('#scene-direction').fill(DIRECTION);
  await page.locator('#craft-note').check();
  await page.locator('#prompt').fill('Now her turn.');
  await page.locator('#prompt').press('Enter');
  await expect(page.locator('#messages')).toContainText('The scene continues.');
  expect(f.calls.map(call=>call.kind)).toEqual(['direction','chat']);
  expect(f.calls[0].body).toEqual({expected_revision:0,scene_direction:DIRECTION,craft_note:true});
  // The direction is conversation state on the server; the turn itself carries only the writer's words.
  expect(JSON.stringify(f.calls[1].body)).not.toContain(DIRECTION);
  expect(f.calls[1].body.messages.at(-1)).toEqual({role:'user',content:'Now her turn.'});
  await expect(page.locator('#direction-toggle')).toHaveText('Scene direction · on · implication');
});

test('the craft preference and the direction are set and cleared independently',async({page})=>{
  const f=await directionFixture(page);
  await page.locator('#direction-toggle').click();
  await page.locator('#craft-note').check();
  await page.locator('#save-direction').click();
  await expect(page.locator('#direction-toggle')).toHaveText('Scene direction · implication');
  expect(f.calls[0].body).toEqual({expected_revision:0,scene_direction:'',craft_note:true});
  await page.locator('#clear-direction').click();
  await expect(page.locator('#direction-toggle')).toHaveText('Scene direction');
  expect(f.calls[1].body).toEqual({expected_revision:1,scene_direction:'',craft_note:false});
  await expect(page.locator('#scene-direction')).toHaveValue('');
  await expect(page.locator('#craft-note')).not.toBeChecked();
});

test('each conversation shows its own direction and typed text does not follow the writer to another',async({page})=>{
  await directionFixture(page);
  await page.locator('#direction-toggle').click();
  await page.locator('#scene-direction').fill('Unsaved thought for the rite');
  await page.getByRole('button',{name:'The harbour',exact:true}).click();
  await expect(page.locator('#messages')).toContainText('Harbour passage');
  await expect(page.locator('#direction-toggle')).toHaveText('Scene direction · on');
  await expect(page.locator('#direction-panel')).toBeHidden();
  await page.locator('#direction-toggle').click();
  await expect(page.locator('#scene-direction')).toHaveValue('Play it plainly.');
  await page.getByRole('button',{name:'The rite',exact:true}).click();
  await expect(page.locator('#messages')).toContainText('The lamp was lit.');
  await expect(page.locator('#direction-toggle')).toHaveText('Scene direction');
  await page.locator('#direction-toggle').click();
  await expect(page.locator('#scene-direction')).toHaveValue('');
});

test('a second tab that changed the conversation first is reported and the conversation reloads',async({page})=>{
  const f=await directionFixture(page);
  f.sessions.a.revision=7;f.sessions.a.scene_direction='Set elsewhere.';
  await page.locator('#direction-toggle').click();
  await page.locator('#scene-direction').fill(DIRECTION);
  await page.locator('#save-direction').click();
  await expect(page.locator('#toast')).toContainText('Scene direction was not saved');
  await expect(page.locator('#direction-toggle')).toHaveText('Scene direction · on');
});
