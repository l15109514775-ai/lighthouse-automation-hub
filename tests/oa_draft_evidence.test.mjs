// Pure contract tests and owned temporary uploads only. No browser/session.
import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import os from 'node:os';
import fs from 'node:fs/promises';
import {createHash,randomUUID} from 'node:crypto';
import {bindsArchive, draftProof, freshEvidence, submitEvidence, verifyDraftProof, verifyOaSource}
 from '../adapters/oa_private_draft.mjs';

const id=randomUUID();
const bytes=Buffer.from('not a live video');
const spec={id,uid:'100002',filename:id+'.mp4',title:'owned',description:'owned description',
 source:'https://example.invalid/source',cover_hash:null,tags:['test'],
 sha256:createHash('sha256').update(bytes).digest('hex'),bytes:bytes.length};
const editor='https://member.bilibili.com/platform/upload/video/frame?type=draft&draftId=111';
const proof=draftProof(spec,editor,spec.filename);
const accept={http:200,code:0,bvid:'BV0123456789',bound:true};
async function folder(t){
 const dir=path.join(await fs.realpath(os.tmpdir()),id);
 await fs.mkdir(dir,{mode:0o700});
 t.after(async()=>{for(const f of await fs.readdir(dir))await fs.unlink(path.join(dir,f));await fs.rmdir(dir)});
 return dir;
}
test('the saved receipt preserves the old local contract and explicitly scopes the digest',()=>{
 assert.equal(proof.id,id);
 assert.equal(proof.state,'saved');
 assert.equal(proof.draftId,'111');
 assert.equal(proof.serverFileHashVerified,false);
 assert.equal(proof.sha256,spec.sha256);
 assert.deepEqual(verifyDraftProof(spec,proof,editor,id),proof);
});
test('only a native editor link with one ID and the exact row can be bound',()=>{
 for(const url of [editor+'&draftId=111',editor+'&other=1',editor.replace('111','0'),
   editor.replace('member.bilibili.com','example.invalid'), editor.replace('frame','framex'),editor.replace('type=draft','type=video')])
  assert.throws(()=>draftProof(spec,url,id));
 for(const row of ['owned','owned.mp4',randomUUID()+'.mp4',''])assert.throws(()=>draftProof(spec,editor,row));
});
test('a title, stale receipt, different operation or changed form cannot authorize a click',()=>{
 assert.throws(()=>verifyDraftProof(spec,{id,state:'saved'},editor,id));
 assert.throws(()=>verifyDraftProof(spec,proof,editor.replace('111','222'),id));
 for(const options of [{uid:'123'},{source:'other'},{title:'other'},{description:'other'},
   {filename:'../other'},{tags:[]},{cover_hash:'a'.repeat(64)},{sha256:'b'.repeat(64)},{bytes:100}])
  assert.throws(()=>verifyDraftProof({...spec,...options},proof,editor,id));
});
test('source is verified before selection and must remain unchanged',async t=>{
 const dir=await folder(t),name=path.join(dir,spec.filename);
 await fs.writeFile(name,bytes);
 const check=await verifyOaSource(dir,spec);
 await check();
 await fs.writeFile(name,Buffer.alloc(bytes.length+1));
 await assert.rejects(check,/video_source_changed/);
 await assert.rejects(verifyOaSource(dir,spec),/video_source_invalid/);
 await fs.writeFile(name,Buffer.alloc(bytes.length));
 await assert.rejects(verifyOaSource(dir,spec),/video_integrity_changed/);
 await assert.rejects(verifyOaSource(dir,{...spec,filename:'../bad'}),/video_spec_unverified/);
});
test('competing saves cannot replace a durable checkpoint',async t=>{
 const dir=await folder(t);
 const two=await Promise.allSettled([freshEvidence(dir,'saved.json',proof),freshEvidence(dir,'saved.json',proof)]);
 assert.equal(two.filter(x=>x.status==='fulfilled').length,1);
 await assert.rejects(freshEvidence(dir,'saved.json',{id:'different'}));
 assert.deepEqual(await fs.readdir(dir),['saved.json']);
 assert.deepEqual(JSON.parse(await fs.readFile(path.join(dir,'saved.json'),'utf8')),proof);
});
test('binding requires matching title and explicit ID; reject ambiguous and lossy identifiers',()=>{
 assert.equal(bindsArchive({title:'owned',draftId:'111'},spec,'111'),true);
 assert.equal(bindsArchive({title:'owned',draft_id:111},spec,'111'),true);
 for(const body of [{title:'owned'},{title:'wrong',draft_id:111},{title:'owned',draft_id:'112'},
    {title:'owned',draftId:'111',draft_id:111},null])assert.equal(bindsArchive(body,spec,'111'),false);
 assert.equal(bindsArchive({title:'owned',draft_id:1e16},spec,'10000000000000000'),false);
});
test('unique confirmed BV provides a submission reference, never evidence of public availability',()=>{
 const data=submitEvidence(proof,[accept],false);
 assert.equal(data.bvid,accept.bvid);
 assert.equal(data.state,'submitted');
 assert.equal(data.publiclyVerified,false);
 assert.equal(data.draftId,proof.draftId);
 assert.equal(data.sha256,spec.sha256);
 assert.equal(submitEvidence(proof,[],true).bvid,null);
 assert.equal(submitEvidence(proof,[{...accept,bound:false}],true).bvid,null);
});
test('rejection, conflicts, duplicate replies or an unknown response never create a receipt',()=>{
 for(const events of [[accept,accept],[{...accept,code:1}],[{...accept,http:403}],[{...accept,code:null}],[{...accept,conflict:true}]])
  assert.throws(()=>submitEvidence(proof,events,true));
 for(const events of [[],[{...accept,bound:false}],[{...accept,bvid:'invalid'}]])
  assert.throws(()=>submitEvidence(proof,events,false));
});
test('preview and publish cannot refill the editor or change its category',async()=>{
 const source=await fs.readFile(new URL('../adapters/oa_private_draft.mjs',import.meta.url),'utf8');
 for(const fragment of ["if(mode==='upload'){await desc.fill","if(mode==='upload'){await source.fill",
   "if(mode==='upload'&&await statement.inputValue()", "if(mode==='upload'&&(await category.innerText())",
   "if(spec.tags && mode==='upload')","if(spec.cover_hash && mode==='upload')"])
  assert.ok(source.includes(fragment));
 assert.ok(source.indexOf('const proof=draftProof(spec,page.url()')<source.indexOf("await freshEvidence(dir,'saved.json'"));
});

test('final authorization check runs before either external intent and never falls back',async()=>{
 const {requireApproval}=await import('../adapters/oa_private_draft.mjs');
 const source=await fs.readFile(new URL('../adapters/oa_private_draft.mjs',import.meta.url),'utf8');
 for(const [lane,marker] of [['dynamic','intent'],['review','submit-intent']]){
  const check=source.indexOf("await requireApproval('"+lane+"',dir");
  assert.ok(check>0&&check<source.indexOf("await fs.writeFile(path.join(dir,'"+marker+"'"));
  const revision=lane==='dynamic'?'':'b'.repeat(64);
  let calls=0;
  await assert.rejects(requireApproval(lane,'/synthetic/'+id,revision,async (cmd,args,opts)=>{
   calls++; assert.equal(cmd,'python');assert.deepEqual(args.slice(-3),[lane,id,revision]);
   assert.equal(opts.timeout,25000);throw Error('private');
  }),/^Error: oa_authorization_unconfirmed$/);
  assert.equal(calls,1);
 }
});
