// Synthetic file contract only. No browser, network or submission.
import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash,randomUUID } from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import {canonicalDigest as digest} from '../scripts/ops/native_control_sources/short-video-native-metadata-v5.mjs';
import {checkPartSourceFiles} from '../adapters/replay_part_contract_v5.mjs';

test('a selected direct segment binds to the immutable pair, no master required',async t=>{
  const root=await fs.mkdtemp(path.join(os.tmpdir(),'direct-'));
  t.after(()=>fs.rm(root,{recursive:true,force:true}));
  const id=randomUUID(),area=path.join(root,'media',id,'youtube-whole-v4');
  await fs.mkdir(path.join(area,'delivery-v5'),{recursive:true});
  await fs.mkdir(path.join(area,'parts-v4'));
  async function save(relative,obj){
    const file=path.join(area,relative),buf=Buffer.from(JSON.stringify(obj));
    await fs.writeFile(file,buf);
    return {file,bytes:buf.length,sha256:createHash('sha256').update(buf).digest('hex')};
  }
  const pair=[{file:path.join(area,'stream-299.mp4'),bytes:100,sha256:'a'.repeat(64)},
    {file:path.join(area,'stream-140.m4a'),bytes:10,sha256:'b'.repeat(64)}];
  const packets=i=>Object.fromEntries(['audio','video'].map(k=>[k,{packets:i,chain:String(i).repeat(64)}]));
  const source={file:null,tracks:pair,bytes:110,sha256:digest(pair),duration:40000,packet_evidence:packets(2)};
  const verified={version:'youtube-whole-replay-download-v4',source_asset:source,
    receipt:{track_set_sha256:source.sha256,source_to_parts_packet_coverage_verified:true},
    human_review:false,publication_authorized:false,creator_original_bytes_verified:false};
  const outputs=[0,1].map(i=>({index:i,file:path.join(area,'parts-v4','part-00'+i+'.mp4'),
    bytes:55,sha256:digest(i),duration:20000,part_idempotency_key:digest([i])}));
  await fs.writeFile(outputs[0].file,Buffer.alloc(55));
  const manifest={version:'replay-parts-delivery-manifest-v5',processing_model:'direct_tracks_sequential_v1',
    whole_plan_sha256:digest('test'),source,outputs,output_packet_coverage:outputs.map(({index})=>
      ({index,packet_before:packets(index),packet_after:packets(index+1)}))};
  const m=await save('delivery-v5/manifest.json',manifest);
  const c={version:'replay-part-source-contract-v5',download_job_id:id,source_duration_seconds:source.duration,
    whole_plan_sha256:manifest.whole_plan_sha256,source_sha256:source.sha256,source_bytes:source.bytes,
    operating_not_before:'2026-10-31T16:00:00Z',source_actual_start_time:'2026-12-10T01:00:00Z',
    processing_model:manifest.processing_model,output:outputs[0],delivery_manifest:m,
    download_receipt:await save('verified.json',verified)};
  const s={source_contract:c,version:'replay-part-native-browser-manifest-v5',parent_job_id:randomUUID(),
    job_id:randomUUID(),part_index:0,part_count:2,source_id:'TestVideo01',target_site_uid:'123',account_name:'fixture',
    download_job_id:id,artifact_sha256:c.output.sha256,file_bytes:c.output.bytes,file:c.output.file,duration_seconds:20000,
    source_duration_seconds:source.duration,parts_manifest_sha256:m.sha256,whole_plan_sha256:c.whole_plan_sha256,
    processing_manifest:m};
  s.part_idempotency_key=digest(['bilibili','youtube',s.source_id,'site_uid:123',m.sha256,0,c.output.sha256,'video_website_replay_part_v5_p01']);
  assert.equal((await checkPartSourceFiles(root,s)).selected_output.sha256,c.output.sha256);
  verified.receipt.track_set_sha256='0'.repeat(64);
  c.download_receipt=await save('verified.json',verified);
  await assert.rejects(checkPartSourceFiles(root,s),/REPLAY_PART_TRACK_SET_CHANGED/);
});
