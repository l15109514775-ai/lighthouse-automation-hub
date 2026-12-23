import {createHash,randomUUID} from 'node:crypto';
import {pathToFileURL} from 'node:url';
import {constants} from 'node:fs';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
const execFileAsync=promisify(execFile);
import {handleNativeControl as openDraft} from './short_video_saved_draft_navigation_control.mjs';
import {replayDraftLink} from './replay_later_result_lookup_v2.mjs';
import {inspectVideoProtection} from './bilibili_video_guard.mjs';
import fs from 'node:fs/promises';
import path from 'node:path';

import {insertCaptionText} from './browser_caption_input.mjs';

// Read the exact claim through the existing Python RPC client. The browser
// receives no credentials. Never fall back to a cached authorization.
export async function requireApproval(lane, dir, revision='', check=execFileAsync) {
 const id=path.basename(dir);
 const program='import sys; from services.hub.oa_private_draft import check_selected; sys.exit(0 if check_selected(*sys.argv[1:]) else 1)';
 try {
  await check('python',['-B','-c',program,lane,id,revision],
   {timeout:25000,killSignal:'SIGKILL',maxBuffer:2048});
 } catch { throw Error('oa_authorization_unconfirmed'); }
}

async function publishOaDynamic(page,dir,spec){
 const guard=async()=>{
  if(new URL(page.url()).origin!=='https://t.bilibili.com'||(await inspectVideoProtection(page)).blocked)throw Error('dynamic_access_blocked');
  const href=await page.locator('a.header-entry-mini:visible').getAttribute('href');
  const identity=new URL(href,page.url());
  if(identity.origin!=='https://space.bilibili.com'||identity.pathname.replace(/\/$/,'')!=='/'+spec.uid)throw Error('dynamic_uid');
 };
 await page.goto('https://t.bilibili.com/',{waitUntil:'domcontentloaded'});
 const body=page.getByPlaceholder('有什么想和大家分享的？',{exact:true});
 await body.waitFor();await guard();
 const clean=s=>s.replace(/^\u200b/,'').trimEnd();
 const items=page.locator('.bili-pics-uploader__item');
 if(clean(await body.innerText())||await items.count())throw Error('dynamic_existing_editor');
 await insertCaptionText(page,body,spec.caption,{clipboardOrigin:'https://t.bilibili.com'});
 if(spec.images.length){
  const files=spec.images.map((_,i)=>path.join(dir,i+'.jpg'));
  const [chooser]=await Promise.all([page.waitForEvent('filechooser'),page.locator('.bili-dyn-publishing__tools__item.pic').click()]);
  if(files.length>1&&!chooser.isMultiple())throw Error('multiple_images_unavailable');
  await chooser.setFiles(files);
  await page.waitForFunction(n=>{
   const entries=[...document.querySelectorAll('.bili-pics-uploader__item')];
   return entries.length===n&&entries.every(e=>!e.classList.contains('loading')&&!e.classList.contains('error')&&
    (e.querySelector('img')?.naturalWidth>0||[e,...e.querySelectorAll('[style]')].some(v=>getComputedStyle(v).backgroundImage.startsWith('url('))));
  },files.length,{timeout:90000});
 }
 await guard();
 if(clean(await body.innerText())!==spec.caption||await items.count()!==spec.images.length||
    await page.locator('.bili-pics-uploader__item.loading,.bili-pics-uploader__item.error').count())throw Error('dynamic_content_changed');
 const send=page.locator('.bili-dyn-publishing__action:visible');
 if(await send.count()!==1||/disabled/.test(await send.getAttribute('class')))throw Error('dynamic_send_disabled');
 await requireApproval('dynamic',dir);
 await guard();
 if(clean(await body.innerText())!==spec.caption||await items.count()!==spec.images.length||
    await page.locator('.bili-pics-uploader__item.loading,.bili-pics-uploader__item.error').count())throw Error('dynamic_content_changed');
 const receipt=page.waitForResponse(r=>{const u=new URL(r.url());return u.origin==='https://api.bilibili.com'&&u.pathname==='/x/dynamic/feed/create/dyn'&&r.request().method()==='POST';},{timeout:25000}).then(async r=>{
  const j=await r.json();return j.code===0&&/^[1-9]\d{0,24}$/.test(j.data?.dyn_id_str||'')?'https://t.bilibili.com/'+j.data.dyn_id_str:null;
 }).catch(()=>null);
 await fs.writeFile(path.join(dir,'intent'),new Date().toISOString(),{flag:'wx',mode:0o600});
 await send.click({timeout:6000,noWaitAfter:true}).catch(()=>{});
 const url=await receipt;if(!url)throw Error('dynamic_receipt_unconfirmed');
 await fs.writeFile(path.join(dir,'url'),url,{flag:'wx',mode:0o600});
}

