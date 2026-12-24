'use strict';
(()=>{
 let generation=0, owner=null, panel=null;
 const original=render;
 render=function(){original();void mount().catch(()=>{});};
 function clear(){panel?.remove();panel=null;owner=null;generation++;}
 async function mount(){
  const member=data?.me?.id;
  if(!member||!token){clear();return;}
  if(member!==owner)clear();
  const ticket=++generation,session=SessionFence.capture(),view=await rpc('st_dynamic_view',{});
  session.check();if(ticket!==generation)return;
  if(!view.allowed){clear();return;}
  if(panel?.isConnected&&owner===member)return;
  owner=member;
  const el=document.createElement('details');panel=el;el.className='card collapsible-panel';
  el.innerHTML='<summary><span class="eyebrow" lang="en">BILIBILI POSTS</span> 发 B 站动态</summary><form><p class="muted">发布到咕噜咕噜灯塔字幕组</p><label>动态正文<textarea name="caption" required maxlength="2000" rows="4"></textarea></label><label>添加图片（可多选，最多 9 张）<input name="pictures" type="file" multiple accept="image/jpeg,image/png,image/webp"></label><div class="previews"></div><button class="primary" type="submit">确认发布动态</button></form><p role="status"></p><button type="button" class="refresh">刷新发布记录</button><ul></ul>';
  document.getElementById('board-view').insertBefore(el,document.getElementById('oa-allowlists'));
  const form=el.querySelector('form'),status=el.querySelector('[role=status]'),preview=el.querySelector('.previews');
  let requestId=crypto.randomUUID(), images=[],revision=0,loading=false,sending=false;
  const button=form.querySelector('button');
  const summary=document.createElement('p');
  summary.className='muted';el.querySelector('ul').before?.(summary);
  function records(items){
   summary.textContent=typeof CloudJobTools==='undefined'?'':(CloudJobTools.queueNote?.(items,'dynamic')||'');
   summary.hidden=!summary.textContent;
   const labels={queued:'已排队',processing:'发布中',published:'已发布',blocked:'发送前已停止，请联系组长',unknown:'结果待核对，请勿重发'};
   el.querySelector('ul').replaceChildren(...items.map(p=>{
    const li=document.createElement('li');li.textContent=p.caption+' · '+labels[p.state];
    if(p.state==='published'&&/^https:\/\/t\.bilibili\.com\/\d+$/.test(p.url)){
     const a=document.createElement('a');a.href=p.url;a.textContent=' 查看动态';li.append(a);
    }return li;
   }));
  }
  async function refresh(){const result=await rpc('st_dynamic_view',{});session.check();if(!result.allowed){clear();return;}records(result.posts);}
  el.querySelector('.refresh').onclick=()=>refresh().catch(err=>status.textContent=err.message);
  records(view.posts);
  form.oninput=()=>{requestId=crypto.randomUUID();};
  form.elements.pictures.onchange=async()=>{
   const version=++revision,files=[...form.elements.pictures.files];images=[];preview.replaceChildren();loading=true;button.disabled=true;
   try{
    if(files.length>9)throw Error('最多可选 9 张图片');
    const batch=[];let total=0;
    for(const file of files){
     if(!['image/jpeg','image/png','image/webp'].includes(file.type)||file.size>16*1024*1024)throw Error('请选择 16 MiB 以内的 JPG、PNG 或 WebP 图片');
     const pic=await createImageBitmap(file);
     try{const scale=Math.min(1,1920/Math.max(pic.width,pic.height)),c=document.createElement('canvas');
      c.width=Math.max(1,Math.round(pic.width*scale));c.height=Math.max(1,Math.round(pic.height*scale));
      const ctx=c.getContext('2d');ctx.fillStyle='#fff';ctx.fillRect(0,0,c.width,c.height);ctx.drawImage(pic,0,0,c.width,c.height);
      const encoded=c.toDataURL('image/jpeg',0.86).split(',')[1];total+=encoded.length;
      if(total>4194200)throw Error('图片处理后合计超过 3 MiB，请减少图片或缩小尺寸');
      batch.push(encoded);
     }finally{pic.close();}
    }
    if(version!==revision)return;images=batch;
    for(const encoded of images){const img=new Image();img.width=96;img.alt='待发布图片';img.src='data:image/jpeg;base64,'+encoded;preview.append(img);}
    status.textContent='';
   }catch(err){if(version===revision){status.textContent=err.message;form.elements.pictures.value='';}}
   finally{if(version===revision){loading=false;button.disabled=sending;}}
  };
  form.onsubmit=async e=>{
   e.preventDefault();const caption=form.elements.caption.value.trim();
   if(!caption||sending||loading||!confirm('将这段正文和 '+images.length+' 张图片发到咕噜咕噜灯塔字幕组？'))return;
   sending=true;for(const input of form.elements)input.disabled=true;
   try{session.check();await rpc('st_dynamic_send',{p_id:requestId,p_caption:caption,p_images:images});session.check();
    form.reset();images=[];preview.replaceChildren();requestId=crypto.randomUUID();status.textContent='已提交，可刷新查看发布结果。';await refresh();
   }catch(err){status.textContent=err.message+'，请先刷新发布记录核对。';}
   finally{sending=false;for(const input of form.elements)input.disabled=false;}
  };
 }
 document.getElementById('logout').addEventListener('click',clear);
})();
