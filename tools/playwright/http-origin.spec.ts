import { expect, Page, test } from '@playwright/test';
import { createHash } from 'node:crypto';

const hash = (content: string) => createHash('sha256').update(content, 'utf8').digest('hex');

async function httpRoom(page: Page, failFirst = false, failFirstDelete = false) {
  const session: any = {id:'http-session',title:'New conversation',model:'primary',messages:[],revision:0,message_count:0};
  let created = false, chats = 0, deletes = 0;
  let draft: any = null;
  const requests: any[] = [], generations: any[] = [];
  const draftHashes: string[] = [];
  await page.route('**/*', async route => {
    const req = route.request();
    if(req.resourceType()==='document') return route.continue();
    const url=new URL(req.url()), path=url.pathname, method=req.method();
    const posted=method==='GET'?{}:JSON.parse(req.postData()||'{}');
    let status=200, body: any={};
    if(path==='/v1/workspaces') body={default_workspace_id:'http',workspaces:[{id:'http',name:'HTTP fixture',default_project_id:'default'}]};
    else if(path==='/v1/projects') body={workspace_id:'http',default_project_id:'default',projects:[{id:'default',name:'HTTP fixture',context_id:'test',workspace_id:'http'}]};
    else if(path==='/v1/project') body={version:1,project_brief:'',collaborator_stance:'',voice_style_guidance:'',has_guidance:false};
    else if(path==='/v1/generation/settings') body={available:true,enabled:true,version:0,policy_semantics:'generation-enabled/v1',fallback_model:null,status:'ready'};
    else if(path==='/v1/models') body={default_model:'primary',data:[{id:'primary',label:'Primary',available:true}]};
    else if(path==='/v1/backends') body={connected:true};
    else if(path==='/v1/system') body={maintenance:{active:false},deployment:{version:'test',build_sha:'test'}};
    else if(path==='/sessions/'&&method==='POST') {created=true;body=session;}
    else if(path==='/sessions/') body={sessions:created?[{...session,messages:undefined}]:[]};
    else if(path.startsWith('/sessions/')) {if(method==='PATCH') Object.assign(session,posted);body=session;}
    else if(path==='/v1/prompt-drafts'&&method==='POST') {draft={id:'http-draft',capability:'http-cap',project_id:'default',content:'',revision:0,state:'editing'};body=draft;}
    else if(path.startsWith('/v1/prompt-drafts/')) {
      if(!draft) {status=404;body={detail:'not found'};}
      else if(path.endsWith('/submit')) {
        expect(posted.content_hash).toBe(hash(draft.content));draftHashes.push(posted.content_hash);
        draft={...draft,state:'submitted',revision:draft.revision+1,session_id:posted.session_id,client_request_id:posted.client_request_id};body=draft;
      } else if(method==='PUT') {draft={...draft,content:posted.content,revision:draft.revision+1};body=draft;}
      else if(method==='DELETE') {
        expect(posted.content_hash).toBe(hash(draft.content));draftHashes.push(posted.content_hash);deletes++;
        if(failFirstDelete&&deletes===1) {status=503;body={detail:'Synthetic cleanup unavailable'};}
        else {draft=null;body={deleted:true};}
      } else body=draft;
    } else if(path==='/v1/chat/completions') {
      chats++;requests.push(posted);
      if(failFirst&&chats===1) return route.abort('connectionreset');
      const content=posted.messages.at(-1).content;
      const pair=[{id:`u-${chats}`,role:'user',content},{id:`a-${chats}`,role:'assistant',content:`HTTP fixture answer ${chats}`}];
      session.messages.push(...pair);session.revision++;session.message_count=session.messages.length;
      body={outcome:'authored',request_id:`generation-${chats}`,client_request_id:posted.client_request_id,committed_messages:pair};
      generations.push(body);
    } else if(path==='/v1/generations') body={generations:generations.filter(g=>!url.searchParams.get('client_request_id')||g.client_request_id===url.searchParams.get('client_request_id'))};
    else if(path.includes('/compile')) body={node_count:0,word_count:0,missing_artifact_ids:[]};
    else if(path==='/v1/manuscript') body={nodes:[]};
    else if(path.includes('/story/characters')) body={characters:[]};
    else if(path.includes('/story/world-rules')) body={rules:[]};
    else if(path.includes('/story/forbidden')) body={forbidden:[]};
    else if(path==='/v1/entities') body={entities:[]};
    else if(path.includes('/story/captures')) body={captures:[]};
    else if(path==='/v1/artifacts') body={artifacts:[]};
    else if(path==='/v1/project/snapshots') body={snapshots:[]};
    else if(path==='/v1/governed-chat/pending') body={pending:null};
    else if(path==='/v1/markdown') body={html:posted.content||''};
    await route.fulfill({status,contentType:'application/json',body:JSON.stringify(body)});
  });
  return {session,requests,draftHashes,draft:()=>draft,chats:()=>chats,deletes:()=>deletes};
}

async function omitSecureCrypto(page: Page) {
  await page.addInitScript(() => {
    Object.defineProperty(Crypto.prototype,'randomUUID',{value:undefined,configurable:true});
    Object.defineProperty(Crypto.prototype,'subtle',{get:()=>undefined,configurable:true});
  });
}

