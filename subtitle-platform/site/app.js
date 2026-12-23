'use strict';
const BASE='https://example-env.api.tcloudbasegateway.com';
const $=s=>document.querySelector(s), esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const states={open:'待认领',claimed:'进行中',submitted:'待审核',approved:'已完成',archived:'已归档'},kinds={clip:'剪辑',translate:'翻译',timing:'时轴',proofread:'校对',encode:'压制',publish:'发布',cover:'封面',other:'其他'};
let token=null,expires=0,data=null,project=null,currentTask=null,detail=null,view='board',createMode='task';
function notify(message,error=false){$('#notice').textContent=message;$('#notice').classList.toggle('error',error)}
async function request(path,body,auth=true){const session=SessionFence.capture();if(auth&&(!token||Date.now()>expires)){logout();throw Error('登录已过期，请重新登录')}const r=await fetch(BASE+path,{method:'POST',signal:session.signal,credentials:'omit',cache:'no-store',headers:{'Content-Type':'application/json',...(auth?{Authorization:'Bearer '+token}:{})},body:JSON.stringify(body)});const text=await r.text();session.check();let value;try{value=text?JSON.parse(text):null}catch{throw Error('服务返回异常，请稍后重试')}if(!r.ok||value?.error){if(r.status===401&&auth)logout();throw Error(value?.error_description||value?.message||value?.error?.message||'请求未完成，请检查权限或稍后重试')}return value}
const rpc=(name,args={})=>request('/v1/rdb/rest/rpc/'+name,args);
function logout(){boardRevision++;boardProject=null;resetTaskPages();dismissTask();SessionFence.clear();token=null;expires=0;data=null;project=null;currentTask=null;detail=null;$('#identity').textContent='尚未登录';$('#logout').hidden=true;$('#workspace').hidden=true;$('#login').hidden=false;$('#guide-view').hidden=true;$('#task-dialog').close();$('#create-dialog').close();$('#login-form').reset();$('#tasks').replaceChildren();$('#credits').replaceChildren();$('#contributions').replaceChildren();$('#member-list').replaceChildren();$('#versions').replaceChildren();$('#reviews').replaceChildren();$('#review-queue').replaceChildren();$('#project').replaceChildren();$('#stats').replaceChildren();$('#project-heading').textContent='每一份交付，都值得被看见。';$('#delivery-form').reset();$('#review-form').reset();notify('已退出本页，请使用开通的成员账号重新登录。')}
function who(id){return data?.members.find(m=>m.id===id)?.display_name||(data?.me.id===id?data.me.display_name:'成员')}
function switchView(next){if(view!==next)dismissTask();view=next;document.querySelectorAll('nav button').forEach(b=>b.classList.toggle('active',b.dataset.view===view));$('#heading').textContent={board:'任务工作台',credits:'贡献与积分',members:'成员管理',guide:'使用说明'}[view];$('#guide-view').hidden=view!=='guide';$('#login').hidden=!!token||view==='guide';$('#workspace').hidden=!token||view==='guide';for(const n of ['board','credits','members'])$('#'+n+'-view').hidden=view!==n}
document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>switchView(b.dataset.view));$('#logout').onclick=logout;
$('#login-form').onsubmit=async e=>{e.preventDefault();const form=e.currentTarget,button=form.querySelector('button');button.disabled=true;const f=new FormData(form);try{notify('正在登录并核对成员权限…');const s=await request('/auth/v1/signin',{username:f.get('username'),password:f.get('password')},false);form.reset();if(!s?.access_token)throw Error('未取得登录会话');token=s.access_token;expires=Date.now()+(Number(s.expires_in)||7200)*1000;await load();$('#logout').hidden=false;switchView('board');notify('已连接开发环境。提交、认领和审核会写入项目记录。')}catch(err){token=null;expires=0;form.reset();notify(err.message,true)}finally{button.disabled=false}};
// Only the latest request may bind a board to the selected project.
let boardRevision=0, boardProject=null;
let taskPage=null;
function pageControls(status=''){
 const panel=$('#task-pagination');
 if(!panel)return; // A cached copy of the previous HTML has no page controls.
 panel.hidden=!taskPage?.cursor&&!status;
 $('#load-more-tasks').hidden=!taskPage?.cursor;
 $('#load-more-tasks').disabled=!!taskPage?.pending;
 $('#task-page-message').textContent=status;
}
function resetTaskPages(){
 taskPage=null;
 pageControls();
}
if($('#load-more-tasks'))$('#load-more-tasks').onclick=loadMoreTasks;
async function loadMoreTasks(){
 const page=taskPage,board=data;
 if(!page?.cursor||page.pending||!token||view!=='board'||$('#task-dialog').open||
    page.revision!==boardRevision||boardProject!==project||page.project!==project||page.actor!==board?.me?.id)return;
 const session=SessionFence.capture(),pending={},after=page.cursor;
 page.pending=pending;
 const current=()=>page===taskPage&&page.pending===pending&&board===data&&page.revision===boardRevision&&
   boardProject===project&&page.project===project&&page.actor===data?.me?.id&&view==='board'&&
   !session.signal?.aborted&&!$('#task-dialog').open;
 pageControls('正在加载更多任务…');
 let status='';
 try{
  const part=await rpc('st_board_page',{p_project:page.project,p_after:after,p_pinned:page.pinned});
  if(!current())return;
  session.check();
  const rows=part?.tasks,cursor=part?.task_cursor;
  if(part?.project_id!==page.project||part.after!==after||part.member_id!==page.actor||
     part.owner!==board.me.owner||part.can_review!==board.can_review||part.can_manage!==board.can_manage||
     !Array.isArray(rows)||rows.length>200||rows.some(t=>!t?.id||t.project_id!==page.project||t.deleted_at!=null||
       typeof t.title!=='string'||!Object.hasOwn(states,t.state))||
     new Set(rows.map(t=>t.id)).size!==rows.length||
     (cursor!==null&&(rows.length!==200||cursor!==rows.at(-1).id||page.seen.has(cursor))))
   throw Error('分页信息不一致');
  // Opening a task via My Work may already have brought it into the board.
  const known=new Set(board.tasks.map(t=>t.id));
  const extra=rows.filter(t=>!known.has(t.id));
  board.tasks.push(...extra);
  page.cursor=cursor;
  if(cursor)page.seen.add(cursor);
  board.tasks_have_more=!!cursor;
  const reviews=board.tasks.filter(t=>t.state==='submitted').length;
  board.has_more=board.review_total>reviews;
  status='已载入 '+board.tasks.length+' 项。'+(cursor?'搜索和筛选仅限已载入任务。':
    board.tasks.length!==board.task_total||reviews!==board.review_total?'项目有变化，请刷新核对总数。':'已载入全部任务。');
  renderTasks();
 }catch{
  if(current())status='无法加载更多任务，请检查项目权限或刷新看板后重试。';
 }finally{
  if(page===taskPage&&page.pending===pending){
   page.pending=null;
   pageControls(status);
  }
 }
}
async function load(){
 const revision=++boardRevision, requested=project, session=SessionFence.capture();
 resetTaskPages();
 const current=()=>revision===boardRevision && requested===project && !session.signal?.aborted;
 if(boardProject!==requested){
  dismissTask();
  if($('#task-dialog').open)$('#task-dialog').close();
  for(const id of ['tasks','review-queue','stats','member-list','assign-member'])$('#'+id).replaceChildren();
  $('#review-count').textContent='—';
  $('#project-heading').textContent='正在加载项目…';
  $('#delete-project').hidden=true;
  $('#new-task').hidden=true;
  $('#admin-forms').hidden=true;
 }
 let selected=requested;
 let next=await rpc('st_board',{p_project:selected});
 if(!current())return;
 if(!selected&&next.projects.length){
  selected=next.projects[0].id;
  next=await rpc('st_board',{p_project:selected});
  if(!current())return;
 }
 session.check();
 if(!next.me || next.tasks.some(t=>t.project_id!==selected))throw Error('项目数据不一致，请刷新后重试');
 project=boardProject=selected;
 data=next;
 // Capture the original boundary and pinned old reviews before a task dialog
 // can reorder the array. A pre-080 board never advertises a cursor.
 if(next.tasks_have_more===true&&next.task_cursor&&next.task_cursor===next.tasks[199]?.id&&next.tasks.length<=400){
  taskPage={revision,project:selected,actor:next.me.id,cursor:next.task_cursor,seen:new Set([next.task_cursor]),
   pinned:next.tasks.slice(200).map(t=>t.id),pending:null};
  pageControls('搜索和筛选仅限已载入任务。');
 }
 $('#identity').textContent=data.me.display_name+(data.me.owner?' · 组长':'');
 $('#project').innerHTML='<option value="">请选择项目</option>'+data.projects.map(p=>`<option value="${esc(p.id)}">${esc(p.title)}</option>`).join('');
 $('#project').value=project||'';
 $('#new-project').hidden=!data.me.owner;
 $('#new-task').hidden=!project;
 $('#admin-forms').hidden=!data.me.owner;
 render();
}
$('#refresh').onclick=()=>run(load);$('#project').onchange=()=>{project=$('#project').value||null;run(load)};$('#search').oninput=renderTasks;$('#filter').onchange=renderTasks;
function boardCount(state,tasks){
 const loaded=tasks.filter(t=>t.state===state).length;
 const n=data.task_counts?.[state]??(state==='submitted'?data.review_total:undefined);
 return Number.isSafeInteger(n)&&n>=loaded?n:loaded;
}
function render(){const t=data.tasks;$('#stats').innerHTML=[['待认领',boardCount('open',t)],['进行中',boardCount('claimed',t)],['待审核',boardCount('submitted',t)],['已完成',boardCount('approved',t)]].map(([label,n])=>`<div class="stat"><span>${label}</span><b>${n.toString().padStart(2,'0')}</b></div>`).join('');renderTasks();const sums=new Map();for(const e of data.points)sums.set(e.member_id,(sums.get(e.member_id)||0)+e.points);$('#credits').innerHTML=[...sums].sort((a,b)=>b[1]-a[1]).map(([id,n])=>`<div class="row"><b>${esc(who(id))}</b><span>${n} 分</span></div>`).join('')||empty('尚无积分记录，审核后会显示在这里。');$('#contributions').innerHTML=data.contributions.map(c=>`<div class="row"><div><b>${esc(who(c.member_id))} · ${esc(kinds[c.contribution_kind])}</b><p>${esc(c.human_work_description)}</p><small>凭证 ${esc(c.id)}<br>版本 ${esc(c.delivery_id)} · 审核 ${esc(c.review_id)}</small></div><span>${data.revocations.some(r=>r.contribution_id===c.id)?'已撤销':'已核验'}</span></div>`).join('')||empty('尚无已核验贡献。');$('#member-list').innerHTML=data.members.map(m=>`<div class="row"><b>${esc(m.display_name)}</b><span>${esc({lead:'项目负责人',reviewer:'审核',contributor:'成员'}[m.project_role]||'未分配到当前项目')}</span></div>`).join('')||empty('当前项目尚无成员。');$('#assign-member').innerHTML=data.members.map(m=>`<option value="${esc(m.id)}">${esc(m.display_name)}</option>`).join('')}
function empty(t){return `<div class="empty">${esc(t)}</div>`}
function renderTasks(){
 if(!data||boardProject!==project)return;
 const search=$('#search').value.trim().toLowerCase(),filter=$('#filter').value;
 const tasks=data.tasks.filter(t=>(!filter||t.state===filter)&&t.title.toLowerCase().includes(search));
 $('#project-heading').textContent=data.projects.find(p=>p.id===project)?.title||'每一份交付，都值得被看见。';
 if(data.tasks_have_more===true && Number.isSafeInteger(data.task_total) && data.task_total>data.tasks.length){
  $('#project-heading').textContent+=`（共 ${data.task_total} 项，已载入 ${data.tasks.length} 项，当前筛选仅限已载入任务）`;
 }
 $('#tasks').innerHTML=tasks.map(t=>{const claim=data.claims.find(c=>c.task_id===t.id),name=claim?who(claim.member_id):'等待认领';return `<tr><td><div class="task-name"><span class="task-mark" aria-hidden="true">${esc(({translate:'译',clip:'剪',timing:'轴',proofread:'校',encode:'压',cover:'图',publish:'发'})[t.kind]||'字')}</span><div><button class="task-title" data-task="${esc(t.id)}">${esc(t.title)}</button><p class="task-description">${esc(t.description||'暂无任务说明')}</p></div></div></td><td><span class="kind-label">${esc(kinds[t.kind]||'其他')}</span></td><td><span class="assignee"><span class="avatar" aria-hidden="true">${esc(claim?name.slice(0,1):'—')}</span>${esc(name)}</span></td><td><span class="badge ${esc(t.state)}">${esc(states[t.state]||t.state)}</span></td><td><button class="task-open" data-task="${esc(t.id)}" aria-label="查看任务 ${esc(t.title)}">查看 →</button></td></tr>`}).join('')||`<tr><td colspan="5">${empty(project?'暂无符合条件的任务。':'由组长创建项目并分配成员后，即可开始协作。')}</td></tr>`;
 const queue=data.tasks.filter(t=>t.state==='submitted');
 const reviewTotal=boardCount('submitted',data.tasks);
 const partial=data.has_more===true||reviewTotal>queue.length;
 $('#review-count').textContent=reviewTotal;
 $('#review-queue').innerHTML=queue.slice(0,8).map(t=>`<button class="queue-item" data-task="${esc(t.id)}"><span class="queue-type">${esc(kinds[t.kind]||'任务')}<span>待审核 ↗</span></span><strong>${esc(t.title)}</strong><span class="queue-detail">打开交付版本与审核记录 →</span></button>`).join('')||(partial?'<p>还有待审核任务，请刷新后查看。</p>':'<div class="queue-empty"><span aria-hidden="true">✓</span><strong>审核队列已清空</strong><p>有任务提交后，会显示在这里。</p></div>');
 if(partial)$('#review-queue').insertAdjacentHTML('beforeend',
  `<p class="muted">待审核共 ${reviewTotal} 项，本页载入 ${queue.length} 项。${taskPage?.cursor?'点击“加载更多任务”继续查看。':'请刷新项目核对。'}</p>`);
 if(queue.length>8)$('#review-queue').insertAdjacentHTML('beforeend',`<button id="show-reviews" class="all-reviews">${partial?'查看本页':'查看全部'} ${queue.length} 项 →</button>`);
 if($('#show-reviews'))$('#show-reviews').onclick=()=>{$('#filter').value='submitted';$('#search').value='';renderTasks()};
 document.querySelectorAll('[data-task]').forEach(el=>{el.onclick=()=>run(()=>openTask(el.dataset.task))});
}
async function run(fn,target='#notice'){try{await fn()}catch(e){if(target==='#notice')notify(e.message,true);else $(target).textContent=e.message}}
// One ticket spans the task context, detail RPC, renderer and publication panel.
// A new selection invalidates the old form before either request starts.
let taskTicket=null, reviewBinding=null;
const pendingReviews=new Set();
function dismissTask(){
 if(taskPage?.pending){
  taskPage.pending=null;
  pageControls();
 }
 taskTicket=null;
 reviewBinding=null;
 currentTask=null;
 detail=null;
 $('#review-form').hidden=true;
 $('#delivery-form').hidden=true;
 $('#delete-task').hidden=true;
 $('#task-actions').replaceChildren();
 $('#versions').replaceChildren();
 $('#reviews').replaceChildren();
 document.getElementById?.('oa-draft-panel')?.remove();
}
function beginTask(id){
 if(typeof mediaBusy!=='undefined'&&mediaBusy)throw Error('请等待上传完成，或先取消上传');
 if(!id||!project||project!==boardProject||!data?.me?.id)throw Error('请等待项目加载完成后再打开任务');
 dismissTask();
 const session=SessionFence.capture(), board=data, revision=boardRevision;
 const ticket=Object.freeze({id,projectId:project,actor:data.me.id,
  active:()=>taskTicket===ticket && board===data && revision===boardRevision &&
    ticket.projectId===project && ticket.actor===data?.me?.id && view==='board' && !session.signal?.aborted,
  check:()=>session.check()
 });
 taskTicket=ticket;
 $('#task-title').textContent='正在加载任务…';
 $('#task-description').textContent='';
 $('#dialog-message').textContent='';
 return ticket;
}
function matchesTask(row,ticket){
 return row?.task_id===ticket.id && row.project_id===ticket.projectId;
}
async function openTask(id,ticket=beginTask(id)){
 if(!ticket.active()||ticket.id!==id)return false;
 const task=data.tasks.find(t=>t.id===id);
 if(!task||task.project_id!==ticket.projectId)throw Error('任务已被删除或不在当前项目');
 const response=await rpc('st_task_detail',{p_task:id});
 if(!ticket.active())return false;
 ticket.check();
 if(!response.deliveries.every(d=>matchesTask(d,ticket))||!response.reviews.every(r=>matchesTask(r,ticket)))
  throw Error('交付记录与任务不一致，请刷新后重新打开');
 currentTask=task;
 detail=response;
 renderTaskDetails(id);
 $('#delivery-form .primary').disabled=false;
 const latest=detail.deliveries[0];
 if(latest?.id && latest.submitted_by && data.can_review && task.state==='submitted' && latest.submitted_by!==ticket.actor){
  reviewBinding=Object.freeze({ticket,deliveryId:latest.id,version:latest.version_no});
  $('#review-form').hidden=false;
 }
 if(!$('#task-dialog').open)$('#task-dialog').showModal();
 return ticket;
}
openTask.begin=beginTask;
function renderTaskDetails(id){$('#task-title').textContent=currentTask.title;$('#task-description').textContent=currentTask.description;$('#dialog-message').textContent='';$('#delivery-form').reset();$('#review-form').reset();const claim=data.claims.find(c=>c.task_id===id),mine=claim?.member_id===data.me.id;$('#task-actions').replaceChildren();if(currentTask.state==='open')action('认领任务',()=>rpc('st_claim_task',{p_task:id}));if(currentTask.state==='claimed'&&(mine||data.can_manage))action('释放认领',()=>rpc('st_release_task',{p_task:id}));$('#delivery-form').hidden=!(mine&&['claimed','submitted'].includes(currentTask.state))&&!(data.can_manage&&currentTask.state==='open');$('#delivery-source').querySelector('[value="codex"]').hidden=!data.can_manage||currentTask.state!=='open';$('#delivery-source').value=currentTask.state==='open'?'codex':'manual';$('#versions').innerHTML=detail.deliveries.map(d=>{const file=SubtitleFiles.prepare(d.content_text);return `<section class="version"><header><b>V${d.version_no} · ${d.source==='manual'?'人工版本':'Codex 初稿'}</b><button data-download="${esc(d.id)}">${esc(file.label)}</button>${file.originalExtension?`<button data-original="${esc(d.id)}">下载原 ${esc(file.format)}</button>`:''}</header><p class="muted">${esc(file.notice)}</p><p>${esc(who(d.submitted_by))} · ${esc(new Date(d.created_at).toLocaleString('zh-CN'))}</p><p>${esc(d.notes)}</p><pre>${esc(d.content_text||'此版本引用文件')}</pre><div class="hash">SHA-256（保存正文） ${esc(d.content_sha256)}</div></section>`}).join('')||empty('还没有交付版本。');$('#reviews').innerHTML=detail.reviews.map(r=>`<div class="version"><b>${esc(who(r.reviewer_id))} · ${r.decision==='approved'?'审核通过':'退回修改'}</b><p>${esc(r.feedback)}</p></div>`).join('')||empty('尚无审核记录。');document.querySelectorAll('[data-download]').forEach(b=>b.onclick=()=>downloadDelivery(b.dataset.download));document.querySelectorAll('[data-original]').forEach(b=>b.onclick=()=>downloadDelivery(b.dataset.original,true));}
function downloadDelivery(id,original=false){const d=detail.deliveries.find(x=>x.id===id);if(!d)return;const file=SubtitleFiles.prepare(d.content_text),extension=original?(file.originalExtension||file.extension):file.extension,content=original?d.content_text:file.content,url=URL.createObjectURL(new Blob([content],{type:'text/plain;charset=utf-8'})),a=document.createElement('a');a.href=url;a.download=SubtitleFiles.filename(currentTask.title,d.version_no,extension);a.click();setTimeout(()=>URL.revokeObjectURL(url),1000)}
function action(label,fn){
 const ticket=taskTicket,b=document.createElement('button');b.textContent=label;
 b.onclick=()=>run(async()=>{
  if(!ticket?.active()||b.disabled)return;
  b.disabled=true;
  try{await fn();await refreshOpenTask(ticket);}finally{b.disabled=false;}
 },'#dialog-message');
 $('#task-actions').append(b);
}
$('#task-dialog').onclose=()=>{if(!$('#task-dialog').open)dismissTask();};
$('#close-task').onclick=()=>{dismissTask();$('#task-dialog').close();};
$('#subtitle-file').onchange=async e=>{const ticket=taskTicket,f=e.target.files[0];if(!ticket?.active()||!f)return;if(f.size>1500000){$('#dialog-message').textContent='字幕文件过大，请限制在 1.5 MB 内。';return}if(!/\.(srt|ass|ssa|vtt|txt)$/i.test(f.name)){$('#dialog-message').textContent='请使用字幕文本格式。';return}try{const bytes=new Uint8Array(await f.arrayBuffer());const encoding=bytes[0]===255&&bytes[1]===254?'utf-16le':bytes[0]===254&&bytes[1]===255?'utf-16be':'utf-8';const text=new TextDecoder(encoding,{fatal:true}).decode(bytes);if(/\.ass$/i.test(f.name)&&!SubtitleFiles.assText(text))throw Error('ASS 文件不完整，请从字幕编辑器另存完整 ASS 文件后重试');if(!ticket.active())return;$('#delivery-content').value=text;$('#dialog-message').textContent=SubtitleFiles.prepare(text).notice;}catch(err){if(!ticket.active())return;e.target.value='';$('#dialog-message').textContent=err instanceof TypeError?'文件编码无法识别，请另存为 UTF-8 后重新导入，正文未替换。':err.message}};
// Pending text requests survive reopening a task and, when available, a
// same-tab reload. Store only a scoped digest and UUID, never form contents.
const textRequests=new Map(), sendingText=new WeakSet();
function textRequestKey(ticket,args){
 return 'st_submit:'+sha256(JSON.stringify([BASE,ticket.actor,ticket.projectId,args]));
}
function pendingTextRequest(key){
 if(textRequests.has(key))return textRequests.get(key);
 try{return sessionStorage.getItem(key);}catch{return null;}
}
function rememberTextRequest(key,id){
 if(id)textRequests.set(key,id);else textRequests.delete(key);
 try{if(id)sessionStorage.setItem(key,id);else sessionStorage.removeItem(key);}catch{/* In-memory retries only. */}
}
$('#delivery-form').onsubmit=async e=>{
 e.preventDefault();
 const ticket=taskTicket,form=e.currentTarget;
 if(!ticket?.active()||!$('#task-dialog').open||form.hidden||sendingText.has(ticket))return;
 const button=$('#delivery-form .primary'),message=$('#dialog-message');
 sendingText.add(ticket);
 button.disabled=true;
 let requestId,saved=false,legacy=false;
 try{
  const f=new FormData(form);
  const args={p_task:ticket.id,p_content:f.get('content'),p_source:f.get('source'),p_notes:f.get('notes'),p_model:f.get('model')};
  const key=textRequestKey(ticket,args),prior=pendingTextRequest(key);
  const supported=detail.submit_once===true;
  if(prior&&!supported)throw Error('上次提交未确认，当前服务不支持安全重试。请核对交付记录，暂勿重发。');
  const same=detail.deliveries.find(d=>d.submitted_by===ticket.actor&&d.source===args.p_source&&d.content_text===args.p_content);
  if(!prior&&same&&!window.confirm('正文与自己的 V'+same.version_no+' 相同。确认仍要创建一个新版本吗？'))return;
  ticket.check();
  if(supported){
   requestId=prior||crypto.randomUUID();
   rememberTextRequest(key,requestId);
   args.p_request=requestId;
  }
  // Never fall back to a second write on timeout or a malformed response.
  legacy=!supported;
  const delivery=await rpc(supported?'st_submit_once':'st_submit',args);
  if(supported&&(typeof delivery!=='string'||!/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(delivery)))
   throw Error('服务未返回交付编号');
  saved=true;
  if(!ticket.active())return;
  const opened=await refreshOpenTask(ticket);
  if(!opened?.active?.()||!$('#task-dialog').open)return;
  if(supported&&!detail.deliveries.some(d=>d.id===delivery&&d.submitted_by===ticket.actor)){
   message.textContent='已收到回执，列表中尚未找到对应交付。请刷新核对，原样重试会复用请求编号。';
   return;
  }
  if(requestId&&pendingTextRequest(key)===requestId)rememberTextRequest(key,null);
  message.textContent='已确认交付版本。';
 }catch(err){
  if(taskTicket!==ticket||!$('#task-dialog').open||(!saved&&!ticket.active()))return;
  message.textContent=saved?'交付已保存，刷新失败，请重新打开任务核对。':
   err.message+(requestId?'。如未收到回执，原样再次提交会复用请求编号。更改任一字段将发起新提交。':
    legacy?'。旧版服务无法识别重试，请先核对交付记录。':'');
 }finally{
  sendingText.delete(ticket);
  if(taskTicket===ticket)button.disabled=false;
 }
};
function reviewCurrent(binding){
 if(!binding||binding!==reviewBinding||!binding.ticket.active()||!$('#task-dialog').open||$('#review-form').hidden)return false;
 const {ticket,deliveryId,version}=binding, latest=detail?.deliveries?.[0];
 return data.can_review && currentTask?.id===ticket.id && currentTask.project_id===ticket.projectId &&
  currentTask.state==='submitted' && matchesTask(latest,ticket) && latest.id===deliveryId &&
  latest.version_no===version && latest.submitted_by && latest.submitted_by!==ticket.actor;
}
$('#review-form').onsubmit=e=>{
 e.preventDefault();
 const binding=reviewBinding;
 if(!reviewCurrent(binding)){
  $('#dialog-message').textContent='任务或交付版本已变化，请重新打开后审核。';
  return;
 }
 const {ticket,deliveryId}=binding;
 if(pendingReviews.has(deliveryId))return;
 pendingReviews.add(deliveryId);
 return submitForm(e.currentTarget,async f=>{
  if(!reviewCurrent(binding))return;
  ticket.check();
  try{
   await rpc('st_review',{p_delivery:deliveryId,p_decision:f.get('decision'),p_feedback:f.get('feedback'),p_points:Number(f.get('points')),p_human_work:f.get('work')});
  }catch(err){
   if(reviewCurrent(binding))throw err;
   return;
  }
  if(!reviewCurrent(binding))return;
  reviewBinding=null;
  $('#review-form').hidden=true;
  await refreshOpenTask(ticket,'审核结果已保存。');
 },'#dialog-message').finally(()=>pendingReviews.delete(deliveryId));
};
async function refreshOpenTask(ticket,message){
 if(!ticket?.active()||!$('#task-dialog').open)return;
 const paged=!!taskPage;
 const unavailable=expected=>{
  if(taskTicket!==expected||project!==ticket.projectId||!$('#task-dialog').open)return;
  dismissTask();
  $('#task-dialog').close();
  notify('操作已提交，无法重新打开任务，请刷新项目核对。',true);
 };
 try{await load();}catch(err){
  if(!paged)throw err;
  unavailable(ticket);
  return;
 }
 if(taskTicket!==ticket||project!==ticket.projectId||!$('#task-dialog').open)return;
 if(data?.me?.id!==ticket.actor){unavailable(ticket);return;}
 ticket.check();
 // The refreshed 077 window may no longer include the task. The existing
 // work-context RPC can reopen it, but a denied/removed task must stay closed.
 const opening=openTask(ticket.id),refreshing=taskTicket;
 let opened;
 try{opened=await opening;}catch{unavailable(refreshing);return;}
 if(message&&opened?.active?.()&&$('#task-dialog').open)$('#dialog-message').textContent=message;
 return opened;
}
async function submitForm(form,fn,target='#notice'){const buttons=[...form.querySelectorAll('button')];buttons.forEach(b=>b.disabled=true);try{await fn(new FormData(form))}catch(e){if(target==='#notice')notify(e.message,true);else $(target).textContent=e.message}finally{buttons.forEach(b=>b.disabled=false)}}
function create(mode){createMode=mode;$('#create-form').reset();$('#create-message').textContent='';$('#create-title').textContent=mode==='project'?'创建项目':'发起任务';$('#kind-label').hidden=mode==='project';$('#create-dialog').showModal()}
$('#new-project').onclick=()=>create('project');$('#new-task').onclick=()=>create('task');$('#cancel-create').onclick=()=>$('#create-dialog').close();$('#create-form').onsubmit=e=>{e.preventDefault();submitForm(e.currentTarget,async f=>{if(createMode==='project')project=await rpc('st_create_project',{p_title:f.get('title'),p_description:f.get('description')});else await rpc('st_create_task',{p_project:project,p_title:f.get('title'),p_description:f.get('description'),p_kind:f.get('kind')});await load();$('#create-dialog').close()},'#create-message')};
$('#enroll-form').onsubmit=e=>{e.preventDefault();const form=e.currentTarget;submitForm(form,async f=>{await rpc('st_enroll_member',{p_subject:f.get('subject').trim(),p_name:f.get('name').trim()});form.reset();await load();notify('成员已开通，请继续分配项目权限。')})};$('#assign-form').onsubmit=e=>{e.preventDefault();submitForm(e.currentTarget,async f=>{if(!project)throw Error('请先选择项目');await rpc('st_assign_member',{p_project:project,p_member:f.get('member'),p_role:f.get('role')});await load();notify('项目权限已更新。')})};

// Do not restore an authenticated view from the browser's back/forward cache.
window.addEventListener('pageshow',event=>{if(event.persisted)logout();});
