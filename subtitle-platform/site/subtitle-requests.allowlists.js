'use strict';
let subtitleRequests=[],subtitleUploading=false,showDeletedSubtitleRequests=false;
const requestedIntake=new URLSearchParams(location.search).get('request');
let focusedIntake=/^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(requestedIntake||'')?requestedIntake:null;
const requestStates={uploading:'上传未完成',pending:'待组长审批',approved:'已批准',rejected:'已驳回',withdrawn:'已撤回'};
const requestPanel=document.createElement('details');requestPanel.id='subtitle-request-panel';requestPanel.className='card collapsible-panel';
requestPanel.innerHTML=`<summary><span class="eyebrow">SUBTITLE REQUESTS</span> 字幕申请与审批</summary><p id="subtitle-request-sync" class="muted" role="status"></p><div class="section-heading"><div><div class="eyebrow">SUBTITLE REQUESTS</div><h2>字幕申请与审批</h2></div><button id="subtitle-request-refresh" type="button">刷新申请</button></div>
<p class="muted">组员上传登记 → 白名单自动批准（未在白名单时由组长手动批准）→ 自托管执行器自动领取 → 字幕自动回传 → 人工听校。登记和批准本身不会调用识别或翻译接口。</p>
<p class="muted">服务器按计划检查申请，领取时间取决于轮询安排和队列进度。可随时刷新申请查看状态，无需手动启动。原视频上传完成后按 7 天保留规则处理，执行中或待核对的素材暂缓清理。字幕与报告继续保留。</p>
<details><summary>登记字幕申请</summary><p class="muted">单视频不超过20分钟、1GB。每人最多3项待处理申请；上传中断不支持续传，可撤回后重传。等待审批时不生成云端执行任务。</p>
<form id="subtitle-request-form"><label>直播标题<input id="subtitle-request-title" required maxlength="125"></label><label>时间段<input id="subtitle-request-timestamp" required maxlength="40" placeholder="例如 01:00–21:00"></label><label>原视频<input id="subtitle-request-file" type="file" accept=".mp4,.mkv,.mov,.webm" required></label><label>申请说明<textarea id="subtitle-request-notes" maxlength="1000" rows="2" placeholder="字幕需求、注意事项"></textarea></label><button class="primary" type="submit">上传并提交审批</button><button id="subtitle-request-abort" type="button" hidden>停止上传</button><p id="subtitle-request-upload-status" role="status"></p></form></details>
<button id="subtitle-request-deleted" type="button">已删除申请</button><button id="subtitle-request-all" type="button" hidden>查看全部申请</button><div id="subtitle-request-list"></div><p id="subtitle-request-message" role="status"></p>`;
$('#cloud-panel').before(requestPanel);
const requestDialog=document.createElement('dialog');requestDialog.id='subtitle-approval-dialog';
requestDialog.innerHTML=`<form id="subtitle-approval-form"><h2>审批字幕申请</h2><p id="subtitle-approval-summary"></p><label>审批结论<select id="subtitle-approval-decision"><option value="approved">批准并生成执行任务</option><option value="rejected">驳回申请</option></select></label><div id="subtitle-approval-budget"><label>API 执行器<select id="subtitle-approval-worker"></select></label><label>视频时长上限（秒）<input id="subtitle-approval-seconds" type="number" min="1" max="1200" value="1200"></label><label>文字请求上限<input id="subtitle-approval-text" type="number" min="1" max="400" value="400"></label><label>千问识别请求上限<input id="subtitle-approval-qwen" type="number" min="1" max="40" value="40"></label><label><input id="subtitle-approval-consent" type="checkbox">我批准此申请在上述额度内调用接口；实际费用以供应商账单为准。</label><p class="muted">批准后由服务器定时领取。若素材授权过期，先核对原任务并尝试刷新授权，不要重复登记。</p></div><label>审批意见（批准/驳回都必填）<textarea id="subtitle-approval-note" rows="2" maxlength="300" required placeholder="写明批准理由或驳回原因"></textarea></label><div class="toolbar"><button id="subtitle-approval-close" type="button">返回</button><button class="primary" type="submit">确认审批</button></div><p id="subtitle-approval-message" role="status"></p></form>`;
document.body.append(requestDialog);
const requestDeleteDialog=document.createElement('dialog');requestDeleteDialog.id='request-delete-dialog';
requestDeleteDialog.innerHTML='<h2>删除字幕申请</h2><p id="request-delete-title"></p><p>删除申请记录后从列表隐藏，可在“已删除申请”中恢复。原视频仍按7天保留规则清理，字幕与报告不受影响。</p><div class="toolbar"><button id="request-delete-cancel" type="button">返回</button><button id="request-delete-confirm" type="button" class="danger">确认删除申请</button></div>';
document.body.append(requestDeleteDialog);let requestDeleteChoice=null;
function closeRequestDelete(confirmed=false){requestDeleteDialog.close();requestDeleteChoice?.(confirmed);requestDeleteChoice=null;}
function confirmRequestDelete(id){$('#request-delete-title').textContent=subtitleRequests.find(r=>r.id===id)?.stream_title||'已撤回申请';requestDeleteDialog.showModal();return new Promise(resolve=>{requestDeleteChoice=resolve;});}
$('#request-delete-cancel').onclick=()=>closeRequestDelete(false);$('#request-delete-confirm').onclick=()=>closeRequestDelete(true);
requestDeleteDialog.addEventListener('cancel',e=>{e.preventDefault();closeRequestDelete(false);});
let approvalRequest=null,requestUploadAbort=null;
function requestStatus(text){$('#subtitle-request-upload-status').textContent=text;}
// The panel shares one read across the board, timer and manual refresh.
// Changing a filter or completing a write invalidates the entire two-RPC read.
let requestEpoch=0, requestFlight=null, requestFailures=0, requestNextRead=0, requestLastSync=0;
const requestReadInterval=30000;
const requestRetryDelays=[60000,120000,240000];
function invalidateRequestList(){
 requestEpoch++;
 requestFailures=0;
 requestNextRead=0;
 requestLastSync=0;
}
function requestListVisible(){
 return requestPanel.open && document.visibilityState==='visible' && data?.me &&
  (typeof view==='undefined'||view==='board') && !requestDialog.open && !requestDeleteDialog.open;
}
function showRequestSync(note=''){
 const last=requestLastSync?'上次更新 '+new Date(requestLastSync).toLocaleString('zh-CN')+'。':'';
 $('#subtitle-request-sync').textContent=last+note;
}
function subtitleRequestHint(r){
 if(r.state==='pending'&&subtitleSourceExpired(r))return '原视频保留期已满，请撤回后重新上传申请。';
 if(r.state==='pending'&&typeof r.created_at==='string'&&Date.parse(r.created_at)+23*3600000<=Date.now())
  return '已超过自动审批的 23 小时时限。请组长核对原申请和素材授权，不要重复提交。';
 if(r.state==='approved'&&r.job_state==='queued')return '已进入服务器队列。请在云任务中核对进度，无需另行发送执行指令。';
 return CloudJobTools.requestHint(r);
}
function loadSubtitleRequests(automatic=false){
 if(!data?.me||(automatic&&(!requestListVisible()||subtitleUploading)))return Promise.resolve(false);
 const session=SessionFence.capture(),epoch=requestEpoch,deleted=showDeletedSubtitleRequests;
 const request=focusedIntake,member=data.me.id;
 const current=()=>epoch===requestEpoch && !session.signal?.aborted && data?.me?.id===member &&
  deleted===showDeletedSubtitleRequests && request===focusedIntake;
 if(requestFlight){
  if(requestFlight.epoch===epoch)return requestFlight.promise;
  // A mutation or filter switch needs the result of a *new* read, never a
  // pending pre-write snapshot. Wait for the old RPC before starting it.
  const resume=()=>current()&&loadSubtitleRequests(automatic);
  return requestFlight.promise.then(resume,resume);
 }
 const flight={epoch,started:Date.now()};
 requestFlight=flight;
 showRequestSync('正在刷新…');
 flight.promise=(async()=>{
  try{
   const response=deleted?await rpc('st_subtitle_requests_trash'):await rpc('st_subtitle_requests_view',{p_request:request});
   if(!current())return false;
   session.check();
   if(automatic&&(!requestListVisible()||subtitleUploading)){
    showRequestSync('已暂停自动刷新。');
    return false;
   }
   const rows=response.requests;
   const retention=rows.length?await rpc('st_source_retention_status',{p_requests:rows.map(r=>r.id)}):[];
   if(!current())return false;
   session.check();
   subtitleRequests=rows.map(r=>{
    const s=retention.find(s=>s.id===r.id);
    return {...r,source_delete_after:s?.delete_after,source_cleaned_at:s?.cleaned_at};
   });
   $('#subtitle-request-all').hidden=!request||deleted;
   $('#subtitle-request-deleted').textContent=deleted?'返回申请列表':'已删除申请';
   renderSubtitleRequests();
   requestLastSync=Date.now();
   requestNextRead=flight.started+requestReadInterval;
   requestFailures=0;
   showRequestSync();
   return true;
  }catch(error){
   if(!current())return false;
   const delay=requestRetryDelays[requestFailures++];
   requestNextRead=delay?Date.now()+delay:Infinity;
   showRequestSync(delay?'刷新失败，展开时将在 '+(delay/60000)+' 分钟后重试，也可手动刷新。':'自动刷新已暂停，请检查网络并手动刷新。');
   return false;
  }
 })().finally(()=>{if(requestFlight===flight)requestFlight=null;});
 return flight.promise;
}
function readRequestList(){return loadSubtitleRequests(false);}
function refreshChangedRequests(){invalidateRequestList();return readRequestList();}
function maybeReadRequests(onOpen=false){
 if(!requestListVisible()||subtitleUploading)return;
 if(requestFlight){
  if(onOpen&&requestFlight.epoch!==requestEpoch)return loadSubtitleRequests(true);
  if(Date.now()-requestFlight.started>=60000)showRequestSync('正在等待上一次刷新，请稍后再查看。');
  return;
 }
 if(Date.now()<requestNextRead)return;
 if(onOpen||!requestLastSync||requestFailures||(!showDeletedSubtitleRequests&&subtitleRequests.some(r=>['uploading','pending'].includes(r.state))))
  return loadSubtitleRequests(true);
}

