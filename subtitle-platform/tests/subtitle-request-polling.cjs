'use strict';
// Complete in-memory request panel. RPCs, time, upload and clipboard are owned fakes.
const test=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../site/subtitle-requests.allowlists.js'),'utf8');
const key='00000000-0000-4000-8000-000000000001';
const sample=(state='pending',title='application')=>({
 id:key,state,stream_title:title,timestamp_label:'Example',created_at:'2026-10-23T00:00:00Z',
 declared_seconds:60,byte_size:3,file_name:'example.mp4',submitter:'Synthetic'
});
function boot({query='',rpc,upload}={}){
 const nodes=new Map(),handlers={},calls=[],timers=[],buttons=new Map();
 let clock=100000000,abort=new AbortController();
 function node(){
  return {innerHTML:'',textContent:'',value:'',open:false,hidden:false,disabled:false,files:[],listeners:{},
   querySelector(){return this.button??=node();},querySelectorAll(){return [];},before(){},append(){},replaceChildren(){this.innerHTML='';},
   addEventListener(name,fn){this.listeners[name]=fn;},close(){this.open=false;},showModal(){this.open=true;},reset(){}};
 }
 const $=id=>{if(!nodes.has(id))nodes.set(id,node());return nodes.get(id);};
 const context=vm.createContext({
  $,URLSearchParams,URL,AbortController,AbortSignal,location:{search:query},
  data:{me:{id:'mock',owner:true}},view:'board',Date:class extends Date{static now(){return clock;}},
  document:{visibilityState:'visible',createElement:node,body:node(),addEventListener(n,fn){handlers[n]=fn;},querySelectorAll(s){return buttons.get(s)||[];}},
  SessionFence:{capture(){const signal=abort.signal;return {signal,check(){if(signal.aborted)throw Error('ended');}};}},
  setInterval(fn,ms){timers.push({fn,ms});},
  load:async()=>{},logout(){abort.abort();abort=new AbortController();context.data=null;},
  run:fn=>fn(),esc:x=>String(x??''),empty:x=>x,CloudJobTools:{requestHint:()=> 'legacy manual instructions'},
  cloudStates:{},MediaFiles:{mime:()=> 'video/mp4',bytes:String,hash:async()=> 'synthetic',objectPath:s=>s},
  navigator:{clipboard:{writeText:async text=>{context.copied=text;}}},
  SubtitleRequestTools:{notification:packet=>packet.instruction?'contains manual instruction':'summary'},
  BASE:'https://example.invalid',token:'test-only',
  request:async()=>({signedURL:'/mock'}),fetch:async(url,opts)=>upload(url,opts),
  rpc:async(name,args)=>{
   calls.push({name,args});
   if(rpc)return rpc(name,args);
   return name==='st_source_retention_status'?[]:{requests:[sample()]};
  }
 });
 vm.runInContext(source,context,{filename:'subtitle-requests.allowlists.js'});
 const run=s=>vm.runInContext(s,context),panel=run('requestPanel');
 assert.equal(timers.length,1);assert.equal(timers[0].ms,30000);
 return {context,run,$,panel,calls,buttons,
  toggle(open){panel.open=open;return panel.listeners.toggle();},
  tick(ms=30000){clock+=ms;return timers[0].fn();},
  visibility(active){context.document.visibilityState=active?'visible':'hidden';return handlers.visibilitychange();},
  manual:()=>$('#subtitle-request-refresh').onclick(),
  list:()=>$('#subtitle-request-list').innerHTML,
  status:()=>$('#subtitle-request-sync').textContent};
}
const turn=()=>new Promise(resolve=>setImmediate(resolve));

test('closed panel never reads on board load or idle timers; opening a pending list starts one pair',async()=>{
 const b=boot();
 await b.context.load();await b.tick();await b.tick();
 assert.equal(b.calls.length,0);
 await b.toggle(true);await b.context.load();await b.tick(1000);
 assert.deepEqual(b.calls.map(x=>x.name),['st_subtitle_requests_view','st_source_retention_status']);
 await b.tick();assert.equal(b.calls.length,4);
 await b.toggle(false);await b.tick();await b.context.load();
 assert.equal(b.calls.length,4);
 await b.toggle(true);assert.equal(b.calls.length,6);
 assert.match(b.status(),/上次更新/);
});

test('no automatic reads in background tabs, other views, or during approvals and deletes',async()=>{
 const b=boot();await b.toggle(true);await b.visibility(false);await b.tick();
 b.context.view='credits';await b.visibility(true);await b.tick();await b.context.load();
 b.context.view='board';b.run('requestDialog.open=true');await b.tick();
 b.run('requestDialog.open=false;requestDeleteDialog.open=true');await b.tick();
 assert.equal(b.calls.length,2);b.run('requestDeleteDialog.open=false');
 await b.tick();assert.equal(b.calls.length,4);
});

