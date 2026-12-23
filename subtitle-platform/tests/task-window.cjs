'use strict';
// Evaluate complete checked-in scripts in browser order. All RPCs are synthetic.
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

const dir = path.join(__dirname, '../site');
const read = name => fs.readFileSync(path.join(dir, name), 'utf8');
const order = [...read('index.html').matchAll(/<script\b[^>]*?\bsrc=["']([^?#"']+)/gi)].map(m=>m[1]);
const scripts = ['security.js','app.js','media-app.js','priority-features-20261023-1.js','project-bilibili-draft.js'];
assert.deepEqual(order.filter(f=>scripts.includes(f)),scripts);

function deferred() {
 const {promise,resolve,reject}=Promise.withResolvers();
 return {promise,resolve,reject};
}
const next=()=>new Promise(resolve=>setImmediate(resolve));
const task=(id,project='P')=>({id,project_id:project,title:'Task '+id,kind:'translate',state:'submitted'});
const board=p=>({
 me:{id:'reviewer',display_name:'Reviewer'},can_review:true,can_manage:false,
 projects:['P','Q'].map(id=>({id,title:'Project '+id})),tasks:p?[task(p+'-task',p)]:[],
 members:[],claims:[],points:[],contributions:[],revocations:[]
});
const info=id=>({artifacts:[],reviews:[],deliveries:[{
 task_id:id,project_id:'P',id:'delivery-'+id,submitted_by:'someone',version_no:3,
 notes:'Notes '+id,source:'manual',content_text:'Text '+id
}]});

async function boot(overrides={}) {
 const elements=new Map();
 const node=()=>({
  open:false,hidden:false,disabled:false,value:'',dataset:{},innerHTML:'',textContent:'',listeners:{},children:[],
  insertAdjacentHTML(_,html){this.innerHTML+=html;},append(...parts){this.children.push(...parts);},prepend(){},after(){},addEventListener(k,fn){this.listeners[k]=fn;},
  showModal(){this.open=true;},close(){this.open=false;this.onclose?.();},focus(){},select(){},
  querySelector:()=>node(),querySelectorAll:()=>[],classList:{toggle(){}},
  reset(){},remove(){},replaceChildren(){this.children=[];this.innerHTML='';}
 });
 const $=s=>{if(!elements.has(s))elements.set(s,node());return elements.get(s);};
 const writes=[],requests=[];
 const mock=async(name,args)=>{
  requests.push([name,args]);
  if(name==='st_review')writes.push(args.p_delivery);
  if(overrides[name])return overrides[name](args);
  switch(name){
   case 'st_board':return board(args.p_project);
   case 'st_task_work_context':return {task:task(args.p_task),claim:null};
   case 'st_task_detail':return info(args.p_task);
   case 'st_review': return 'reviewed';
   case 'st_draft_view':return {allowed:false};
   default:throw Error('Unexpected RPC '+name);
  }
 };
 const ctx=vm.createContext({
  AbortController,crypto:require('node:crypto'),window:{addEventListener(){}},
  document:{body:node(),querySelector:$,getElementById:id=>$('#'+id),querySelectorAll:()=>[],createElement:node},
  MediaFiles:{config:()=>null}, SubtitleFiles:{prepare:()=>({label:'download',notice:''})},
  FormData:class {get(name){return ({decision:'approved',feedback:'ok',points:'10',work:'fixture'})[name]}},
  mock,clearTimeout,setTimeout
 });
 const evalJS=s=>vm.runInContext(s,ctx,{timeout:2000});
 for(const f of scripts) {
  // Keep the real app wrappers. Only the transport is substituted.
  vm.runInContext(read(f),ctx,{filename:f,timeout:2000});
  if(f==='app.js')evalJS('request=async(path,body)=>mock(path.split("/").pop(),body)');
 }
 await evalJS("token='session';project='P';load()");
 const open=id=>ctx.openTask(id);
 const review=()=>$('#review-form').onsubmit({preventDefault(){},currentTarget:$('#review-form')});
 return {ctx,$,open,review,evalJS,writes,requests};
}

test('a later project wins even when an older board response arrives last',async()=>{
 const b=await boot(),first=deferred(),second=deferred();
 b.ctx.mock=(_,args)=>args.p_project==='Q'?first.promise:second.promise;
 const q=b.evalJS("project='Q';load()");
 assert.equal(b.$('#review-queue').innerHTML,'');
 assert.equal(b.$('#tasks').innerHTML,'');
 const p=b.evalJS("project='P';load()");
 second.resolve(board('P'));await p;
 first.resolve(board('Q'));await q;
 assert.equal(b.evalJS('data.tasks[0].project_id'),'P');
 assert.equal(b.$('#project').value,'P');
 assert.match(b.$('#review-queue').innerHTML,/P-task/);
 assert.doesNotMatch(b.$('#review-queue').innerHTML,/Q-task/);
});

test('default project discovery cannot overwrite an explicit choice',async()=>{
 const b=await boot(),pending=deferred();
 b.ctx.mock=(_,args)=>args.p_project==='P'?pending.promise:board(args.p_project);
 const initial=b.evalJS("project=null;load()");
 await next();
 await b.evalJS("project='Q';load()");
 pending.resolve(board('P'));await initial;
 assert.equal(b.evalJS('project'),'Q');
 assert.match(b.$('#review-queue').innerHTML,/Q-task/);
});

for(const stage of ['context','detail'])for(const first of ['A','B']){
 test('task '+stage+' order '+first+' first only allows approval of B',async()=>{
  const pending={A:deferred(),B:deferred()};
  const name=stage==='detail'?'st_task_detail':'st_task_work_context';
  const b=await boot({[name]:args=>pending[args.p_task].promise});
  const a=b.open('A');await next();
  const recent=b.open('B');await next();
  const done={A:a,B:recent};
  for(const id of [first, first==='A'?'B':'A']){
   pending[id].resolve(stage==='detail'?info(id):{task:task(id)});
   await done[id];
   if(id==='A'&&first==='A')assert.equal(b.$('#review-form').hidden,true);
  }
  assert.equal(b.$('#task-title').textContent,'Task B');
  assert.match(b.$('#versions').innerHTML,/Notes B/);
  assert.doesNotMatch(b.$('#versions').innerHTML,/Notes A/);
  assert.equal(b.$('#review-form').hidden,false);
  assert.equal(b.$('#task-actions').children.length,1);
  await b.review();
  assert.deepEqual(b.writes,['delivery-B']);
 });
}

test('a pending context hides the old form and rejects stale review intent',async()=>{
 const delayed=deferred(),b=await boot({st_task_work_context:({p_task:id})=>id==='A'?{task:task(id)}:delayed.promise});
 await b.open('A');
 const load=b.open('B');
 assert.equal(b.$('#review-form').hidden,true);
 await b.review();assert.deepEqual(b.writes,[]);
 b.$('#close-task').onclick();
 delayed.resolve({task:task('B')});await load;
 assert.equal(b.$('#task-dialog').open,false);
 assert.deepEqual(b.writes,[]);
});

for(const action of ['logout()',"project='Q';load()","switchView('credits')"]){
 test('ignore delayed detail after '+action,async()=>{
  const delayed=deferred(),b=await boot({st_task_detail:()=>delayed.promise});
  const opening=b.open('A');await next();
  await b.evalJS(action);
  delayed.resolve(info('A'));await opening;
  assert.equal(b.$('#task-dialog').open,false);
  assert.equal(b.$('#review-form').hidden,true);
  await b.review();assert.deepEqual(b.writes,[]);
 });
}

test('closing a task or changing version disallows stale review',async()=>{
 const b=await boot();await b.open('A');
 b.evalJS('detail.deliveries[0].version_no++');
 await b.review();
 await b.open('B');b.$('#close-task').onclick();
 await b.review();assert.deepEqual(b.writes,[]);
});

test('invalid task or project in the detail cannot enable review',async()=>{
 for(const invalid of [{project_id:'Q'},{task_id:'A'}]){
  const detail=info('B');Object.assign(detail.deliveries[0],invalid);
  const b=await boot({st_task_detail:()=>detail});
  await assert.rejects(b.open('B'),/不一致/);
  await b.review();assert.deepEqual(b.writes,[]);
 }
});

test('missing delivery, self review and obsolete task status are blocked',async()=>{
 for(const mutation of ['empty','self','completed','privilege']){
  const detail=info('A'),t=task('A');
  if(mutation==='empty')detail.deliveries=[];
  if(mutation==='self')detail.deliveries[0].submitted_by='reviewer';
  if(mutation==='completed')t.state='approved';
  const b=await boot({st_task_detail:()=>detail,st_task_work_context:()=>({task:t})});
  if(mutation==='privilege')b.evalJS('data.can_review=false');
  await b.open('A');
  assert.equal(b.$('#review-form').hidden,true);
  await b.review();assert.deepEqual(b.writes,[]);
 }
});

test('repeated submit during an outstanding review sends only once, cannot reopen after close',async()=>{
 const result=deferred(),b=await boot({st_review:()=>result.promise});
 await b.open('A');
 const first=b.review();await b.review();
 assert.deepEqual(b.writes,['delivery-A']);
 b.$('#close-task').onclick();result.resolve('ok');await first;
 assert.equal(b.$('#task-dialog').open,false);
 assert.deepEqual(b.writes,['delivery-A']);
});

test('late approval acknowledgement cannot redirect another dialog',async()=>{
 const result=deferred(),b=await boot({st_review:()=>result.promise});
 await b.open('A');const done=b.review();
 b.$('#close-task').onclick();
 await b.open('B');result.resolve('ok');await done;
 assert.equal(b.$('#task-title').textContent,'Task B');
 assert.equal(b.$('#dialog-message').textContent,'');
 assert.deepEqual(b.writes,['delivery-A']);
});

test('a pending publication lookup cannot attach to another dialog',async()=>{
 const delayed=deferred(),b=await boot({
  st_task_work_context:({p_task:id})=>({task:{...task(id),kind:id==='A'?'publish':'translate'}}),
  st_draft_view:()=>delayed.promise
 });
 const publishing=b.open('A');await next();
 await b.open('B');delayed.resolve({allowed:true,items:[]});await publishing;
 assert.equal(b.$('#task-title').textContent,'Task B');
 assert.equal(b.$('#review-form').hidden,false);
});

test('large project uses server totals without claiming this page is complete',async()=>{
 const b=await boot();
 b.ctx.mock=()=>({...board('P'),tasks:Array.from({length:9},(_,i)=>task(String(i))),
   task_total:408,review_total:201,task_counts:{submitted:201},has_more:true,tasks_have_more:true});
 await b.evalJS("project='P';load()");
 assert.equal(Number(b.$('#review-count').textContent),201);
 assert.match(b.$('#review-queue').innerHTML,/共 201 项，本页载入 9 项/);
 assert.doesNotMatch(b.$('#review-queue').innerHTML,/查看全部|已清空/);
 assert.match(b.$('#project-heading').textContent,/共 408 项/);
});