test('ordinary non-loopback HTTP origin submits, hashes draft, reloads and continues',async ({page,baseURL})=>{
  const port=new URL(baseURL!).port;
    const room=await httpRoom(page);
    // Serve the real local HTML at an ordinary HTTP origin in both engines.
    // Routing the document avoids Chromium-only DNS launch switches; the
    // browser still decides secure-context status for marginalia-http.test.
    await page.route(`http://marginalia-http.test:${port}/`, async route => {
      await route.fulfill({response: await page.request.get(baseURL!)});
    });
    await page.goto(`http://marginalia-http.test:${port}/`);
    expect(await page.evaluate(()=>({secure:isSecureContext,uuid:typeof crypto.randomUUID,subtle:typeof crypto.subtle}))).toEqual({secure:false,uuid:'undefined',subtle:'undefined'});
    const content='Plain HTTP draft: café, 雪, 😀,\nsecond line';
    await page.locator('#prompt').fill(content);await page.locator('#send').click();
    await expect(page.getByText('HTTP fixture answer 1',{exact:true})).toBeVisible();
    await expect(page.locator('#prompt')).toHaveValue('');
    expect(room.requests[0].client_request_id).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    expect(room.draftHashes).toEqual([hash(content),hash(content)]);
    expect(room.draft()).toBeNull();
    await page.reload();await page.locator('button.session',{hasText:room.session.title}).click();
    await expect(page.getByText('HTTP fixture answer 1',{exact:true})).toBeVisible();
    await page.locator('#prompt').fill('One independent continuation');await page.locator('#send').click();
    await expect(page.getByText('HTTP fixture answer 2',{exact:true})).toBeVisible();
    expect(room.session.messages).toHaveLength(4);
    expect(room.requests[1].client_request_id).not.toBe(room.requests[0].client_request_id);
});

test('SHA256 fallback matches Node on Unicode, padding boundaries and maximum-size draft',async ({page})=>{
  await omitSecureCrypto(page);await httpRoom(page);await page.goto('/');
  const vectors=['','abc','café\n雪😀',...'a'.repeat(5).split('').map((_,i)=>'x'.repeat([55,56,63,64,65][i])),'abc'.repeat(400),'😀'.repeat(20_000)];
  for(const content of vectors) {
    const actual=await page.evaluate(async content=>(window as any).promptDraftHash(content),content);
    expect(actual).toBe(hash(content));
  }
});

test('lost acknowledgement retry retains delivery UUID and authored cleanup survives reload',async ({page})=>{
  await omitSecureCrypto(page);const room=await httpRoom(page,true);await page.goto('/');
  const input='Retain retry delivery identity';
  await page.locator('#prompt').fill(input);await page.locator('#send').click();
  await expect(page.locator('#send')).toBeEnabled();
  await expect(page.getByText('Delivery not yet confirmed',{exact:true})).toBeVisible();
  await expect(page.locator('#prompt')).toHaveValue(input);
  // A submitted server draft reopens its session during page initialization.
  await page.reload();
  await expect(page.locator('#prompt')).toHaveValue(input);
  await page.locator('button.session',{hasText:'New conversation'}).click();
  await expect(page.locator('#prompt')).toHaveValue(input);
  await page.locator('#send').click();await expect(page.getByText('HTTP fixture answer 2',{exact:true})).toBeVisible();
  expect(room.requests).toHaveLength(2);
  expect(room.requests[1].client_request_id).toBe(room.requests[0].client_request_id);
  expect(room.session.messages).toHaveLength(2);
});

test('authored acknowledgement cleanup hashes and retries after reload without duplicate chat',async ({page})=>{
  await omitSecureCrypto(page);const room=await httpRoom(page,false,true);await page.goto('/');
  await page.locator('#prompt').fill('Retain authored draft until cleanup');await page.locator('#send').click();
  await expect(page.getByText('The passage was saved; its prompt draft is retained until acknowledgement succeeds.',{exact:true})).toBeVisible();
  await expect(page.locator('#prompt')).toHaveValue('Retain authored draft until cleanup');
  await page.reload();
  await expect.poll(()=>room.deletes()).toBe(2);
  await expect(page.locator('#prompt')).toHaveValue('');
  expect(room.chats()).toBe(1);expect(room.deletes()).toBe(2);expect(room.session.messages).toHaveLength(2);
});

test('UUID fallback uses Web Crypto and storage denial does not invent durability',async ({page})=>{
  await omitSecureCrypto(page);await httpRoom(page);await page.goto('/');
  const result=await page.evaluate(()=>{
    const win=window as any;
    const nativeSet=Storage.prototype.setItem;
    Object.defineProperty(Storage.prototype,'setItem',{value(){throw new DOMException('Storage denied','SecurityError');},configurable:true});
    let id;
    try {id=win.durableClientRequestId('Storage denial fixture');} finally {Object.defineProperty(Storage.prototype,'setItem',{value:nativeSet,configurable:true});}
    return {id,persisted:localStorage.getItem(win.durableRequestKey())};
  });
  expect(result.id).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  expect(result.persisted).toBeNull();
  await expect(page.evaluate(()=>{
    Object.defineProperty(Crypto.prototype,'getRandomValues',{value:undefined,configurable:true});
    Math.random=()=>{throw new Error('Must never use Math.random');};
    return (window as any).browserRandomUUID();
  })).rejects.toThrow('This browser cannot create a request identity');
});