test('idle settled lists stop polling; manual refresh is immediate',async()=>{
 const b=boot({rpc:async()=>({requests:[]})});
 await b.toggle(true);await b.tick();await b.tick();
 assert.equal(b.calls.length,1);
 await b.manual();await b.manual();
 assert.equal(b.calls.length,3);
});

test('a request deep link still opens its scope; showing all deliberately discards the filter',async()=>{
 const b=boot({query:'?request='+key});
 assert.equal(b.panel.open,true);await b.context.load();assert.equal(b.calls[0].args.p_request,key);
 await b.$('#subtitle-request-all').onclick();assert.equal(b.calls[2].args.p_request,null);
});

test('manual, timer and board loads share a single read including the retention lookup',async()=>{
 const response=Promise.withResolvers(),retention=Promise.withResolvers();
 const b=boot({rpc:name=>name==='st_source_retention_status'?retention.promise:response.promise});
 const first=b.toggle(true),again=b.manual();await b.tick(65000);
 assert.equal(b.calls.length,1);assert.match(b.status(),/正在等待/);
 response.resolve({requests:[sample()]});await turn();
 const third=b.manual();await b.tick();await b.context.load();assert.equal(b.calls.length,2);
 retention.resolve([]);await Promise.all([first,again,third]);assert.match(b.list(),/application/);
});

test('a filter change queues a fresh read and drops the previous response before signing any retention request',async()=>{
 const first=Promise.withResolvers();
 const b=boot({rpc:name=>name==='st_subtitle_requests_view'?first.promise:{requests:[]}});
 const old=b.toggle(true),fresh=b.$('#subtitle-request-deleted').onclick();
 assert.equal(b.calls.length,1);
 first.resolve({requests:[sample('pending','old item')]});await Promise.all([old,fresh]);
 assert.deepEqual(b.calls.map(x=>x.name),['st_subtitle_requests_view','st_subtitle_requests_trash']);
 assert.doesNotMatch(b.list(),/old item/);
});

test('closing a pending automatic read skips its follow-up; switching identities never renders prior data',async()=>{
 const first=Promise.withResolvers(),second=Promise.withResolvers();
 let n=0;
 const b=boot({rpc:()=>++n===1?first.promise:second.promise});
 const old=b.toggle(true);await b.toggle(false);first.resolve({requests:[sample()]});await old;
 assert.equal(b.calls.length,1);assert.equal(b.list(),'');
 const login=b.toggle(true);b.context.logout();b.context.data={me:{id:'new-user'}};
 second.resolve({requests:[sample()]});await login;
 assert.equal(b.calls.length,2);assert.equal(b.list(),'');assert.equal(b.status(),'');assert.equal(b.panel.open,false);
});

test('failed reads display sanitized freshness, wait 1/2/4 minutes, then pause until manual success',async()=>{
 let fail=true;
 const b=boot({rpc:async name=>{
  if(fail)throw Error('private transport detail');
  return name==='st_source_retention_status'?[]:{requests:[sample()]};
 }});
 await b.toggle(true);
 for(const [index,minutes] of [1,2,4].entries()){
  assert.match(b.status(),new RegExp(minutes+' 分钟'));
  assert.doesNotMatch(b.status(),/private/);
  await b.tick(minutes*60000-1);await b.context.load();await b.toggle(false);await b.toggle(true);
  assert.equal(b.calls.length,index+1);await b.tick(1);
 }
 assert.equal(b.calls.length,4);assert.match(b.status(),/已暂停/);
 await b.tick(3600000);assert.equal(b.calls.length,4);
 fail=false;await b.manual();assert.match(b.status(),/上次更新/);assert.doesNotMatch(b.status(),/已暂停/);
 assert.equal(b.calls.length,6);await b.tick();assert.equal(b.calls.length,8);
});

test('retention failure does not replace the last coherent list and allows refresh during backoff',async()=>{
 let fail=false;
 const b=boot({rpc:name=>{
  if(name==='st_source_retention_status'){if(fail)throw Error('timeout');return [];}
  return {requests:[sample('pending',fail?'partial':'confirmed')]};
 }});
 await b.toggle(true);fail=true;await b.tick();
 assert.match(b.status(),/上次更新.*刷新失败/);assert.match(b.list(),/confirmed/);assert.doesNotMatch(b.list(),/partial/);
 fail=false;await b.manual();assert.equal(b.calls.length,6);assert.doesNotMatch(b.status(),/刷新失败/);
});