function subtitleSourceExpired(r){return !!r.source_cleaned_at||!!(r.source_delete_after&&new Date(r.source_delete_after)<=new Date());}
$('#subtitle-request-deleted').onclick=()=>run(async()=>{showDeletedSubtitleRequests=!showDeletedSubtitleRequests;await refreshChangedRequests();},'#subtitle-request-message');
$('#subtitle-request-all').onclick=()=>run(async()=>{focusedIntake=null;await refreshChangedRequests();},'#subtitle-request-message');
function renderSubtitleRequests(){
 const owner=!!data?.me.owner;
 $('#subtitle-request-list').innerHTML=subtitleRequests.map(r=>`<article class="version" id="subtitle-request-${esc(r.id)}"><header><b>${esc(r.stream_title)}｜${esc(r.timestamp_label)}</b><span class="badge">${esc(requestStates[r.state])}</span></header><p class="muted">${esc(subtitleRequestHint(r))}</p><p>${esc(r.submitter)} · ${esc(r.declared_seconds)}秒 · ${esc(MediaFiles.bytes(r.byte_size))}</p><p class="muted">${esc(r.file_name)}${r.notes?' · '+esc(r.notes):''}</p>${r.review_note?'<p>审批意见：'+esc(r.review_note)+'</p>':''}${r.job_id?'<p>云任务：'+esc(cloudStates[r.job_state]||r.job_state)+'<br><small>'+esc(r.job_id)+'</small></p>':''}${r.source_delete_after?'<p class="muted">原视频：'+(r.source_cleaned_at?'已清理，字幕与报告继续保留。':subtitleSourceExpired(r)?'保留期已满，待检查时段清理；执行中或待核对任务暂缓。':'保留至 '+esc(new Date(r.source_delete_after).toLocaleString('zh-CN'))+'，之后在检查时段自动清理。')+'</p>':''}<small>申请 ${esc(r.id)} · ${esc(new Date(r.created_at).toLocaleString('zh-CN'))}</small><div class="toolbar">${(r.state==='withdrawn'||(owner&&r.state==='approved'&&['cancelled','failed','succeeded'].includes(r.job_state)))?'<button type="button" '+(r.deleted_at?'data-request-restore':'data-request-delete')+'="'+esc(r.id)+'">'+(r.deleted_at?'恢复申请':'删除申请')+'</button>':''}${owner&&showDeletedSubtitleRequests&&['withdrawn','rejected'].includes(r.state)&&!r.job_id?'<button type="button" data-request-purge="'+esc(r.id)+'">永久删除</button>':''}${owner&&r.state==='pending'&&!subtitleSourceExpired(r)?'<button type="button" data-request-review="'+esc(r.id)+'">审批申请</button>':''}${['uploading','pending'].includes(r.state)?'<button type="button" data-request-withdraw="'+esc(r.id)+'">撤回申请</button>':''}${owner?'<button type="button" data-request-packet="'+esc(r.id)+'">复制通知摘要</button>':''}${owner&&r.state==='approved'&&r.job_state==='queued'&&!subtitleSourceExpired(r)?'<button type="button" data-request-copy="'+esc(r.id)+'">复制备用执行指令</button><button type="button" data-request-refresh="'+esc(r.id)+'">刷新素材授权</button>':''}</div>${r.state==='approved'&&r.job_state==='queued'?'<p class="muted">素材授权到期：'+esc(new Date(r.source_expires_at).toLocaleString('zh-CN'))+'；服务器按计划领取，请勿重复启动。</p>':''}</article>`).join('')||empty(showDeletedSubtitleRequests?'暂无已删除申请。':'暂无字幕申请。');
 document.querySelectorAll('[data-request-delete],[data-request-restore]').forEach(b=>b.onclick=()=>run(async()=>{
  const deleting=!!b.dataset.requestDelete,id=b.dataset.requestDelete||b.dataset.requestRestore;
  const session=SessionFence.capture();if(deleting&&!await confirmRequestDelete(id))return;session.check();b.disabled=true;
  try{await rpc('st_subtitle_request_set_deleted',{p_request:id,p_deleted:deleting});session.check();await refreshChangedRequests();$('#subtitle-request-message').textContent=deleting?'申请已删除，可在“已删除申请”中恢复。':'申请已恢复到列表，原审批与云任务状态保持不变。';}
  finally{if(b.isConnected)b.disabled=false;}
 },'#subtitle-request-message'));
 document.querySelectorAll('[data-request-purge]').forEach(b=>b.onclick=()=>run(async()=>{
  const r=subtitleRequests.find(x=>x.id===b.dataset.requestPurge);
  if(!r||!confirm('永久删除后不可恢复，确定删除此申请？'))return;
  const title=prompt('请输入标题「'+r.stream_title+'」以确认永久删除：','');
  if(title!==r.stream_title&&title!==r.stream_title+'｜'+r.timestamp_label){$('#subtitle-request-message').textContent='标题不匹配，未删除。';return;}
  await rpc('st_subtitle_request_purge',{p_request:r.id,p_confirmation:title});
  await refreshChangedRequests();
  $('#subtitle-request-message').textContent='申请已永久删除。';
 },'#subtitle-request-message'));
 document.querySelectorAll('[data-request-review]').forEach(b=>b.onclick=()=>openSubtitleApproval(b.dataset.requestReview));
 document.querySelectorAll('[data-request-withdraw]').forEach(b=>b.onclick=()=>run(async()=>{
  if(!confirm('撤回此申请？已上传素材不会立即永久删除；撤回后不能继续审批。'))return;
  await rpc('st_subtitle_request_withdraw',{p_request:b.dataset.requestWithdraw});await refreshChangedRequests();
 },'#subtitle-request-message'));
 document.querySelectorAll('[data-request-copy]').forEach(b=>b.onclick=()=>run(async()=>{
  const packet=await rpc('st_subtitle_request_packet',{p_request:b.dataset.requestCopy});if(!packet.instruction)throw Error('任务尚未批准、已启动、素材授权过期或API 执行器不可用；请核对状态。');
  await navigator.clipboard.writeText(packet.instruction);$('#subtitle-request-message').textContent='已复制备用指令。服务器会自动领取，请勿重复执行。';
 },'#subtitle-request-message'));
 document.querySelectorAll('[data-request-packet]').forEach(b=>b.onclick=()=>run(async()=>{
  const packet=await rpc('st_subtitle_request_packet',{p_request:b.dataset.requestPacket});await navigator.clipboard.writeText(SubtitleRequestTools.notification({...packet,instruction:null}));$('#subtitle-request-message').textContent='通知摘要已复制，可人工转发。自动提醒以绑定群的机器人回执为准；必要时也可人工转发。';
 },'#subtitle-request-message'));
 document.querySelectorAll('[data-request-refresh]').forEach(b=>b.onclick=()=>run(async()=>{
  b.disabled=true;try{const r=subtitleRequests.find(x=>x.id===b.dataset.requestRefresh),sources=await signSubtitleSources(r);await rpc('st_subtitle_request_refresh',{p_request:r.id,p_sources:sources});invalidateRequestList();await load();$('#subtitle-request-message').textContent='已刷新素材授权；沿用同一个云任务和原批准额度，没有重置请求账本。';}finally{if(b.isConnected)b.disabled=false;}
 },'#subtitle-request-message'));
}
async function signSubtitleSources(r){
 const session=SessionFence.capture(),sources=[];
 for(const part of SubtitleRequestTools.sourceParts(r)){
  session.check();const signed=await request('/v1/storages/object/sign/subtitle-inputs/'+MediaFiles.objectPath(part.path),{expiresIn:86400});
  const url=new URL(signed.fullSignedURL||signed.signedURL,BASE);if(url.origin!==BASE)throw Error('素材授权地址不匹配');sources.push({...part,url:url.href});
 }session.check();return sources;
}
function openSubtitleApproval(id){
 const r=subtitleRequests.find(x=>x.id===id);if(!data?.me.owner||!r||r.state!=='pending')return;
 approvalRequest=r;$('#subtitle-approval-form').reset();$('#subtitle-approval-message').textContent='';$('#subtitle-approval-summary').textContent=r.submitter+' · '+r.stream_title+'｜'+r.timestamp_label+' · '+r.declared_seconds+'秒';
 $('#subtitle-approval-worker').innerHTML=cloudState.workers.filter(w=>w.active&&w.available!==false).map(w=>'<option value="'+esc(w.id)+'">'+esc(w.label)+'</option>').join('');
 $('#subtitle-approval-seconds').min=r.declared_seconds;syncSubtitleDecision();requestDialog.showModal();
}
function syncSubtitleDecision(){const approved=$('#subtitle-approval-decision').value==='approved';$('#subtitle-approval-budget').hidden=!approved;$('#subtitle-approval-budget').querySelectorAll('input,select').forEach(x=>{x.disabled=!approved;x.required=approved;});$('#subtitle-approval-note').required=!approved;}
$('#subtitle-approval-decision').onchange=syncSubtitleDecision;
$('#subtitle-approval-close').onclick=()=>requestDialog.close();
$('#subtitle-approval-form').onsubmit=e=>{e.preventDefault();const form=e.currentTarget;submitForm(form,async()=>{
 if(!approvalRequest)throw Error('请重新选择申请');const decision=$('#subtitle-approval-decision').value;
 const payload={p_request:approvalRequest.id,p_decision:decision,p_note:$('#subtitle-approval-note').value.trim()};
 if(!payload.p_note)throw Error('请填写审批意见（批准或驳回都必须填写）');
 if(decision==='approved'){
  if(!$('#subtitle-approval-consent').checked)throw Error('请先确认本次调用额度');
  Object.assign(payload,{p_worker:$('#subtitle-approval-worker').value,p_max_seconds:Number($('#subtitle-approval-seconds').value),p_max_text:Number($('#subtitle-approval-text').value),p_max_secondary:Number($('#subtitle-approval-qwen').value),p_sources:await signSubtitleSources(approvalRequest)});
  CloudLimits.validate({seconds:payload.p_max_seconds,text:payload.p_max_text,qwen:payload.p_max_secondary});
 }
 await rpc('st_subtitle_request_decide',payload);requestDialog.close();invalidateRequestList();await load();$('#subtitle-request-message').textContent=decision==='approved'?'已批准，等待服务器按计划领取。':'申请已驳回。';
 },'#subtitle-approval-message');};
