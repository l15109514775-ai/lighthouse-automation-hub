'use strict';
// Load the deployed task form and media wrapper. All network I/O is synthetic.
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const crypto=require('node:crypto');
const read=name=>fs.readFileSync(path.join(__dirname,'../site',name),'utf8');
const scripts=['sha256.min.js','security.js','app.js','media-files.js','media-app.js',
 'priority-features-20261023-1.js','project-bilibili-draft.js'];
const order=[...read('index.html').matchAll(/<script\b[^>]*?\bsrc=["']([^?#"']+)/gi)].map(m=>m[1]);
assert.deepEqual(order.filter(f=>scripts.includes(f)),scripts);

function fixture(){
 return {store:new Map(),versions:[],writes:[],prompts:[],actor:'author',supported:true,
  async send(args){
   let v=this.versions.find(d=>args.p_request&&d.request===args.p_request);
   if(!v){
    v={request:args.p_request,id:crypto.randomUUID(),task_id:args.p_task,project_id:'P',
     source:args.p_source,content_text:args.p_content,notes:args.p_notes,submitted_by:this.actor,
     version_no:this.versions.length+1};
    this.versions.unshift(v);
   }
   return v.id;
  }};
}

async function boot(env){
 const nodes=new Map();
 const node=()=>({open:false,hidden:false,disabled:false,value:'',dataset:{},innerHTML:'',textContent:'',
  append(){},prepend(){},after(){},addEventListener(){},focus(){},select(){},files:[],
  showModal(){this.open=true;},close(){this.open=false;this.onclose?.();},
  querySelector:node,querySelectorAll:()=>[],classList:{toggle(){}},
  reset(){},remove(){},replaceChildren(){this.innerHTML='';}
 });
 const $=s=>{if(!nodes.has(s))nodes.set(s,node());return nodes.get(s);};
 const fields={content:'Synthetic words 字幕',source:'manual',notes:'Synthetic notes',model:''};
 const task=id=>({id,project_id:'P',title:'Task '+id,kind:id==='M'?'clip':'translate',
   state:env.versions.some(d=>d.task_id===id)?'submitted':'claimed'});
 async function rpc(name,args){
  switch(name){
   case 'st_board':
    if(env.failRefresh)throw Error('board offline');
    return {me:{id:env.actor},projects:[{id:'P',title:'P'}],tasks:[],
     members:[],claims:[],points:[],contributions:[],revocations:[]};
   case 'st_task_work_context':return {task:task(args.p_task),claim:{member_id:env.actor,task_id:args.p_task}};
   case 'st_task_detail':return {artifacts:[],reviews:[],deliveries:env.versions.filter(d=>d.task_id===args.p_task),
    ...(env.supported?{submit_once:true}:{})};
   case 'st_submit_once':
   case 'st_submit':
    env.writes.push({name,args});
    return env.send(args);
   default:throw Error('Unexpected RPC '+name);
  }
 }
 const ctx=vm.createContext({
  crypto,AbortController,setTimeout,clearTimeout,addEventListener(){},
  document:{body:node(),querySelector:$,getElementById:id=>$('#'+id),querySelectorAll:()=>[],createElement:node},
  SubtitleFiles:{prepare:()=>({label:'download',notice:''})},
  FormData:class {get(name){return fields[name];}},
  confirm:message=>{env.prompts.push(message);return !!env.confirm;},
  sessionStorage:env.noStorage?undefined:{
   getItem:key=>env.store.get(key),setItem:(key,value)=>env.store.set(key,value),removeItem:key=>env.store.delete(key)
  },
  fetch:async(url,options)=>{
   const value=await rpc(url.split('/').pop(),JSON.parse(options.body));
   return {ok:true,text:async()=>JSON.stringify(value)};
  }
 });
 const run=code=>vm.runInContext(code,ctx,{timeout:1500});
 run('window=globalThis');
 for(const file of scripts)vm.runInContext(read(file),ctx,{filename:file,timeout:1500});
 await run("token='fixture';expires=Date.now()+60000;project='P';load()");
 const open=id=>ctx.openTask(id);
 await open('A');
 const submit=()=>$('#delivery-form').onsubmit({preventDefault(){},currentTarget:$('#delivery-form')});
 return {fields,open,submit,$,run};
}

test('lost acknowledgement, same-tab reload and explicit identical new version',async()=>{
 const env=fixture(),send=env.send;
 const b=await boot(env);
 env.send=async function(args){await send.call(this,args);throw Error('offline');};
 await b.submit();
 assert.match(b.$('#dialog-message').textContent,/复用请求编号/);
 assert.equal(env.versions.length,1);
 assert.equal(env.store.size,1);
 const [[key,id]]=env.store;
 assert.match(key,/^st_submit:[a-f0-9]{64}$/);
 assert.match(id,/^[0-9a-f-]{36}$/);
 env.send=send;
 const next=await boot(env);
 await next.submit();
 assert.deepEqual(env.writes[1],env.writes[0]);
 assert.equal(env.versions.length,1);
 assert.equal(env.store.size,0);
 assert.equal(env.prompts.length,0);
 await next.submit();
 assert.match(env.prompts[0],/V1/);
 assert.equal(env.writes.length,2);
 env.confirm=true;
 await next.submit();
 assert.notEqual(env.writes[2].args.p_request,id);
 assert.equal(env.versions.length,2);
 assert.ok(env.writes.every(w=>w.name==='st_submit_once'));
});

test('an empty response or unavailable session storage retains the in-memory request',async()=>{
 const env=fixture();env.noStorage=true;env.send=async()=>null;
 const b=await boot(env);
 await b.submit();await b.open('A');await b.submit();
 assert.deepEqual(env.writes[1],env.writes[0]);
 assert.equal(env.writes[0].name,'st_submit_once');
 assert.match(b.$('#dialog-message').textContent,/未返回交付编号/);
});

test('an unverified response never clears the retry ID',async()=>{
 const env=fixture(),b=await boot(env),send=env.send;
 env.send=async()=>'unexpected';
 await b.submit();
 assert.match(b.$('#dialog-message').textContent,/未返回交付编号/);
 env.send=async()=>crypto.randomUUID();
 await b.submit();
 assert.match(b.$('#dialog-message').textContent,/尚未找到对应交付/);
 env.send=send;await b.submit();
 assert.equal(new Set(env.writes.map(w=>w.args.p_request)).size,1);
 assert.equal(env.store.size,0);
});

test('a changed field, task or member cannot reuse another request ID',async()=>{
 const env=fixture();env.send=async()=>{throw Error('offline');};
 const b=await boot(env);
 await b.submit();b.fields.notes='a different note';await b.submit();
 b.fields.notes='Synthetic notes';await b.open('B');await b.submit();
 env.actor='another';
 const next=await boot(env);await next.submit();
 assert.equal(new Set(env.writes.map(w=>w.args.p_request)).size,4);
 env.actor='author';
 const original=await boot(env);await original.submit();
 assert.deepEqual(env.writes[4],env.writes[0]);
});

test('stale response and double-click cannot mutate or submit another task',async()=>{
 const env=fixture(),pending=Promise.withResolvers();
 env.send=()=>pending.promise;
 const b=await boot(env);
 const first=b.submit();await b.submit();
 assert.equal(env.writes.length,1);
 await b.open('B');
 pending.reject(Error('late failure'));await first;
 assert.equal(b.$('#task-title').textContent,'Task B');
 assert.equal(b.$('#dialog-message').textContent,'');
 assert.equal(b.$('#delivery-form .primary').disabled,false);
 b.$('#close-task').onclick();await b.submit();
 assert.equal(env.writes.length,1);
});

test('board refresh failure preserves the request until reconciliation',async()=>{
 const env=fixture(),b=await boot(env);
 env.failRefresh=true;await b.submit();
 assert.match(b.$('#dialog-message').textContent,/已保存，刷新失败/);
 env.failRefresh=false;
 const next=await boot(env);await next.submit();
 assert.deepEqual(env.writes[1],env.writes[0]);
 assert.equal(env.versions.length,1);
});

test('legacy database preserves five arguments, media bypasses text, rollback never downgrades a pending write',async()=>{
 const env=fixture();env.supported=false;
 const b=await boot(env);await b.submit();
 assert.deepEqual(env.writes,[{name:'st_submit',args:{
  p_task:'A',p_content:b.fields.content,p_source:'manual',p_notes:b.fields.notes,p_model:''
 }}]);
 await b.open('M');await b.submit();
 assert.equal(env.writes.length,1);
 env.supported=true;env.send=async()=>{throw Error('offline');};
 await b.open('B');await b.submit();
 assert.equal(env.writes[1].name,'st_submit_once');
 env.supported=false;await b.open('B');await b.submit();
 assert.match(b.$('#dialog-message').textContent,/暂勿重发/);
 assert.equal(env.writes.length,2);
});