test('collapse does not abort a real form submission or stop its local progress',async()=>{
 const transfer=Promise.withResolvers(),started=Promise.withResolvers();
 const b=boot({rpc:name=>{
  if(name==='st_subtitle_request_prepare')return {part_count:1,request_id:key,chunk_size:32,object_prefix:'mock'};
  if(name==='st_subtitle_request_submit')return {};
  if(name==='st_source_retention_status')return [];
  return {requests:[sample()]};
 },upload:async(_url,{signal})=>{started.resolve(signal);return transfer.promise;}});
 await b.toggle(true);
 b.run('subtitleVideoDuration=async()=>60');
 b.$('#subtitle-request-file').files=[new Blob(['abc'])];
 const form=b.$('#subtitle-request-form');
 const result=form.onsubmit({preventDefault(){},currentTarget:form});
 const signal=await started.promise;await b.tick();await b.toggle(false);await b.tick();
 assert.equal(signal.aborted,false);assert.equal(b.calls.length,3);
 assert.match(b.$('#subtitle-request-upload-status').textContent,/上传视频 1/);
 transfer.resolve({ok:true});await result;
 assert.match(b.$('#subtitle-request-upload-status').textContent,/已登记/);
 assert.equal(b.calls.length,4);assert.equal(b.calls[3].name,'st_subtitle_request_submit');
 await b.toggle(true);assert.equal(b.calls.length,6);
});

test('a queued application no longer instructs members to submit a second job',async()=>{
 const b=boot({rpc:name=>{
  if(name==='st_source_retention_status')return [];
  if(name==='st_subtitle_request_packet')return {instruction:'old instruction'};
  return {requests:[{...sample('approved'),job_id:'synthetic',job_state:'queued',source_expires_at:'2027-01-01'}]};
 }});
 const button={dataset:{requestPacket:key}};
 b.buttons.set('[data-request-packet]',[button]);
 await b.toggle(true);assert.match(b.list(),/服务器按计划领取/);
 assert.doesNotMatch(b.list(),/legacy manual instructions|手动在 API Worker/);
 assert.doesNotMatch(b.panel.innerHTML,/5 分钟/);assert.doesNotMatch(b.run('requestDialog.innerHTML'),/5 分钟/);
 await button.onclick();assert.equal(b.context.copied,'summary');
});

test('post-approval invalidation waits for the earlier snapshot and then fetches only the fresh result',async()=>{
 const old=Promise.withResolvers();let views=0;
 const b=boot({rpc:name=>{
  if(name==='st_source_retention_status')return [];
  return ++views===1?old.promise:{requests:[sample('approved','approved item')]};
 }});
 const active=b.toggle(true);
 b.run('invalidateRequestList()');
 const next=b.context.load();
 assert.equal(views,1);
 old.resolve({requests:[sample('pending','old item')]});
 await Promise.all([active,next]);
 assert.equal(views,2);
 assert.match(b.list(),/approved item/);
 assert.doesNotMatch(b.list(),/old item/);
 assert.equal(b.calls.filter(c=>c.name==='st_source_retention_status').length,1);
});

test('logout during a transfer aborts it and does not leak a late upload message',async()=>{
 const transfer=Promise.withResolvers(),started=Promise.withResolvers();
 const b=boot({rpc:name=>{
  if(name==='st_subtitle_request_prepare')return {part_count:1,request_id:key,chunk_size:32,object_prefix:'mock'};
  if(name==='st_source_retention_status')return [];
  return {requests:[]};
 },upload:(_url,{signal})=>{started.resolve(signal);return transfer.promise;}});
 await b.toggle(true);
 b.run('subtitleVideoDuration=async()=>60');
 b.$('#subtitle-request-file').files=[new Blob(['abc'])];
 const form=b.$('#subtitle-request-form');
 const pending=form.onsubmit({preventDefault(){},currentTarget:form});
 const signal=await started.promise;b.context.logout();
 assert.equal(signal.aborted,true);
 transfer.reject(Error('connection closed'));
 await pending;
 assert.equal(b.$('#subtitle-request-upload-status').textContent,'');
 assert.equal(b.calls.filter(x=>x.name==='st_subtitle_request_submit').length,0);
});

test('a pending request older than the automatic admission window never prompts a duplicate',()=>{
 const b=boot();
 b.context.r=sample();
 b.context.r.created_at=new Date(100000000-23*3600000).toISOString();
 assert.match(b.run('subtitleRequestHint(r)'),/23 小时/);
 assert.match(b.run('subtitleRequestHint(r)'),/不要重复提交/);
 b.context.r.source_cleaned_at='expired';
 assert.match(b.run('subtitleRequestHint(r)'),/保留期已满/);
});