async function subtitleVideoDuration(file,signal){
 return new Promise((resolve,reject)=>{
  const video=document.createElement('video'),url=URL.createObjectURL(file);let timer;
  const cleanup=()=>{clearTimeout(timer);signal?.removeEventListener('abort',abort);video.removeAttribute('src');video.load();URL.revokeObjectURL(url);};
  const finish=(error,value)=>{video.onloadedmetadata=video.onerror=null;cleanup();error?reject(error):resolve(value);};
  const abort=()=>finish(Error('上传已停止'));
  video.preload='metadata';video.onloadedmetadata=()=>{try{const seconds=SubtitleRequestTools.duration(video.duration);finish(null,seconds);}catch(error){finish(error);}};
  video.onerror=()=>finish(Error('浏览器无法读取视频时长，请使用可播放的 MP4/WebM 文件'));
  if(signal?.aborted){abort();return;}signal?.addEventListener('abort',abort,{once:true});timer=setTimeout(()=>finish(Error('读取视频时长超时，请检查文件格式')),15000);video.src=url;
 });
}
$('#subtitle-request-abort').onclick=()=>requestUploadAbort?.abort();
$('#subtitle-request-form').onsubmit=async e=>{
 e.preventDefault();if(subtitleUploading)return;const form=e.currentTarget,button=form.querySelector('button[type="submit"]'),session=SessionFence.capture();
 subtitleUploading=true;requestUploadAbort=new AbortController();const signal=AbortSignal.any([session.signal,requestUploadAbort.signal]);button.disabled=true;$('#subtitle-request-abort').hidden=false;let prepared=null,submitted=false;
 try{
  const file=$('#subtitle-request-file').files[0];if(!file||file.size<1||file.size>1073741824)throw Error('请选择1GB以内的原视频');
  requestStatus('正在读取视频时长和格式…');const seconds=await subtitleVideoDuration(file,signal),mime=MediaFiles.mime('clip',file.name,file.size,new Uint8Array(await file.slice(0,32).arrayBuffer()));
  const hash=await MediaFiles.hash(file,p=>requestStatus('校验视频 '+Math.round(p*100)+'%'),signal);session.check();if(signal.aborted)throw Error('上传已停止');
  prepared=await rpc('st_subtitle_request_prepare',{p_title:$('#subtitle-request-title').value.trim(),p_timestamp:$('#subtitle-request-timestamp').value.trim(),p_notes:$('#subtitle-request-notes').value.trim(),p_filename:file.name,p_mime:mime,p_size:file.size,p_sha256:hash,p_seconds:seconds});
  const sources=[];
  for(let i=0;i<prepared.part_count;i++){
   session.check();if(signal.aborted)throw Error('上传已停止');const part=file.slice(i*prepared.chunk_size,Math.min(file.size,(i+1)*prepared.chunk_size)),path=prepared.object_prefix+'/part-'+String(i).padStart(4,'0');
   requestStatus('上传视频 '+(i+1)+' / '+prepared.part_count+' 片…');
   const response=await fetch(BASE+'/v1/storages/object/subtitle-inputs/'+MediaFiles.objectPath(path),{method:'POST',signal,credentials:'omit',redirect:'error',headers:{Authorization:'Bearer '+token,'Content-Type':mime},body:part});session.check();if(!response.ok)throw Error('视频上传未完成（'+response.status+'）');
   const signed=await request('/v1/storages/object/sign/subtitle-inputs/'+MediaFiles.objectPath(path),{expiresIn:86400});session.check();const signedUrl=signed.fullSignedURL||signed.signedURL;if(!signedUrl)throw Error('素材签名失败（'+path+'）');sources.push({path,byte_size:part.size,url:signedUrl});
  }
  session.check();if(signal.aborted)throw Error('上传已停止');await rpc('st_subtitle_request_submit',{p_request:prepared.request_id,p_sources:sources});submitted=true;showDeletedSubtitleRequests=false;
  requestStatus('视频已登记，等待自动审批（白名单）或组长审批。尚未调用识别、翻译。');focusedIntake=null;form.reset();
  // The submit was acknowledged. A failed list read cannot undo that.
  invalidateRequestList();
  if(requestPanel.open)await readRequestList();
 }catch(error){if(session.signal.aborted)return;requestStatus((signal.aborted?'上传已停止。':error.message)+' 请刷新申请核对状态；不要立即重复上传。未完成申请可撤回后重传。');if(prepared&&!submitted&&!session.signal.aborted){invalidateRequestList();if(requestPanel.open)await readRequestList();}}
 finally{subtitleUploading=false;requestUploadAbort=null;button.disabled=false;$('#subtitle-request-abort').hidden=true;}
};
$('#subtitle-request-refresh').onclick=()=>readRequestList();
requestPanel.addEventListener('toggle',()=>maybeReadRequests(true));
document.addEventListener?.('visibilitychange',()=>maybeReadRequests(true));
if(focusedIntake)requestPanel.open=true;
const beforeRequestLoad=load;
load=async function(){await beforeRequestLoad();await maybeReadRequests(true);};
const beforeRequestLogout=logout;
logout=function(){
 invalidateRequestList();
 requestFlight=null;
 focusedIntake=null;
 requestPanel.open=false;
 showRequestSync();
 requestUploadAbort?.abort();requestDialog.close();closeRequestDelete(false);approvalRequest=null;subtitleRequests=[];showDeletedSubtitleRequests=false;$('#subtitle-request-list').replaceChildren();$('#subtitle-request-form').reset();requestStatus('');$('#subtitle-request-message').textContent='';beforeRequestLogout();};$('#logout').onclick=logout;
