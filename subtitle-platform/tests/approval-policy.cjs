'use strict';
// Test the currently loaded panel without a DOM dependency or an external RPC.
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const assert=require('node:assert/strict'),test=require('node:test');
const root=path.join(__dirname,'../site');
const entry=fs.readFileSync(path.join(root,'index.html'),'utf8');
assert.match(entry,/src=["']subtitle-requests\.allowlists\.js(?:\?[^"']+)?["']/);
const asset=fs.readFileSync(path.join(root,'subtitle-requests.allowlists.js'),'utf8');
const panel=asset.slice(asset.indexOf('async function renderAutoPolicyPanel('));

function mount({seconds=2400,total=7200,deleted=false}={}){
 const value={limits:{enabled:true,daily_jobs:6,daily_seconds:total},
  members:[{member_id:'member',name:'fixture',daily_seconds:seconds,daily_jobs:2,enabled:true}],
  deleted:deleted?[{member_id:'member',name:'fixture',deleted_at:'2026-01-01T00:00:00Z'}]:[]};
 const calls=[],documents=[];
 const node=()=>({dataset:{},disabled:false,textContent:''});
 let html='',buttons,row,global,restore;
 const body={...node(),isConnected:true};
 const parse=(text,attr)=>{
  const match=text.match(new RegExp(attr+'="([^"]+)"'));
  return match?match[1]:null;
 };
 const number=(text,selector)=>{
  const part=(text.match(/<input [^>]+>/g)||[]).find(tag=>tag.includes(selector));
  return part?{value:parse(part,'value')}:null;
 };
 Object.defineProperty(body,'innerHTML',{set(v){
  html=v;buttons=[];
  const box=v.match(/<div class="toolbar"[\s\S]*?<\/button>/)[0];
  function btn(){const b=node();buttons.push(b);return b;}
  function fields(html){return {'.auto-seconds':number(html,'class="auto-seconds"'),'.auto-remainder':number(html,'class="auto-remainder"')};}
  const top=fields(box);
  global={querySelector:k=>top[k]};
  const items={'#auto-global-toolbar':global,'#auto-global-jobs':number(box,'id="auto-global-jobs"'),
   '#auto-global-enabled':{checked:true},'#auto-global-save':btn(),'#subtitle-auto-policy-message':node()};
  documents.push(items);
  const m=v.match(/<tr data-member="member">[\s\S]*?<\/tr>/);
  row=null;restore=null;
  if(m){
   const input={...fields(m[0]),'.auto-jobs':number(m[0],'class="auto-jobs"'),'.auto-enabled':{checked:true},
    '.auto-delete':btn(),'.auto-save':btn()};
   row={dataset:{member:'member'},querySelector:k=>input[k]};
  }
  if(v.includes('data-auto-restore="member"')){restore=btn();restore.dataset.autoRestore='member';}
 }});
 body.querySelector=k=>documents.at(-1)[k];
 body.querySelectorAll=k=>k==='tr[data-member]'?(row?[row]:[]):k==='[data-auto-restore]'?(restore?[restore]:[]):buttons;
 const signal={aborted:false};
 const context={document:{getElementById:()=>body,querySelector:()=>body},data:{me:{owner:true}},
  SessionFence:{capture:()=>({signal,check(){if(signal.aborted)throw Error('session ended');}})},esc:s=>s,
  confirm:()=>true,rpc:async(k,p)=>{
   calls.push([k,p]);
   if(k==='st_subtitle_auto_policy_list'){
    if(context.failRefresh)throw Error('offline');
    return value;
   }
   if(context.failWrite)throw Error('timeout');
   if(context.delay)await context.delay;
   if(k==='st_subtitle_auto_policy_set_deleted')value.deleted=p.p_deleted?[{member_id:'member',name:'fixture',deleted_at:'2026-01-01T00:00:00Z'}]:[];
   return {};
  }};
 vm.runInNewContext(panel,context);
 context.renderAutoPolicy(value);
 return {calls,context,body,signal,get row(){return row;},get global(){return global;},get restore(){return restore;},
  get html(){return html;},get message(){return body.querySelector('#subtitle-auto-policy-message').textContent;}};
}

