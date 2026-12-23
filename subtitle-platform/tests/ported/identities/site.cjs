const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict'),test=require('node:test');
const {readSitePage}=require('../../../worker/tests/site-page.cjs');
const page=readSitePage(),source=fs.readFileSync(page.script('workers').file,'utf8');
function boot(){
 const nodes=new Map(),buttons=new Map(),work=[];let epoch=0;
 const node=()=>({innerHTML:'',textContent:'',hidden:false,disabled:false,value:'',dataset:{},listeners:{},children:[],append(n){this.children.push(n)},prepend(){},replaceChildren(){this.innerHTML=''},querySelector:()=>node(),open:false,close(){this.open=false;this.listeners.close?.()},showModal(){this.open=true},reset(){},addEventListener(k,f){this.listeners[k]=f}});
 const $=s=>{if(!nodes.has(s))nodes.set(s,node());return nodes.get(s)};
 // getElementById must miss before the job trash is inserted, and find the
 // same nodes on the next render. The worker inserts it after the job list.
 $('#cloud-job-list').after=element=>{
  nodes.set('#'+element.id,element);
  for(const [,id] of element.innerHTML.matchAll(/\sid="([^"]+)"/g))nodes.set('#'+id,node());
 };
 const c={$,document:{querySelector:$,getElementById:id=>nodes.get('#'+id)??null,createElement:node,body:node(),visibilityState:'hidden',querySelectorAll:s=>buttons.get(s)||[]},navigator:{clipboard:{writeText:async v=>{c.copied=v}}},esc:s=>String(s??'').replace(/[<>&"']/g,x=>({'<':'&lt;','>':'&gt;','&':'&amp;','"':'&quot;',"'":'&#39;'}[x])),empty:s=>s,CloudJobTools:{},MediaFiles:{},CloudLaunch:{},setInterval(){},SessionFence:{capture(){const at=epoch;return {check(){if(at!==epoch)throw Error('session ended')}}}},run:fn=>{const p=Promise.resolve().then(fn);work.push(p);return p},rpc:async()=>({jobs:[],workers:[],deleted_workers:[]}),load:async()=>{},logout(){epoch++;c.data=null},data:{me:{owner:true,id:'owner'}}};
 vm.createContext(c);vm.runInContext(source,c);return {c,nodes,buttons,run:s=>vm.runInContext(s,c),settle:async()=>{while(work.length)await work.shift()}};
}
const revoked={id:'revoked-id',label:'旧备注 Cloud 60s',active:false},active={id:'active-id',label:'Current worker',active:true,available:true};
function set(b,workers=[revoked,active],deleted=[]){b.c.fixture={jobs:[],workers,deleted_workers:deleted};b.run('cloudState=fixture;renderCloud()');}
test('only revoked identities have delete button; all regular labels can be renamed',()=>{const b=boot();set(b);const html=b.nodes.get('#cloud-workers').innerHTML;assert(html.includes('data-delete-worker="revoked-id"'));assert(!html.includes('data-delete-worker="active-id"'));assert(html.includes('data-rename-worker="active-id"'));assert(html.includes('data-revoke-worker="active-id"'));});
test('deleted identities remain out of daily list and show recovery action',()=>{const b=boot();set(b,[active],[revoked]);assert(!b.nodes.get('#cloud-workers').innerHTML.includes('revoked-id'));assert(b.nodes.get('#cloud-deleted-workers').innerHTML.includes('data-restore-worker="revoked-id"'));assert.equal(b.nodes.get('#cloud-worker-trash-title').textContent,'已删除身份（1）');});
test('names are escaped in both lists and dialog uses plain text',()=>{const b=boot();const w={...revoked,label:'<img src=x onerror=bad>'};set(b,[w],[w]);for(const key of ['#cloud-workers','#cloud-deleted-workers']){const html=b.nodes.get(key).innerHTML;assert(!html.includes('<img'));assert(html.includes('&lt;img'));}b.run("openCloudWorkerAction('revoked-id','delete')");assert.equal(b.nodes.get('#cloud-worker-action-name').textContent,w.label+' · revoked-');});
test('delete opens recoverable confirmation; cancelling makes no RPC',async()=>{const b=boot();let count=0;b.c.rpc=async()=>{count++};set(b);b.run("openCloudWorkerAction('revoked-id','delete')");assert(b.nodes.get('#cloud-worker-action-description').textContent.includes('可随时恢复'));assert.equal(b.nodes.get('#cloud-worker-rename-value').required,false);b.nodes.get('#cloud-worker-action-cancel').onclick();assert.equal(b.run('cloudWorkerDialog.open'),false);assert.equal(count,0);});
test('active or nonowner cannot open delete action even through handler',()=>{const b=boot();set(b);b.run("openCloudWorkerAction('active-id','delete')");assert.equal(b.run('cloudWorkerDialog.open'),false);b.c.data.me.owner=false;b.run("openCloudWorkerAction('revoked-id','delete')");assert.equal(b.run('cloudWorkerDialog.open'),false);});
test('confirmed delete calls owner RPC once and refreshes updated lists',async()=>{const b=boot(),calls=[];set(b);b.c.rpc=async(n,a)=>{calls.push([n,a]);return n==='st_cloud_jobs_view'?{jobs:[],workers:[active],deleted_workers:[revoked]}:{}};b.run("openCloudWorkerAction('revoked-id','delete')");b.nodes.get('#cloud-worker-action-form').onsubmit({preventDefault(){}});b.nodes.get('#cloud-worker-action-form').onsubmit({preventDefault(){}});await b.settle();assert.equal(calls.filter(x=>x[0]==='st_cloud_worker_set_deleted').length,1);assert.deepEqual(JSON.parse(JSON.stringify(calls[0][1])),{p_worker:'revoked-id',p_deleted:true});assert(!b.nodes.get('#cloud-workers').innerHTML.includes('revoked-id'));});
test('restore explicitly preserves revoked state and does not call create or revoke',async()=>{const b=boot(),calls=[];set(b,[active],[revoked]);b.c.rpc=async(n,a)=>{calls.push([n,a]);return n==='st_cloud_jobs_view'?{jobs:[],workers:[revoked,active],deleted_workers:[]}:{};};b.run("openCloudWorkerAction('revoked-id','restore')");assert(b.nodes.get('#cloud-worker-action-description').textContent.includes('不会重新取得执行权限'));b.nodes.get('#cloud-worker-action-form').onsubmit({preventDefault(){}});await b.settle();assert.equal(calls[0][1].p_deleted,false);assert.equal(calls.length,2);});
test('rename trims label and never requests new credential or cloud changes',async()=>{const b=boot(),calls=[];set(b);b.c.rpc=async(n,a)=>{calls.push([n,a]);return n==='st_cloud_jobs_view'?{jobs:[],workers:[active],deleted_workers:[]}:{};};b.run("openCloudWorkerAction('active-id','rename')");b.nodes.get('#cloud-worker-rename-value').value='  字幕交付 · 20分钟环境  ';b.nodes.get('#cloud-worker-action-form').onsubmit({preventDefault(){}});await b.settle();assert.equal(calls[0][0],'st_cloud_worker_rename');assert.equal(calls[0][1].p_label,'字幕交付 · 20分钟环境');assert.equal(calls.length,2);});
test('new identity uses entered label and keeps one-time secret in password field',async()=>{const b=boot(),calls=[];b.c.rpc=async(n,a)=>{calls.push([n,a]);return n==='st_cloud_worker_create'?{id:'new',key:'synthetic-once'}:{jobs:[],workers:[],deleted_workers:[]}};b.c.$('#cloud-worker-label').value='Environment A';await b.nodes.get('#cloud-worker-create').onclick();assert.equal(calls[0][1].p_label,'Environment A');assert.equal(b.nodes.get('#cloud-new-key').value,'synthetic-once');assert(source.includes('id="cloud-new-key" type="password"'));});
test('logout clears dialog, one-time key, worker lists and pending responses',async()=>{const b=boot();let done;b.c.rpc=()=>new Promise(resolve=>done=resolve);set(b);b.run("openCloudWorkerAction('revoked-id','delete')");b.c.$('#cloud-new-key').value='synthetic';const pending=b.run('loadCloud()');b.c.logout();done({jobs:[],workers:[active],deleted_workers:[revoked]});await assert.rejects(()=>pending,/session ended/);assert.equal(b.run('cloudWorkerDialog.open'),false);assert.equal(b.nodes.get('#cloud-new-key').value,'');assert.equal(b.nodes.get('#cloud-deleted-workers').innerHTML,'');assert.equal(b.run('cloudState.workers.length'),0);});
test('newest cloud response wins; archived state never reappears from slow request',async()=>{const b=boot(),pending=[];b.c.rpc=()=>new Promise(resolve=>pending.push(resolve));const first=b.run('loadCloud()'),second=b.run('loadCloud()');pending[1]({jobs:[],workers:[active],deleted_workers:[revoked]});await second;pending[0]({jobs:[],workers:[active,revoked],deleted_workers:[]});await first;assert(!b.nodes.get('#cloud-workers').innerHTML.includes('revoked-id'));assert.equal(b.nodes.get('#cloud-worker-trash-title').textContent,'已删除身份（1）');});
test('environment naming is explicit and the page loads priority, request and password-reset features',()=>{
 assert(source.includes('名称相同不代表已经关联'));assert(source.includes('subtitle-delivery-20min-active'));assert(source.includes('SUBTITLE_PLATFORM_TOKEN'));assert(source.includes('时长以每次审批的额度为准'));
 page.script('priority');page.script('passwordReset');
 const b=boot();let panel;
 Object.assign(b.c,{URLSearchParams,location:{search:''},CloudJobTools:{requestHint:()=>''},MediaFiles:{bytes:()=>''}});
 b.c.$('#cloud-panel').before=element=>{panel=element};
 const {file}=page.script('requests');
 vm.runInContext(fs.readFileSync(file,'utf8'),b.c,{filename:file});
 assert.equal(panel.id,'subtitle-request-panel');
 b.c.fixture=[{id:'withdrawn',state:'withdrawn',can_delete:true,created_at:'2026-10-23'},
              {id:'trashed',state:'withdrawn',can_delete:true,deleted_at:'2026-10-24',created_at:'2026-10-23'}];
 b.run('subtitleRequests=fixture;renderSubtitleRequests()');
 const html=b.nodes.get('#subtitle-request-list').innerHTML;
 assert(html.includes('data-request-delete="withdrawn"'));assert(html.includes('data-request-restore="trashed"'));
});

test('folded, hidden, failed or busy cloud panel does not poll twice',async()=>{
 const b=boot();let calls=0,finish;
 b.c.rpc=()=>{calls++;return new Promise(resolve=>finish=resolve);};
 b.run("document.visibilityState='visible';cloudState.jobs=[{state:'queued'}]");
 await b.run("pollCloud()");assert.equal(calls,0);
 b.run("cloudPanel.open=true;document.visibilityState='hidden'");
 await b.run("pollCloud()");assert.equal(calls,0);
 b.run("document.visibilityState='visible'");
 const once=b.run("pollCloud()");
 await b.run("pollCloud()");assert.equal(calls,1);
 finish({jobs:[],workers:[]});await once;
 b.run("cloudState.jobs=[{state:'running'}]");
 b.c.rpc=async()=>{calls++;throw Error('private');};
 await b.run("pollCloud()");await b.run("pollCloud()");assert.equal(calls,2);
 assert(!b.nodes.get('#cloud-message').textContent.includes('private'));
 b.c.rpc=async()=>{calls++;return {jobs:[],workers:[]};};
 await b.run('loadCloud()');assert.equal(calls,3);assert.equal(b.run('cloudRetryAt'),0);
 assert(!b.run('cloudPanel.innerHTML').includes('5 分钟'));
});