setInterval(()=>maybeReadRequests(),requestReadInterval);

async function renderAutoPolicyPanel(){
 const body=document.querySelector('#subtitle-auto-policy-body');
 if(!data?.me?.owner||!body||body.dataset.loaded)return;
 const session=SessionFence.capture();
 body.dataset.loaded='pending';
 try{
  const value=await rpc('st_subtitle_auto_policy_list');
  session.check();
  if(body.isConnected){renderAutoPolicy(value);body.dataset.loaded='yes';}
 }catch(error){
  if(body.isConnected){delete body.dataset.loaded;body.textContent=error.message;}
 }
}

function policyInteger(input,max,label){
 const text=input.value.trim();
 if(!/^\d+$/.test(text)||Number(text)>max)throw Error(label+'请填写 0 到 '+max+' 之间的整数');
 return Number(text);
}

// RPCs always use seconds. Expose any residual historical seconds explicitly,
// so saving an unrelated toggle never rounds or inflates a stored allowance.
function policyDurationField(seconds,global){
 const id=global?'id="auto-global-seconds"':'';
 const max=global?1440:120;
 if(!Number.isInteger(seconds)||seconds<0||seconds>max*60)throw Error('每日时长数据无效，请刷新后核对');
 const remainder=seconds%60;
 return `<input type="number" ${id} class="auto-seconds" min="0" max="${max}" step="1" aria-label="每天分钟" value="${Math.floor(seconds/60)}" style="width:6em">`
  +(remainder?` 分 <input type="number" class="auto-remainder" min="0" max="59" step="1" value="${remainder}" aria-label="额外秒数" style="width:5em"> 秒`:'');
}

