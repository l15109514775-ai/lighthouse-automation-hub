'use strict';
// Only the real frontend adapter and synthetic page state. No upload or post.
const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../site/project-bilibili-draft.js'),'utf8');

async function review(state,bvid,switched=false){
 const created=[],dialog={open:true};
 const element=tag=>{
  const cache={};
  const el={tag,isConnected:true,children:[],elements:{title:{}},
   append(...a){this.children.push(...a);},after(){},remove(){this.isConnected=false;},
   querySelector(key){return key==='.review'?null:(cache[key]??=element(key));},
   replaceChildren(...a){this.children=a;}};
  created.push(el);return el;
 };
 const actions=element('actions');
 let active=true;
 const ctx=vm.createContext({
  document:{getElementById(){return null;},createElement:element},
  $:s=>s==='#task-dialog'?dialog:actions,
  data:{me:{id:'member'},claims:[{task_id:'ours',member_id:'member'}]},
  currentTask:{id:'ours',title:'task',kind:'publish',state:'claimed'},
  SessionFence:{capture:()=>({check(){}})},openTask:async()=>({active:()=>active}),
  run:fn=>fn(),
  rpc:async(name,body)=>{
   if(name==='st_draft_view')return {allowed:true,items:[{id:'one',title:'test',state:'saved'}]};
   assert.equal(name,'st_submission_review');assert.equal(body.p_id,'one');assert.equal(body.p_approve,undefined);
   if(switched)active=false;
   return {state,bvid};
  }
 });
 vm.runInContext(source,ctx);
 await ctx.openTask('ours');
 await created.find(n=>n.tag==='button').onclick();
 return created;
}
test('only a verified submission reference becomes a link, never a public status',async()=>{
 const nodes=await review('submitted','BV0123456789');
 const a=nodes.find(n=>n.tag==='a');
 assert.equal(a.href,'https://www.bilibili.com/video/BV0123456789');
 assert.equal(a.rel,'noopener noreferrer');
 assert.match(nodes.find(n=>n.className==='review').textContent,/以 B 站为准/);
});
test('missing, invalid, pending or stale results have no clickable links',async()=>{
 for(const p of [['submitted',null],['submitted','javascript:bad'],['unknown','BV0123456789'],['submitted','BV0123456789',true]]){
  const nodes=await review(...p);
  assert.ok(!nodes.find(n=>n.tag==='a'));
  if(p[2])assert.ok(!nodes.find(n=>n.className==='review'));
 }
});
