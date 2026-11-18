'use strict';
(()=>{
 const previous=render;
 let panel,owner;
 function clear(){panel?.remove();panel=null;owner=null;}
 function mount(){
  if(!token||!data?.me?.owner){clear();return;}
  if(panel?.isConnected&&owner===data.me.id)return;
  clear();owner=data.me.id;
  const el=document.createElement('details');panel=el;
  el.id='oa-allowlists';el.className='card collapsible-panel';
  el.innerHTML='<summary><span class="eyebrow" lang="en">ACCESS CONTROL</span> 白名单管理</summary><details id="subtitle-auto-policy"><summary>API 字幕自动审批</summary><div id="subtitle-auto-policy-body" style="overflow-x:auto">加载中…</div></details>';
  document.getElementById('board-view').append(el);
  const auto=el.querySelector('details');
  auto.ontoggle=()=>{if(auto.open)void renderAutoPolicyPanel();};
  for(const [kind,title] of [['publish','成品发布'],['dynamic','B 站动态']]){
   const group=document.createElement('details'),summary=document.createElement('summary'),list=document.createElement('div'),status=document.createElement('p');
   summary.textContent=title;status.setAttribute('role','status');group.append(summary,list,status);el.append(group);
   let version=0;
   group.ontoggle=async()=>{
    const ticket=++version;if(!group.open)return;
    const session=SessionFence.capture();list.replaceChildren();status.textContent='加载中…';
    try{
     const members=await rpc('st_publication_permissions',{});session.check();
     if(ticket!==version||!el.isConnected)return;
     status.textContent=members.length?'':'暂无可配置成员';
     for(const member of members){
      const row=document.createElement('div'),label=document.createElement('span'),button=document.createElement('button');
      row.className='row';label.textContent=member.name;
      const enabled=member[kind];button.type='button';button.textContent=enabled?'移出白名单':'加入白名单';
      button.onclick=async()=>{
       if(!confirm('将「'+member.name+'」'+(enabled?'移出':'加入')+'「'+title+'」白名单？'))return;
       button.disabled=true;
       try{session.check();await rpc('st_publication_permission_set',{p_member:member.id,p_kind:kind,p_enabled:!enabled});session.check();if(el.isConnected&&group.open)await group.ontoggle();if(el.isConnected)render();}
       catch(error){status.textContent=error.message;button.disabled=false;}
      };
      row.append(label,button);list.append(row);
     }
    }catch(error){if(ticket===version)status.textContent=error.message;}
   };
  }
 }
 render=function(){previous();mount();};
 document.getElementById('logout').addEventListener('click',clear);
})();