function policyDurationSeconds(scope,max){
 const minutes=policyInteger(scope.querySelector('.auto-seconds'),max,'每天分钟');
 const extra=scope.querySelector('.auto-remainder');
 const seconds=minutes*60+(extra?policyInteger(extra,59,'额外秒数'):0);
 if(seconds>max*60)throw Error('每日时长不可超过 '+max+' 分钟');
 return seconds;
}

function renderAutoPolicy(value){
 const body=document.getElementById('subtitle-auto-policy-body');if(!body)return;
 const limits=value.limits||{enabled:true,daily_jobs:6,daily_seconds:7200};
 const archived=new Set((value.deleted||[]).map(m=>m.member_id));
 const rows=(value.members||[]).filter(m=>!archived.has(m.member_id)).map(m=>`<tr data-member="${esc(m.member_id)}">
  <td>${esc(m.name)}</td>
  <td><input type="checkbox" class="auto-enabled" ${m.enabled?'checked':''}></td>
  <td><input type="number" class="auto-jobs" min="0" max="10" value="${Number(m.daily_jobs)}" style="width:5em"></td>
  <td>${policyDurationField(m.daily_seconds,false)}</td>
  <td><button type="button" class="auto-save">保存</button><button type="button" class="auto-delete">移入回收站</button></td></tr>`).join('');
 const deleted=(value.deleted||[]).map(m=>`<article class="version"><header><b>${esc(m.name)}</b><span class="badge">已停用</span></header><p class="muted">移入回收站于 ${esc(new Date(m.deleted_at).toLocaleString('zh-CN'))} · 恢复后需重新勾选并保存才能启用</p><button type="button" data-auto-restore="${esc(m.member_id)}">恢复为停用</button></article>`).join('');
 body.innerHTML=`<p class="muted">自动审批只对勾选成员生效。按北京时间每天统计，超限的申请留在待审批列表。单条上限仍为 20 分钟 / 1 GiB。</p>
 <div class="toolbar" id="auto-global-toolbar" style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:8px">
  <label><input type="checkbox" id="auto-global-enabled" ${limits.enabled?'checked':''}> 总开关</label>
  <label>每日任务 <input type="number" id="auto-global-jobs" min="0" max="50" value="${Number(limits.daily_jobs)}" style="width:5em"></label>
  <div>每日分钟 ${policyDurationField(limits.daily_seconds,true)}</div>
  <button type="button" id="auto-global-save">保存全局限额</button>
 </div>
 <table class="table"><thead><tr><th>成员</th><th>启用</th><th>每天条数</th><th>每天分钟</th><th></th></tr></thead><tbody>${rows||'<tr><td colspan="5">没有可配置的成员</td></tr>'}</tbody></table>
 <details id="auto-policy-trash"><summary>已删除白名单（${(value.deleted||[]).length}）</summary>${deleted||'<p class="muted">暂无已删除白名单。</p>'}</details>
 <p id="subtitle-auto-policy-message" role="status" class="muted"></p>`;
 const save=(name,params,note='已保存。')=>saveAutoPolicy(body,name,params,note);
 body.querySelector('#auto-global-save').onclick=()=>save('st_subtitle_auto_limits_set',()=>({
  p_enabled:body.querySelector('#auto-global-enabled').checked,
  p_daily_jobs:policyInteger(body.querySelector('#auto-global-jobs'),50,'每日任务'),
  p_daily_seconds:policyDurationSeconds(body.querySelector('#auto-global-toolbar'),1440)
 }));
 body.querySelectorAll('tr[data-member]').forEach(row=>{
  const member=row.dataset.member;
  row.querySelector('.auto-save').onclick=()=>save('st_subtitle_auto_policy_set',()=>({
   p_member:member,p_enabled:row.querySelector('.auto-enabled').checked,
   p_daily_jobs:policyInteger(row.querySelector('.auto-jobs'),10,'每日任务'),
   p_daily_seconds:policyDurationSeconds(row,120)
  }));
  row.querySelector('.auto-delete').onclick=()=>{
   if(!confirm('将此成员移入自动审批白名单回收站并停用？恢复后需重新勾选启用。'))return;
   return save('st_subtitle_auto_policy_set_deleted',()=>({p_member:member,p_deleted:true}),'已停用并移入回收站。');
  };
 });
 body.querySelectorAll('[data-auto-restore]').forEach(button=>button.onclick=()=>
  save('st_subtitle_auto_policy_set_deleted',()=>({p_member:button.dataset.autoRestore,p_deleted:false}),'已恢复，仍为停用。'));
}

async function saveAutoPolicy(body,name,params,note){
 if(!data?.me?.owner||!body.isConnected||body.dataset.saving)return;
 const session=SessionFence.capture();
 const buttons=body.querySelectorAll('button');
 const message=text=>{body.querySelector('#subtitle-auto-policy-message').textContent=text;};
 let actionStarted=false,acknowledged=false;
 body.dataset.saving='yes';
 buttons.forEach(b=>b.disabled=true);
 try{
  const payload=params();
  session.check();
  actionStarted=true;
  message('正在保存…');
  await rpc(name,payload);
  acknowledged=true;
  session.check();
  if(!body.isConnected)return;
  const value=await rpc('st_subtitle_auto_policy_list');
  session.check();
  if(!body.isConnected)return;
  renderAutoPolicy(value);
  message(note);
 }catch(error){
  if(!body.isConnected||session.signal?.aborted)return;
  if(actionStarted){
   delete body.dataset.loaded;
   message(acknowledged?'保存成功，但列表刷新失败。请重新展开确认。':'尚未确认保存结果，请重新展开核对。'+error.message);
  }else message(error.message);
 }finally{
  delete body.dataset.saving;
  buttons.forEach(b=>b.disabled=false);
 }
}
