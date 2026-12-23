'use strict';
// Deployed task wrappers with an isolated DOM and synthetic transport.
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const read=name=>fs.readFileSync(path.join(__dirname,'../site',name),'utf8');
const scripts=['security.js','app.js','media-app.js','priority-features-20261023-1.js','project-bilibili-draft.js'];
const html=read('index.html');
assert.match(html,/id="load-more-tasks"/);
assert.deepEqual([...html.matchAll(/<script\b[^>]*?\bsrc=["']([^?#"']+)/gi)].map(m=>m[1]).filter(f=>scripts.includes(f)),scripts);

function task(n,p='P'){
 return {id:p+'-'+n,project_id:p,title:n===200?'Needle':'Task '+n,kind:'translate',state:'submitted'};
}
const range=(n,start=0,p)=>Array.from({length:n},(_,i)=>task(start+i,p));
const page=(tasks=[task(200)],after='P-199',cursor=null)=>({
 tasks,after,task_cursor:cursor,project_id:'P',member_id:'reviewer',can_manage:false,can_review:true,owner:false
});
async function boot(env={}){
 const nodes=new Map();
 const node=()=>({
  open:false,hidden:false,disabled:false,value:'',dataset:{},innerHTML:'',textContent:'',
  insertAdjacentHTML(_,text){this.innerHTML+=text;},append(){},prepend(){},after(){},addEventListener(){},
  showModal(){this.open=true;},close(){this.open=false;this.onclose?.();},focus(){},select(){},
  querySelector:node,querySelectorAll:()=>[],classList:{toggle(){}},
  reset(){},remove(){},replaceChildren(){this.innerHTML='';}
 });
 const $=s=>{if(!nodes.has(s))nodes.set(s,node());return nodes.get(s);};
 const requests=[],approved=new Set();
 async function rpc(name,args){
  requests.push([name,args]);
  const p=args.p_project,id=args.p_task;
  const total=env.total||401;
  switch(name){
   case 'st_board':
    if(env.denyRefresh&&approved.size)throw Error('fixture board denied');
    return {
    me:{id:'reviewer',display_name:'R',owner:false},can_review:true,can_manage:false,
    projects:['P','Q'].map(id=>({id,title:id})),tasks:[...range(200,0,p),...range(200,total-200,p)],
    members:[],claims:[],points:[],contributions:[],revocations:[],
    tasks_have_more:true,task_total:total,review_total:total-approved.size,has_more:total-approved.size>400,
    ...(env.legacy?{}:{task_cursor:p+'-199'})
   };
   case 'st_board_page':return env.more?env.more(args):page();
   case 'st_task_work_context':
    if(env.deniedAfterReview&&approved.has(id))throw Error('fixture denied');
    return {task:{...task(Number(id.split('-')[1]),id[0]),...(approved.has(id)?{state:'approved'}:{})}};
   case 'st_task_detail':return {artifacts:[],reviews:[],deliveries:[{
    task_id:id,project_id:id[0],id:'delivery-'+id,submitted_by:'other',version_no:4,
    notes:'Notes '+id,source:'manual',content_text:'fixture'
   }]};
   case 'st_review':approved.add(args.p_delivery.slice('delivery-'.length));return 'ok';
   default:throw Error('Unexpected RPC '+name);
  }
 }
 const ctx=vm.createContext({
  crypto:require('node:crypto'),AbortController,clearTimeout,setTimeout,window:{addEventListener(){}},
  document:{body:node(),querySelector:$,getElementById:id=>$('#'+id),querySelectorAll:()=>[],createElement:node},
  MediaFiles:{config:()=>null},SubtitleFiles:{prepare:()=>({label:'download',notice:''})},
  FormData:class {get(name){return {decision:'approved',feedback:'ok',points:'1',work:'fixture'}[name];}},
  fetch:async(url,options)=>{
   const value=await rpc(url.split('/').pop(),JSON.parse(options.body));
   return {ok:true,text:async()=>JSON.stringify(value)};
  }
 });
 const run=code=>vm.runInContext(code,ctx,{timeout:2000});
 for(const file of scripts)vm.runInContext(read(file),ctx,{filename:file,timeout:2000});
 await run("token='fixture';expires=Date.now()+60000;project='P';load()");
 return {$,run,open:id=>ctx.openTask(id),more:()=>$('#load-more-tasks').onclick(),requests,
  review:()=>$('#review-form').onsubmit({preventDefault(){},currentTarget:$('#review-form')})};
}

test('no automatic page fetch, user-initiated 401st task obeys live filters and updated queue totals',async()=>{
 const next=Promise.withResolvers(),b=await boot({more:()=>next.promise});
 assert.deepEqual(b.requests.map(([name])=>name),['st_board']);
 assert.equal(b.$('#load-more-tasks').hidden,false);
 const pending=b.more();await b.more();
 assert.equal(b.requests.length,2);
 assert.equal(b.$('#load-more-tasks').disabled,true);
 assert.deepEqual(b.requests[1],['st_board_page',{p_project:'P',p_after:'P-199',p_pinned:range(200,201).map(t=>t.id)}]);
 b.$('#search').value='needle';b.$('#filter').value='submitted';b.$('#search').oninput();
 assert.doesNotMatch(b.$('#tasks').innerHTML,/Needle/);
 next.resolve(page());await pending;
 assert.match(b.$('#tasks').innerHTML,/Needle/);
 assert.doesNotMatch(b.$('#tasks').innerHTML,/Task 199/);
 assert.equal(b.$('#load-more-tasks').hidden,true);
 assert.match(b.$('#review-queue').innerHTML,/查看全部 401 项/);
 assert.equal(b.run('new Set(data.tasks.map(t=>t.id)).size'),401);
 await b.more();assert.equal(b.requests.length,2);
});

test('pinned IDs stay fixed after task context reorders the array and multiple pages',async()=>{
 const b=await boot({total:602,more:args=>args.p_after==='P-199'?
  page(range(200,200),'P-199','P-399'):page(range(2,400),'P-399')});
 await b.open('P-199');b.$('#close-task').onclick();
 await b.more();await b.more();
 const pages=b.requests.filter(([n])=>n==='st_board_page').map(([,a])=>a);
 assert.deepEqual(pages.map(p=>p.p_after),['P-199','P-399']);
 for(const args of pages)assert.deepEqual(args.p_pinned,range(200,402).map(t=>t.id));
 assert.equal(b.run('data.tasks.length'),602);
 assert.equal(b.run('new Set(data.tasks.map(t=>t.id)).size'),602);
 assert.match(b.$('#task-page-message').textContent,/全部/);
});

for(const action of ['logout()', "project='Q';load()", 'load()', "switchView('credits')", "openTask('P-2')"]){
 test('ignore a pending page after '+action,async()=>{
  const delayed=Promise.withResolvers(),b=await boot({more:()=>delayed.promise});
  const request=b.more();await b.run(action);
  delayed.resolve(page());await request;
  assert.ok(!b.run("data?.tasks.some(t=>t.id==='P-200')"));
  assert.doesNotMatch(b.$('#tasks').innerHTML,/Needle/);
  if(action.startsWith('openTask')){
   await b.review();
   assert.deepEqual(b.requests.filter(([n])=>n==='st_review').map(([,a])=>a.p_delivery),['delivery-P-2']);
  }
 });
}

test('mismatched actor, cursor, project, row, role or failed access cannot append or consume a page',async()=>{
 const env={},b=await boot(env);
 for(const mutation of [{member_id:'someone'}, {project_id:'Q'}, {after:'foreign'},
   {tasks:[task(200,'Q')]},{tasks:[{...task(200),deleted_at:'now'}]},{owner:true},{can_review:false},
   {tasks:[task(200),task(200)]},{task_cursor:'P-199'},null]){
  env.more=()=>{if(!mutation)throw Error('denied');return {...page(),...mutation};};
  await b.more();
  assert.equal(b.run('data.tasks.length'),400);
  assert.match(b.$('#task-page-message').textContent,/无法加载/);
 }
 env.more=()=>page();await b.more();
 assert.equal(b.run('data.tasks.length'),401);
});

test('an old 077 backend has no paging controls and keeps the bounded review warning',async()=>{
 const b=await boot({legacy:true});
 assert.equal(b.$('#task-pagination').hidden,true);
 assert.match(b.$('#review-queue').innerHTML,/待审核共 401 项，本页载入 400 项/);
 await b.more();assert.equal(b.requests.length,1);
});

for(const denied of ['','board','context']){
 test('refresh a reviewed task outside the first window, denied='+(denied||'none'),async()=>{
  const b=await boot({deniedAfterReview:denied==='context',denyRefresh:denied==='board'});
  await b.more();await b.open('P-200');
  assert.equal(b.$('#review-form').hidden,false);
  await b.review();
  assert.equal(b.$('#review-form').hidden,true);
  assert.equal(b.$('#task-dialog').open,!denied);
  if(denied){
   assert.match(b.$('#notice').textContent,/无法重新打开/);
   assert.equal(b.run('currentTask'),null);
  }else{
   assert.equal(b.run('currentTask.state'),'approved');
   assert.equal(b.$('#task-title').textContent,'Needle');
   b.$('#close-task').onclick();await b.more();
   assert.equal(b.run("data.tasks.filter(t=>t.id==='P-200').length"),1);
   assert.equal(b.run("data.tasks.find(t=>t.id==='P-200').state"),'approved');
  }
  await b.review();
  assert.deepEqual(b.requests.filter(([n])=>n==='st_review').map(([,a])=>a.p_delivery),['delivery-P-200']);
 });
}
