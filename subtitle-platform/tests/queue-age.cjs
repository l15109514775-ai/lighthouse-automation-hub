'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path');
const {readSitePage}=require('../worker/tests/site-page.cjs');
const page=readSitePage();
const tools=require(page.script('tools').file);
const now=Date.parse('2026-12-24T15:45:00Z');
const stamp=minutes=>new Date(now-minutes*60000).toISOString();
const q={state:'queued',updated_at:stamp(70),source_expires_at:stamp(-700)};
test('legacy manual path and scheduled worker explicitly differ',()=>{
 assert.equal(tools.job(q,now).label,'待人工启动');
 const info=tools.job(q,now,'scheduled');
 assert.equal(info.label,'排队等待领取');
 assert.equal(info.who,'服务器');
 assert.doesNotMatch(info.next,/复制|新建任务|发送一次/);
 assert.match(info.next,/1 小时 10 分钟/);
 assert.match(fs.readFileSync(page.script('workers').file,'utf8'),/CloudJobTools.job\(j,Date.now\(\),'scheduled'\)/);
});
test('expired links take precedence over estimated pickup',()=>{
 const info=tools.job({...q,source_expires_at:stamp(0)},now,'scheduled');
 assert.equal(info.who,'组长');assert.match(info.next,/已过期/);assert.doesNotMatch(info.next,/自动领取/);
 assert.match(tools.job({...q,source_expires_at:stamp(-15)},now,'scheduled').next,/4 小时内/);
});
test('Beijing midnight, scoped queue ages and oldest unresolved',()=>{
 const info=tools.queueNote([q,{...q,updated_at:stamp(2)},{state:'waiting_reconciliation',updated_at:stamp(31)},
  {state:'waiting_reconciliation',updated_at:stamp(180)},{state:'succeeded',updated_at:stamp(200)}],'subtitle',now);
 for(const item of ['当前列表','排队 2 项','1 小时 10 分钟','待核对 2 项','3 小时前','12-25 00:00:10'])assert.ok(info.includes(item));
 const dynamic=tools.queueNote([{state:'queued',created_at:stamp(41)}],'dynamic',now);
 assert.match(dynamic,/41 分钟/);assert.match(dynamic,/12-25 00:00:00/);
});
test('do not reveal foreign work or synthesize ages when stamps are missing or invalid',()=>{
 assert.equal(tools.queueNote([],'draft',now),'');
 assert.equal(tools.queueNote([{state:'published',created_at:stamp(10)}],'dynamic',now),'');
 for(const updated_at of [null,undefined,'yesterday','2026-12-24T12:00:00',stamp(-2)]){
  const row={state:'needs_check',updated_at,title:'PRIVATE'};
  assert.equal(tools.queueNote([row],'draft',now),'当前列表 · 待核对 1 项。');
 }
});
