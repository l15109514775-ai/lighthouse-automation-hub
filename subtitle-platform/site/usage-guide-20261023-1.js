'use strict';
(()=>{
 const aliases={'guide-cloud-identity':'guide-cloud-flow','guide-pc':'guide-cloud-flow','guide-android':'guide-cloud-flow'};
 const sections=new Set([...document.querySelectorAll('#guide-view [data-guide-target]')].map(b=>b.dataset.guideTarget));
 function openGuide(target){
  target=aliases[target]||target;
  if(!sections.has(target))return;
  const section=document.getElementById(target);if(!section)return;
  switchView('guide');
  if(section.tagName==='DETAILS')section.open=true;
  section.scrollIntoView({block:'start'});section.focus({preventScroll:true});
 }
 document.querySelectorAll('[data-guide-target]').forEach(button=>button.onclick=()=>openGuide(button.dataset.guideTarget));
 const helpAnchor=document.querySelector('#cloud-worker-settings .cloud-worker-guide');
 if(helpAnchor){
  const button=document.createElement('button');button.type='button';button.id='cloud-worker-help';
  button.textContent='查看字幕申请流程';button.onclick=()=>openGuide('guide-cloud-flow');helpAnchor.after(button);
 }
 const target=location.hash.slice(1);
 if(target==='guide')switchView('guide');else openGuide(target);
})();
