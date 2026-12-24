'use strict';
(() => {
 const previous = openTask;
 let generation = 0;
 const names = {uploading:'等待完成上传',queued:'已排队',processing:'服务器处理中',saved:'已保存草稿',needs_check:'需要核对，未自动重传'};
 openTask = async function(id) {
  const ticket = ++generation;
  document.getElementById('oa-draft-panel')?.remove();
  const opened = await previous(id);
  if(ticket !== generation || !opened?.active?.() || currentTask?.id !== id) return false;
  if(currentTask.kind !== 'publish') return opened;
  const session = SessionFence.capture();
  const view = await rpc('st_draft_view',{p_task:id});
  session.check();
  if(ticket !== generation || !opened.active() || currentTask?.id !== id) return false;
  if(!view.allowed) return opened;
  const panel = document.createElement('section');
  panel.id='oa-draft-panel'; panel.className='version';
  panel.innerHTML='<h3>B 站成品投稿</h3><p>目标账号：咕噜咕噜灯塔字幕组。上传后在这里查看服务器的投稿页截图。核对后点击发布，服务器才会正式投稿。</p><form><label>稿件标题<input name="title" maxlength="80" required></label><label>稿件简介<textarea name="description" maxlength="2000" required></textarea></label><label>投稿标签（最多 10 个，用逗号分隔）<input name="tags" placeholder="例如：龍巻ちせ，中文字幕"></label><label>自定义封面（可选，JPG 或 PNG）<input name="cover" type="file" accept="image/jpeg,image/png"></label><label>转载来源链接<input type="url" name="source" placeholder="https://" maxlength="1024" required></label><p>分区：娱乐　创作声明：内容为转载</p><label>成品视频（MP4，最多 1 GiB）<input name="video" type="file" accept=".mp4,video/mp4" required></label><button>上传并准备复核</button></form><p role="status"></p><ul></ul><button type="button" class="refresh">刷新投稿状态</button>';
  $('#task-actions').after(panel);
  const form=panel.querySelector('form'), status=panel.querySelector('[role=status]');
  form.elements.title.value=currentTask.title.slice(0,80);
  const mine=data.claims.some(c=>c.task_id===id && c.member_id===data.me.id);
  form.hidden=!mine || ['approved','archived'].includes(currentTask.state);
  if(!mine)status.textContent='请先认领此发布任务。';
  const summary=document.createElement('p');
  summary.className='muted';panel.querySelector('ul').before?.(summary);
  function render(items){
   summary.textContent=typeof CloudJobTools==='undefined'?'':(CloudJobTools.queueNote?.(items,'draft')||'');
   summary.hidden=!summary.textContent;
   panel.querySelector('ul').replaceChildren(...items.map(item=>{
    const li=document.createElement('li'); li.textContent=item.title+' · '+names[item.state];if(item.state==='saved'){
     const load=document.createElement('button');load.type='button';load.textContent='查看投稿页与发布状态';li.append(' ',load);
     load.onclick=()=>run(async()=>{
      const review=await rpc('st_submission_review',{p_id:item.id});session.check();
      if(!opened.active()||!li.isConnected||!$('#task-dialog').open)return;
      li.querySelector('.review')?.remove();const block=document.createElement('div');block.className='review';li.append(block);
      const labels={review:'待发布人员复核',approved:'已确认，等待服务器投稿',publishing:'正在投稿',submitted:'已提交，审核和公开状态请以 B 站为准',unknown:'投稿结果待核对，请勿重复投稿',blocked:'投稿前检查未通过，需要核对'};
      block.textContent=labels[review.state]||'暂无可复核截图';
      if(review.state==='submitted'){
       if(typeof review.bvid==='string'&&/^BV[A-Za-z0-9]{10}$/.test(review.bvid)){
        const anchor=document.createElement('a');
        anchor.href='https://www.bilibili.com/video/'+review.bvid;
        anchor.textContent=review.bvid;anchor.target='_blank';anchor.rel='noopener noreferrer';
        block.append(' ',anchor);
       }else block.append(' · 暂无已核实的 BV 号，请勿重复投稿');
      }
      if(!review.image)return;
      const img=document.createElement('img');img.alt='B 站投稿页面截图，点击可放大';img.style.cssText='display:block;max-width:100%;cursor:zoom-in';
      img.src='data:image/jpeg;base64,'+review.image;block.append(img);
      img.onclick=()=>{const d=document.createElement('dialog'),big=img.cloneNode();big.style.cssText='width:auto;max-width:none';d.style.cssText='max-width:95vw;max-height:90vh;overflow:auto';const close=document.createElement('button');close.textContent='关闭大图';close.onclick=()=>d.close();d.append(close,big);panel.append(d);d.onclose=()=>d.remove();d.showModal();};
      await img.decode();session.check();
      if(review.state==='review'&&mine&&block.isConnected){
       const publish=document.createElement('button');publish.type='button';publish.textContent='已核对截图，确认发布';block.append(publish);
       publish.onclick=()=>run(async()=>{
        if(!opened.active()||publish.disabled||!block.isConnected||!$('#task-dialog').open)return;
        if(!confirm('确认将《'+item.title+'》正式投稿至咕噜咕噜灯塔字幕组？'))return;
        publish.disabled=true;
        try{await rpc('st_submission_review',{p_id:item.id,p_approve:review.revision});block.textContent=labels.approved;}
        catch(e){block.textContent='请刷新投稿状态，核对是否已经确认。';throw e;}
       },'#dialog-message');
      }
     },'#dialog-message');
    }return li;
   }));
  }
  render(view.items);
  panel.querySelector('.refresh').onclick=()=>run(async()=>render((await rpc('st_draft_view',{p_task:id})).items),'#dialog-message');
  form.onsubmit=async event=>{
   event.preventDefault(); if(mediaBusy||!opened.active()||!panel.isConnected||!$('#task-dialog').open)return;
   const file=form.elements.video.files[0], title=form.elements.title.value.trim();
   if(!file||!title)return;
   mediaBusy=true; const button=form.querySelector('button');button.disabled=true;
   try{
    const tags=form.elements.tags.value.split(/[,，、]/u).map(x=>x.trim()).filter(Boolean);
    if(tags.length>10||new Set(tags).size!==tags.length||tags.some(t=>[...t].length>20))throw Error('最多 10 个不同标签，每个最多 20 字。');
    let cover=null;const image=form.elements.cover.files[0];
    if(image){
     if(!['image/png','image/jpeg'].includes(image.type)||image.size>16*1024*1024)throw Error('请选择 16 MiB 以内的 JPG 或 PNG 图片。');
     const bitmap=await createImageBitmap(image);
     try{
      const scale=Math.min(1,1920/Math.max(bitmap.width,bitmap.height));
      const canvas=document.createElement('canvas');canvas.width=Math.max(1,Math.round(bitmap.width*scale));canvas.height=Math.max(1,Math.round(bitmap.height*scale));
      const ctx=canvas.getContext('2d');ctx.fillStyle='white';ctx.fillRect(0,0,canvas.width,canvas.height);ctx.drawImage(bitmap,0,0,canvas.width,canvas.height);
      cover=canvas.toDataURL('image/jpeg',0.88).split(',')[1];
      if(!cover||cover.length>2796204)throw Error('处理后的封面超过 2 MiB，请选择较小的图片。');
     }finally{bitmap.close();}
    }
    const mime=MediaFiles.mime('encode',file.name,file.size,new Uint8Array(await file.slice(0,16).arrayBuffer()));
    if(mime!=='video/mp4')throw Error('请选择 MP4 文件');
    status.textContent='正在校验成品…';
    const hash=await MediaFiles.hash(file,()=>{},session.signal);session.check();
    const upload=await rpc('st_draft_begin_custom',{p_tags:tags.length?tags:null,p_cover:cover,p_task:id,p_title:title,p_description:form.elements.description.value.trim(),p_source:form.elements.source.value.trim(),p_name:file.name,p_size:file.size,p_hash:hash});
    const paths=[];
    for(let off=0;off<file.size;off+=upload.chunk_size){
     const path=upload.path+'/part-'+String(paths.length).padStart(4,'0');
     await sendMediaFile({...upload,path},file.slice(off,off+upload.chunk_size),mime,session.signal,off,file.size);
     paths.push(path);status.textContent='已上传 '+Math.min(100,Math.round(100*(off+upload.chunk_size)/file.size))+'%';
    }
    const links=[];
    for(const path of paths){
     const res=await request('/v1/storages/object/sign/subtitle-deliveries/'+MediaFiles.objectPath(path),{expiresIn:86400});
     const url=new URL(res.fullSignedURL||res.signedURL,BASE);
     if(url.origin!==BASE)throw Error('文件服务地址异常');
     links.push(url.href);
    }
    await rpc('st_draft_queue',{p_id:upload.id,p_links:links});
    status.textContent='服务器已接单，可以关闭页面。';form.reset();
    render((await rpc('st_draft_view',{p_task:id})).items);
   }catch(e){status.textContent=e.message;}finally{mediaBusy=false;button.disabled=false;}
  };
  return opened;
 };
})();
