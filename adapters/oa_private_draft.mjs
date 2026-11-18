import {createHash} from 'node:crypto';
import {handleNativeControl as openDraft} from './short_video_saved_draft_navigation_control.mjs';
import {chromium} from '../compositor/node_modules/playwright/index.mjs';
import {inspectVideoProtection} from './bilibili_video_guard.mjs';
import fs from 'node:fs/promises';
import path from 'node:path';

import {insertCaptionText} from './browser_caption_input.mjs';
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
 const receipt=page.waitForResponse(r=>{const u=new URL(r.url());return u.origin==='https://api.bilibili.com'&&u.pathname==='/x/dynamic/feed/create/dyn'&&r.request().method()==='POST';},{timeout:25000}).then(async r=>{
  const j=await r.json();return j.code===0&&/^[1-9]\d{0,24}$/.test(j.data?.dyn_id_str||'')?'https://t.bilibili.com/'+j.data.dyn_id_str:null;
 }).catch(()=>null);
 await fs.writeFile(path.join(dir,'intent'),new Date().toISOString(),{flag:'wx',mode:0o600});
 await send.click({timeout:6000,noWaitAfter:true}).catch(()=>{});
 const url=await receipt;if(!url)throw Error('dynamic_receipt_unconfirmed');
 await fs.writeFile(path.join(dir,'url'),url,{flag:'wx',mode:0o600});
}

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
 if(mode!=='upload'){
  await page.goto('https://member.bilibili.com/platform/upload-manager/article',{waitUntil:'domcontentloaded'});
  const result=await openDraft({page,control_action:'lookup',spec:{metadata:{title:spec.title},target_site_uid:spec.uid,require_saved_draft:true},helpers:{
   accountIdentity:async()=>{await account();return spec.uid;},
   checkProtection:async()=>!(await inspectVideoProtection(page)).blocked,
   write:async()=>{},inventory:async()=>({})}});
  if(result.state!=='saved_draft_editor_opened')throw Error('saved_editor_'+result.failure_phase);
 }else{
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
  const fileInput=page.locator('.bcc-upload.upload .bcc-upload-wrapper input[type=file][accept*=".mp4"]');
  if(await fileInput.count()!==1)throw Error('video_input_ambiguous');
  await fileInput.setInputFiles(path.join(dir,spec.filename));
 }
 }
 const row=page.locator('.file-item:visible');
 await row.first().waitFor({timeout:60000});
 const deadline=Date.now()+3600000;
 while(true){
  await guard();
  if(await row.count()!==1)throw Error('video_row_ambiguous');
  const name=(await row.locator('.title-text:visible').innerText()).trim();
  if(mode==='upload' && ![spec.filename,path.parse(spec.filename).name].includes(name))throw Error('video_row_mismatch');
  if(mode!=='upload'){
   const draftId=new URL(page.url()).searchParams.get('draftId');
   if(!/^\d+$/.test(draftId||''))throw Error('missing_draft_id');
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
 {await desc.fill(spec.description);await desc.blur();}
 const statement=page.locator('input[placeholder="请选择符合您视频内容的创作声明"]:visible');
 if(await statement.inputValue()!=='内容为转载'){
  await guard();await statement.click();
  await page.locator('li.bcc-option:visible').getByText('内容为转载',{exact:true}).or(page.locator('li.bcc-option:visible').filter({hasText:/^\s*内容为转载\s*$/})).first().click();
 }
 const source=page.locator('input[placeholder^="转载视频请注明来源"]:visible');
 {await source.fill(spec.source);await source.blur();}
 const category=page.locator('.video-human-type .select-controller:visible');
 if((await category.innerText()).trim()!=='娱乐'){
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

 async function verifyMetadata(){
  if(spec.tags && !await tagsMatch())throw Error('custom_tags_mismatch');
  if(spec.cover_hash && (await coverTile.getByText('添加封面',{exact:true}).count() || JSON.stringify(await coverIdentity())!==await fs.readFile(path.join(dir,'oa-cover-identity.json'),'utf8')))throw Error('custom_cover_mismatch');
  if(await title.inputValue()!==spec.title || (await desc.innerText()).trim()!==spec.description ||
     await statement.inputValue()!=='内容为转载' || await source.inputValue()!==spec.source ||
     (await category.innerText()).trim()!=='娱乐') throw Error('metadata_mismatch');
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
   await fs.writeFile(path.join(dir,'review-binding.json'),binding,{mode:0o600});
   await fs.rename(path.join(dir,'review.tmp.jpg'),path.join(dir,'review.jpg'));
  }else{
   if(binding!==await fs.readFile(path.join(dir,'review-binding.json'),'utf8') ||
    createHash('sha256').update(await fs.readFile(path.join(dir,'review.jpg'))).digest('hex')!==process.argv[4])throw Error('review_changed');
   const submit=page.locator('span.submit-add:visible').filter({hasText:/^\s*立即投稿\s*$/});
   const receipt=page.getByText(/^(投稿成功|投递成功|稿件投递成功)[！!]?$/).filter({visible:true});
   if(await submit.count()!==1||!await submit.isEnabled()||await receipt.count())throw Error('submit_unavailable');
   await guard();await verifyMetadata();
   await fs.writeFile(path.join(dir,'submit-intent'),new Date().toISOString(),{flag:'wx',mode:0o600});
   const observed={click:'started',platform:null,successText:false};
   async function captureResponse(response){
    const url=new URL(response.url());
    if(response.request().method()!=='POST'||!['member.bilibili.com','member.biliapi.net'].includes(url.hostname)||
       !/\/(?:archive|web)\/(?:add|submit)(?:\/|$)/.test(url.pathname))return;
    let result;
    try{result=await response.json();}catch{return;}
    observed.platform={http:response.status(),code:Number.isInteger(result.code)?result.code:null,
     bvid:/^BV[a-zA-Z0-9]{10}$/.test(result.data?.bvid)?result.data.bvid:null};
   }
   page.on('response',captureResponse);
   try{
    try{await submit.click({timeout:10000,noWaitAfter:true});observed.click='returned';}
    catch(e){observed.click=e.name==='TimeoutError'?'timeout':'error';}
    const deadline=Date.now()+30000;
    while(Date.now()<deadline&&!page.isClosed()){
     observed.successText=await receipt.first().isVisible().catch(()=>false);
     if(observed.successText||observed.platform)break;
     await new Promise(resolve=>setTimeout(resolve,300));
    }
   }finally{
    page.off('response',captureResponse);
    await page.screenshot({path:path.join(dir,'submit-feedback.jpg'),type:'jpeg',fullPage:true,timeout:7000}).catch(()=>{});
    await fs.writeFile(path.join(dir,'submit-observation.json'),JSON.stringify(observed),{mode:0o600});
   }
   if(observed.platform && observed.platform.code!==0)throw Error('platform_rejected');
   if(!observed.successText&&!(observed.platform?.code===0&&observed.platform?.bvid))throw Error('receipt_unconfirmed');
   await fs.writeFile(path.join(dir,'submitted.json'),JSON.stringify({id:spec.id,at:new Date().toISOString()}),{flag:'wx',mode:0o600});
  }
 }else{
 const save=page.locator('span.submit-draft:visible').filter({hasText:/^\s*存草稿\s*$/});
 const toast=page.getByText('已存入草稿箱',{exact:true}).filter({visible:true});
 if(await toast.count()||await save.count()!==1)throw Error('draft_state_ambiguous');
 await account();await guard();await verifyMetadata();await page.screenshot({path:path.join(dir,'upload-form.jpg'),type:'jpeg',quality:82,fullPage:true});await save.click();await toast.waitFor({timeout:20000});
 await fs.writeFile(path.join(dir,'saved.json'),JSON.stringify({id:spec.id,state:'saved'}),{flag:'wx',mode:0o600});
 }
 }
} finally {await context.close();}