// A filename in the editor is a local upload correlation marker. The platform
// does not attest the SHA-256 of its copy.
function requireSpec(spec){
 if(!/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(spec.id)||
    spec.filename!==spec.id+'.mp4'||!/^[1-9][0-9]{0,24}$/.test(spec.uid)||
    !Number.isSafeInteger(spec.bytes)||spec.bytes<1||spec.bytes>1073741824||
    !/^[a-f0-9]{64}$/.test(spec.sha256))throw Error('video_spec_unverified');
}
const specHash=spec=>createHash('sha256').update(JSON.stringify(spec)).digest('hex');
const sameName=(spec,name)=>name===spec.filename||name===spec.id;
const fingerprint=st=>[st.dev,st.ino,st.ctimeMs,st.mtimeMs,st.size].join(':');

export async function verifyOaSource(dir,spec){
 requireSpec(spec);
 const file=path.join(dir,spec.filename);
 if(path.basename(dir)!==spec.id||await fs.realpath(file)!==path.resolve(file))throw Error('video_path_invalid');
 const fd=await fs.open(file,constants.O_RDONLY|(constants.O_NOFOLLOW||0)|(constants.O_NONBLOCK||0));
 try{
  const stat=await fd.stat();
  if(!stat.isFile()||stat.size!==spec.bytes||stat.nlink!==1)throw Error('video_source_invalid');
  const hash=createHash('sha256');
  for await(const chunk of fd.createReadStream({autoClose:false,end:stat.size-1}))hash.update(chunk);
  if(hash.digest('hex')!==spec.sha256||fingerprint(await fd.stat())!==fingerprint(stat))
   throw Error('video_integrity_changed');
  return async()=>{
   const current=await fs.lstat(file);
   if(!current.isFile()||fingerprint(current)!==fingerprint(stat))throw Error('video_source_changed');
  };
 }finally{await fd.close();}
}

// Python treats the existence of certain files as a checkpoint. Never expose
// partial JSON, and never replace an existing checkpoint.
export async function freshEvidence(dir,name,evidence){
 if(!/^[a-z-]+\.json$/.test(name))throw Error('evidence_name_invalid');
 const scratch=path.join(dir,'.evidence-'+randomUUID());
 const temp=await fs.open(scratch,'wx',0o600);
 try{
  try{await temp.writeFile(JSON.stringify(evidence));await temp.sync();}finally{await temp.close();}
  await fs.link(scratch,path.join(dir,name));
 }finally{await fs.unlink(scratch);}
 if(process.platform!=='win32'){
  const parent=await fs.open(dir,'r');
  try{await parent.sync();}finally{await parent.close();}
 }
}

export function draftProof(spec,url,rowName){
 requireSpec(spec);
 const link=replayDraftLink(url);
 if(!link||!sameName(spec,rowName))throw Error('draft_file_unverified');
 return {version:2,id:spec.id,uid:spec.uid,state:'saved',draftId:link.draft_id,
  filename:spec.filename,bytes:spec.bytes,sha256:spec.sha256,metadataSha256:specHash(spec),serverFileHashVerified:false};
}