test('minute fields round-trip 7200 and 2400 seconds and show feedback on the new panel',async()=>{
 const p=mount();
 assert.equal(p.global.querySelector('.auto-seconds').value,'120');
 assert.equal(p.row.querySelector('.auto-seconds').value,'40');
 const old=p.body.querySelector('#subtitle-auto-policy-message');
 await p.body.querySelector('#auto-global-save').onclick();
 assert.equal(p.calls[0][0],'st_subtitle_auto_limits_set');
 assert.equal(p.calls[0][1].p_daily_seconds,7200);
 assert.equal(p.message,'已保存。');
 assert.notEqual(p.body.querySelector('#subtitle-auto-policy-message'),old);
 await p.row.querySelector('.auto-save').onclick();
 assert.equal(p.calls[2][0],'st_subtitle_auto_policy_set');
 assert.equal(p.calls[2][1].p_daily_seconds,2400);
 assert.equal(p.message,'已保存。');
});

test('saving toggles retains nonintegral minutes, including one second',async()=>{
 const p=mount({seconds:1,total:7211});
 assert.equal(p.row.querySelector('.auto-seconds').value,'0');
 assert.equal(p.row.querySelector('.auto-remainder').value,'1');
 assert.equal(p.global.querySelector('.auto-remainder').value,'11');
 await p.row.querySelector('.auto-save').onclick();
 assert.equal(p.calls[0][1].p_daily_seconds,1);
 await p.body.querySelector('#auto-global-save').onclick();
 assert.equal(p.calls[2][1].p_daily_seconds,7211);
});

test('integer ranges and residual bounds are enforced before calling RPC',async()=>{
 const p=mount({seconds:61,total:7201});
 for(const text of ['','-2','1.5','1e1','120','121']){
  p.row.querySelector('.auto-seconds').value=text;
  await p.row.querySelector('.auto-save').onclick();
  assert.match(p.message,/分钟/);
 }
 p.global.querySelector('.auto-seconds').value='1440';
 await p.body.querySelector('#auto-global-save').onclick();
 p.global.querySelector('.auto-seconds').value='0';
 p.body.querySelector('#auto-global-jobs').value='51';
 await p.body.querySelector('#auto-global-save').onclick();
 assert.equal(p.calls.length,0);
 p.body.querySelector('#auto-global-jobs').value='0';
 p.global.querySelector('.auto-remainder').value='0';
 await p.body.querySelector('#auto-global-save').onclick();
 assert.equal(p.calls[0][1].p_daily_seconds,0);
});

test('cancel, revoke, restore and lost responses are distinct',async()=>{
 const p=mount();
 p.context.confirm=()=>false;
 await p.row.querySelector('.auto-delete').onclick();
 assert.equal(p.calls.length,0);
 p.context.confirm=()=>true;
 await p.row.querySelector('.auto-delete').onclick();
 assert.equal(p.row,null);
 assert.match(p.html,/恢复为停用/);
 await p.restore.onclick();
 assert.equal(p.calls[2][1].p_deleted,false);
 assert.match(p.message,/仍为停用/);
 p.context.failWrite=true;
 await p.row.querySelector('.auto-save').onclick();
 assert.match(p.message,/尚未确认/);
 p.context.failWrite=false;p.context.failRefresh=true;
 await p.row.querySelector('.auto-save').onclick();
 assert.match(p.message,/刷新失败/);
 assert.equal(p.body.dataset.loaded,undefined);
});

test('in-flight double click and ended session cannot update the replacement panel',async()=>{
 const p=mount();let release;
 p.context.delay=new Promise(resolve=>{release=resolve;});
 const save=p.row.querySelector('.auto-save').onclick;
 const first=save();
 await save();
 assert.equal(p.calls.length,1);
 p.signal.aborted=true;p.body.isConnected=false;
 release();await first;
 assert.equal(p.calls.length,1);
 p.context.data.me.owner=false;p.body.isConnected=true;
 await save();
 assert.equal(p.calls.length,1);
});