export function verifyDraftProof(spec,saved,url,rowName){
 const live=draftProof(spec,url,rowName);
 if(!saved||Object.keys(live).some(k=>live[k]!==saved[k]))throw Error('draft_identity_changed');
 return live;
}

export function submitEvidence(proof,observations,successText){
 if(observations.length>1)throw Error('submit_ambiguous');
 const response=observations[0];
 if(response?.conflict)throw Error('receipt_identity_changed');
 if(response && (!Number.isInteger(response.http)||response.http<200||response.http>=300||response.code!==0))
  throw Error('platform_rejected');
 const bvid=response?.bound===true && typeof response.bvid==='string' && /^BV[a-zA-Z0-9]{10}$/.test(response.bvid)?response.bvid:null;
 if(!successText&&!bvid)throw Error('receipt_unconfirmed');
 return {id:proof.id,uid:proof.uid,at:new Date().toISOString(),state:'submitted',publiclyVerified:false,
  draftId:proof.draftId,sha256:proof.sha256,bvid};
}

export function bindsArchive(body,spec,draftId){
 // Accept only an explicit matching native draft reference. The transient
 // request body may contain private data and must never enter logs/receipts.
 const ids=[body?.draft_id,body?.draftId].filter(id=>id!==undefined);
 return body?.title===spec.title&&ids.length===1&&
  (typeof ids[0]==='string'||Number.isSafeInteger(ids[0]))&&String(ids[0])===draftId;
}

async function requireAbsent(dir,name){
 try{await fs.lstat(path.join(dir,name));}
 catch(e){if(e.code==='ENOENT')return;throw e;}
 throw Error('existing_oa_intent_reconcile');
}

if(process.argv[1]&&import.meta.url===pathToFileURL(path.resolve(process.argv[1])).href)await main();
async function main(){
const {chromium}=await import('../compositor/node_modules/playwright/index.mjs');
const dir=process.argv[2];
const spec=JSON.parse(await fs.readFile(path.join(dir,'draft.json'),'utf8'));
const profile='/opt/lighthouse-hub/data/browser-profiles/oa-bilibili-video';
const context=await chromium.launchPersistentContext(profile,{headless:true,chromiumSandbox:true,channel:'chromium'});
try {
 const identity=await context.newPage();
 async function account(){
  await identity.goto('https://t.bilibili.com/',{waitUntil:'domcontentloaded',timeout:45000});
  const avatar=identity.locator('a.header-entry-mini');
  await avatar.waitFor({state:'visible'});
  const href=new URL(await avatar.getAttribute('href'),identity.url());
  if(href.origin!=='https://space.bilibili.com'||href.pathname.replace(/\/$/,'')!=='/'+spec.uid)throw Error('account_mismatch');
 }
 await account();
 await identity.goto('about:blank');
 let page=await context.newPage();
 async function guard(){
  if(new URL(page.url()).origin!=='https://member.bilibili.com'||(await inspectVideoProtection(page)).blocked)throw Error('operator_check');
 }
 const mode=process.argv[3] || 'upload';
 if(mode==='dynamic'){
  // Isolate the OA composer from the persistent video editor and its drafts.
  const isolated=await context.browser().newContext({storageState:{cookies:await context.cookies(['https://t.bilibili.com']),origins:[]}});
  try{await publishOaDynamic(await isolated.newPage(),dir,spec);}finally{await isolated.close();}
 }else{
 if(!['preview','publish','upload'].includes(mode))throw Error('invalid_mode');
 requireSpec(spec);
 if(path.basename(dir)!==spec.id||await fs.realpath(dir)!==path.resolve(dir))throw Error('video_folder_unverified');
 const saved=mode==='upload'?null:JSON.parse(await fs.readFile(path.join(dir,'saved.json'),'utf8'));
 const assertFile=mode==='upload'?await verifyOaSource(dir,spec):null;
 async function openSaved(){
  await page.goto('https://member.bilibili.com/platform/upload-manager/article',{waitUntil:'domcontentloaded'});
  const result=await openDraft({page,control_action:'lookup',spec:{metadata:{title:spec.title},target_site_uid:spec.uid,require_saved_draft:true},helpers:{
   accountIdentity:async()=>{await account();return spec.uid;},
   checkProtection:async()=>!(await inspectVideoProtection(page)).blocked,
   write:async()=>{},inventory:async()=>({})}});
  if(result.state!=='saved_draft_editor_opened')throw Error('saved_editor_'+result.failure_phase);
 }
 if(mode!=='upload'){
  await openSaved();
 }else{
 await requireAbsent(dir,'save-intent.json');
 await requireAbsent(dir,'saved.json');
  await page.goto('https://member.bilibili.com/platform/upload/video/frame',{waitUntil:'domcontentloaded'});
 const choose=page.getByText('上传视频',{exact:true}).filter({visible:true});
 await choose.waitFor();await guard();
 const resume=page.getByText('继续编辑',{exact:true}).filter({visible:true});
 let needsUpload=true;
 if(await resume.count()===1){
  await resume.click();
  const existing=page.locator('.file-item:visible .title-text:visible');
  await existing.first().waitFor();
  if(await existing.count()===1 && [spec.filename,path.parse(spec.filename).name].includes((await existing.innerText()).trim())){
   const marker=JSON.parse(await fs.readFile(path.join(dir,'upload-selected.json'),'utf8'));
   if(marker.metadataSha256!==specHash(spec))throw Error('existing_upload_unverified');
   needsUpload=false;
  }else{
   // Preserve the other editor. Open a clean editor with the verified Bilibili login.
   const fresh=await context.browser().newContext({storageState:{cookies:await context.cookies(['https://member.bilibili.com','https://t.bilibili.com']),origins:[]}});
   await page.close();
   page=await fresh.newPage();
   await page.goto('https://member.bilibili.com/platform/upload/video/frame',{waitUntil:'domcontentloaded'});
   await page.getByText('上传视频',{exact:true}).filter({visible:true}).waitFor();
   await guard();
   if(await page.getByText('继续编辑',{exact:true}).filter({visible:true}).count())throw Error('clean_editor_unavailable');
  }
 }
 if(needsUpload){
  await requireAbsent(dir,'upload-selected.json');
  const fileInput=page.locator('.bcc-upload.upload .bcc-upload-wrapper input[type=file][accept*=".mp4"]');
  if(await fileInput.count()!==1)throw Error('video_input_ambiguous');
  await assertFile();
  await freshEvidence(dir,'upload-intent.json',{metadataSha256:specHash(spec)});
  await fileInput.setInputFiles(path.join(dir,spec.filename));
  await freshEvidence(dir,'upload-selected.json',{metadataSha256:specHash(spec)});
 }
 }
 const row=page.locator('.file-item:visible');
 await row.first().waitFor({timeout:60000});
 const deadline=Date.now()+3600000;
 while(true){
  await guard();
  if(await row.count()!==1)throw Error('video_row_ambiguous');
  const name=(await row.locator('.title-text:visible').innerText()).trim();
  if(!sameName(spec,name))throw Error('video_row_mismatch');
  if(mode!=='upload'){
   const {draftId}=verifyDraftProof(spec,saved,page.url(),name);
   if(mode==='publish' && draftId!==JSON.parse(await fs.readFile(path.join(dir,'review-binding.json'),'utf8')).draftId)throw Error('draft_changed');
   break;
  }
  const done=row.locator('.file-item-content-status-text .success:visible');
  if(await done.count()===1 && /^(上传完成|上传成功)$/.test((await done.innerText()).trim()))break;
  if(Date.now()>deadline)throw Error('upload_timeout');
  await new Promise(resolve=>setTimeout(resolve,3000));
 }
 const title=page.locator('input[placeholder="请输入稿件标题"]:visible');
 if(await title.inputValue()!==spec.title && mode!=='upload')throw Error('saved_title_changed');
 if(mode==='upload'){await title.fill(spec.title);await title.blur();}
 if(await title.inputValue()!==spec.title)throw Error('title_mismatch');
 const desc=page.locator('.ql-editor:visible');
 if(mode==='upload'){await desc.fill(spec.description);await desc.blur();}
 const statement=page.locator('input[placeholder="请选择符合您视频内容的创作声明"]:visible');
 if(mode==='upload'&&await statement.inputValue()!=='内容为转载'){
  await guard();await statement.click();
  await page.locator('li.bcc-option:visible').getByText('内容为转载',{exact:true}).or(page.locator('li.bcc-option:visible').filter({hasText:/^\s*内容为转载\s*$/})).first().click();
 }
 const source=page.locator('input[placeholder^="转载视频请注明来源"]:visible');
 if(mode==='upload'){await source.fill(spec.source);await source.blur();}
 const category=page.locator('.video-human-type .select-controller:visible');
 if(mode==='upload'&&(await category.innerText()).trim()!=='娱乐'){
  await guard();await category.click();
  await page.locator('.video-human-type .select-container:visible').getByText('娱乐',{exact:true}).click();
 }
 const chips=page.locator('.label-item-v2-container:visible');
 async function tagValues(){return (await chips.locator('p.label-item-v2-content').allTextContents()).map(s=>s.trim());}
 async function tagsMatch(){
  const actual=await tagValues();
  return actual.length===spec.tags.length && spec.tags.every(t=>actual.includes(t));
 }
 if(spec.tags && mode==='upload'){
  for(const [i,tag] of [...(await tagValues()).entries()].reverse()){
   if(!spec.tags.includes(tag)){await guard();await chips.nth(i).locator('svg.close').click();}
  }
  const input=page.getByPlaceholder('按回车键Enter创建标签',{exact:true});
  for(const tag of spec.tags){
   if((await tagValues()).includes(tag))continue;
   await guard();await input.fill(tag);await input.press('Enter');
   await page.waitForFunction(t=>[...document.querySelectorAll('.label-item-v2-container p.label-item-v2-content')].some(el=>el.getClientRects().length&&el.textContent.trim()===t),tag,{timeout:5000});
  }
 }
 const coverTile=page.locator('.cover-main .cover-module-main:visible');
 async function coverIdentity(){
  return coverTile.evaluate(el=>[el,...el.querySelectorAll('*')].flatMap(n=>{
   const raw=n.tagName==='IMG'?n.currentSrc:getComputedStyle(n).backgroundImage.match(/^url\(["']?(.*?)["']?\)$/)?.[1];
   if(!raw)return [];const u=new URL(raw,location.href);return u.protocol==='https:'?[u.origin+u.pathname]:[];
  }).sort());
 }
 if(spec.cover_hash && mode==='upload'){
  const file=path.join(dir,'oa-cover.jpg');
  if(createHash('sha256').update(await fs.readFile(file)).digest('hex')!==spec.cover_hash)throw Error('cover_checksum');
  await guard();await coverTile.click();
  const editor=page.locator('.cover-editor:visible');
  const panel=editor.locator('.cover-upload.cover-editor-panel-select-item:visible').filter({hasText:'上传封面'});
  const [chooser]=await Promise.all([page.waitForEvent('filechooser',{timeout:5000}),panel.click()]);
  if(!await chooser.element().evaluate(el=>el.type==='file'&&/image\/|\.(jpg|jpeg|png)/i.test(el.accept)&&!/video|mp4/i.test(el.accept)))throw Error('cover_input');
  await chooser.setFiles(file);
  const done=editor.locator('.cover-editor-button .button:visible').filter({hasText:/^\s*完成\s*$/});
  await guard();await done.click();
  const sync=page.locator('.modal-footer button:visible').filter({hasText:/^\s*确认同步\s*$/});
  if(await sync.isVisible()||await sync.waitFor({timeout:2000}).then(()=>true,()=>false)){
   await guard();await sync.click();await sync.waitFor({state:'hidden'});
   if(await done.isVisible()){await guard();await done.click();}
  }
  await editor.waitFor({state:'hidden'});await coverTile.getByText('添加封面',{exact:true}).waitFor({state:'hidden'});
  const identity=await coverIdentity();
  if(!identity.length)throw Error('cover_not_confirmed');
  await fs.writeFile(path.join(dir,'oa-cover-identity.json'),JSON.stringify(identity));
 }

 async function checkRow(){
  if(await row.count()!==1)throw Error('video_row_ambiguous');
  const name=(await row.locator('.title-text:visible').innerText()).trim();
  if(!sameName(spec,name))throw Error('video_row_mismatch');
  if(saved)verifyDraftProof(spec,saved,page.url(),name);
  return name;
 }
 async function verifyMetadata(){
  if(spec.tags && !await tagsMatch())throw Error('custom_tags_mismatch');
  if(spec.cover_hash && (await coverTile.getByText('添加封面',{exact:true}).count() || JSON.stringify(await coverIdentity())!==await fs.readFile(path.join(dir,'oa-cover-identity.json'),'utf8')))throw Error('custom_cover_mismatch');
  if(await title.inputValue()!==spec.title || (await desc.innerText()).trim()!==spec.description ||
     await statement.inputValue()!=='内容为转载' || await source.inputValue()!==spec.source ||
     (await category.innerText()).trim()!=='娱乐') throw Error('metadata_mismatch');
  await checkRow();
 }
 await verifyMetadata();
 if(mode!=='upload'){
  await account();await guard();await verifyMetadata();
  const tags=await page.locator('.label-item-v2-container:visible p.label-item-v2-content').allTextContents();
  const cover=await page.locator('.cover-main .cover-module-main:visible').evaluateAll(es=>es.flatMap(e=>[e,...e.querySelectorAll('*')].flatMap(n=>{
   const src=n.tagName==='IMG'?n.currentSrc:getComputedStyle(n).backgroundImage.match(/^url\(["']?(.*?)["']?\)$/)?.[1];
   if(!src)return [];const url=new URL(src,location.href);return [url.origin+url.pathname];
  })));
  const binding=JSON.stringify({draftId:new URL(page.url()).searchParams.get('draftId'),row:(await row.innerText()).trim(),id:spec.id,uid:spec.uid,filename:spec.filename,title:spec.title,description:spec.description,source:spec.source,category:'娱乐',statement:'内容为转载',cover,tags});
  if(mode==='preview'){
   await page.evaluate(()=>window.scrollTo(0,0));
   await page.screenshot({path:path.join(dir,'review.tmp.jpg'),type:'jpeg',quality:82,fullPage:true});
   await guard();await verifyMetadata();
   await freshEvidence(dir,'review-binding.json',JSON.parse(binding));
   await fs.rename(path.join(dir,'review.tmp.jpg'),path.join(dir,'review.jpg'));
  }else{
   if(binding!==await fs.readFile(path.join(dir,'review-binding.json'),'utf8') ||
    createHash('sha256').update(await fs.readFile(path.join(dir,'review.jpg'))).digest('hex')!==process.argv[4])throw Error('review_changed');
   const submit=page.locator('span.submit-add:visible').filter({hasText:/^\s*立即投稿\s*$/});
   const receipt=page.getByText(/^(投稿成功|投递成功|稿件投递成功)[！!]?$/).filter({visible:true});
   if(await submit.count()!==1||!await submit.isEnabled()||await receipt.count())throw Error('submit_unavailable');
   await guard();await verifyMetadata();
   await requireAbsent(dir,'submitted.json');
   const attemptPath=path.join(dir,'publication-pending.json');
   const attempt=await fs.readFile(attemptPath,'utf8');
   if(!/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(attempt))throw Error('invalid_oa_attempt');
   const intent={version:2,attempt,revision:process.argv[4]};
   await requireApproval('review',dir,process.argv[4]);
   await guard();await verifyMetadata();
   verifyDraftProof(spec,saved,page.url(),await checkRow());
   if(await receipt.count())throw Error('submit_unavailable');
   if(attempt!==await fs.readFile(attemptPath,'utf8'))throw Error('oa_attempt_changed');
   await fs.writeFile(path.join(dir,'submit-intent'),JSON.stringify(intent),{flag:'wx',mode:0o600,flush:true});
   const observed={click:'started',platform:null,successText:false};
   const responses=[],pending=[];
   function captureResponse(response){
    const url=new URL(response.url());
    if(response.request().method()!=='POST'||!['https://member.bilibili.com','https://member.biliapi.net'].includes(url.origin)||
       !/\/(?:archive|web)\/(?:add|submit)(?:\/|$)/.test(url.pathname))return;
    const item={http:response.status(),code:null,bound:false,bvid:null};
    responses.push(item);
    pending.push((async()=>{
     try{
      const result=await response.json();
      item.code=Number.isInteger(result?.code)?result.code:null;
      const requestBody=response.request().postDataJSON();
      item.bound=bindsArchive(requestBody,spec,saved.draftId);
      item.conflict=(requestBody?.title!==undefined&&requestBody.title!==spec.title)||
       ((requestBody?.draft_id!==undefined||requestBody?.draftId!==undefined)&&!item.bound);
      if(item.bound&&item.code===0&&item.http>=200&&item.http<300&&
         typeof result?.data?.bvid==='string'&&/^BV[a-zA-Z0-9]{10}$/.test(result.data.bvid))item.bvid=result.data.bvid;
     }catch{/* Incomplete transport evidence is not a confirmed BV. */}
     observed.platform=item;
    })());
   }
   page.on('response',captureResponse);
   try{
    try{await submit.click({timeout:10000,noWaitAfter:true});observed.click='returned';}
    catch(e){observed.click=e.name==='TimeoutError'?'timeout':'error';}
    const deadline=Date.now()+30000;
    while(Date.now()<deadline&&!page.isClosed()){
     observed.successText=await receipt.first().isVisible().catch(()=>false);
     if(observed.successText||observed.platform){await new Promise(resolve=>setTimeout(resolve,800));break;}
     await new Promise(resolve=>setTimeout(resolve,300));
    }
   }finally{
    page.off('response',captureResponse);
    await Promise.race([Promise.all(pending),new Promise(resolve=>setTimeout(resolve,2000))]);
    observed.responseCount=responses.length;
    if(responses.length>1)observed.platform=null;
    await page.screenshot({path:path.join(dir,'submit-feedback.jpg'),type:'jpeg',fullPage:true,timeout:7000}).catch(()=>{});
    await fs.writeFile(path.join(dir,'submit-observation.json'),JSON.stringify(observed),{mode:0o600});
   }
   await freshEvidence(dir,'submitted.json',{...intent,...submitEvidence(saved,responses,observed.successText)});
  }
 }else{
 const save=page.locator('span.submit-draft:visible').filter({hasText:/^\s*存草稿\s*$/});
 const toast=page.getByText('已存入草稿箱',{exact:true}).filter({visible:true});
 if(await toast.count()||await save.count()!==1)throw Error('draft_state_ambiguous');
 await account();await guard();await verifyMetadata();await page.screenshot({path:path.join(dir,'upload-form.jpg'),type:'jpeg',quality:82,fullPage:true});
 await assertFile();await guard();await verifyMetadata();
 await freshEvidence(dir,'save-intent.json',{id:spec.id,metadataSha256:specHash(spec)});
 await save.click();await toast.waitFor({timeout:20000});
 const initial=new URL(page.url()).searchParams.getAll('draftId');
 // Re-open from the native manager before Python acknowledges the draft
 // and removes the local upload. No ID or no matching row => needs_check.
 await openSaved();
 await row.first().waitFor({timeout:30000});
 await guard();await verifyMetadata();await assertFile();
 const proof=draftProof(spec,page.url(),await checkRow());
 if(initial.length&&(initial.length!==1||initial[0]!==proof.draftId))throw Error('saved_draft_changed');
 await freshEvidence(dir,'saved.json',proof);
 }
 }
} finally {await context.close();}
}
