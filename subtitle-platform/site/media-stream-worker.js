'use strict';
const files=new Map();
self.addEventListener('install',()=>self.skipWaiting());
self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));
self.addEventListener('message',e=>{
 if(e.data?.type==='clear-media'){for(const f of files.values())f.port.close();files.clear();return;}
 if(e.data?.type!=='media-file'||!e.ports[0])return;
 const m=e.data,port=e.ports[0];
 if(!Array.isArray(m.parts)||!m.parts.length||m.parts.length>256||!Number.isSafeInteger(m.size)||m.size<1||m.size>1073741824)return;
 const id=crypto.randomUUID(),pending=new Map();
 port.onmessage=event=>{const p=pending.get(event.data?.requestId);if(!p)return;pending.delete(event.data.requestId);clearTimeout(p.timer);event.data.error?p.reject(Error(event.data.error)):p.resolve(event.data.url);};
 const getURL=index=>new Promise((resolve,reject)=>{const requestId=crypto.randomUUID();const timer=setTimeout(()=>{pending.delete(requestId);reject(Error('请保持协作台页面打开并登录后重新下载'));},30000);pending.set(requestId,{resolve,reject,timer});port.postMessage({type:'sign-part',requestId,index});});
 for(const [key,f] of files)if(f.expires<Date.now()){f.port.close();files.delete(key);}
 files.set(id,{...m,port,getURL,expires:Date.now()+3600000});port.postMessage({type:'ready',path:'/__delivery__/'+id+'/'+encodeURIComponent(m.name)});
});
self.addEventListener('fetch',event=>{
 const url=new URL(event.request.url);if(url.origin!==self.location.origin||!url.pathname.startsWith('/__delivery__/'))return;
 event.respondWith(serve(event.request,url));
});
async function serve(request,url){
 const f=files.get(url.pathname.split('/')[2]);if(!f||f.expires<Date.now())return new Response('请回到协作台重新点击下载',{status:410});
 let start=0,end=f.size-1;const range=request.headers.get('Range');
 if(range){const m=/^bytes=(\d*)-(\d*)$/.exec(range);if(!m||(!m[1]&&!m[2]))return new Response(null,{status:416});if(!m[1])start=Math.max(0,f.size-Number(m[2]));else{start=Number(m[1]);if(m[2])end=Math.min(end,Number(m[2]));}if(!Number.isSafeInteger(start)||start>end||start>=f.size)return new Response(null,{status:416,headers:{'Content-Range':'bytes */'+f.size}});}
 const headers={'Content-Type':f.mime,'Content-Length':String(end-start+1),'Accept-Ranges':'bytes','Cache-Control':'no-store','X-Content-Type-Options':'nosniff'};
 if(range)headers['Content-Range']=`bytes ${start}-${end}/${f.size}`;
 if(url.searchParams.has('download'))headers['Content-Disposition']="attachment; filename=delivery; filename*=UTF-8''"+encodeURIComponent(f.name);
 if(request.method==='HEAD')return new Response(null,{headers,status:range?206:200});
 let index=0,offset=0,cancelled=false;while(index<f.parts.length&&offset+f.parts[index].byte_size<=start)offset+=f.parts[index++].byte_size;
 const abort=new AbortController();
 const body=new ReadableStream({async pull(controller){
  if(cancelled)return;try{
   if(offset>end||index>=f.parts.length){controller.close();return;}
   const part=f.parts[index],signed=new URL(await f.getURL(index));
   if(signed.origin!==f.origin)throw Error('文件服务域名不匹配');
   const response=await fetch(signed.href,{cache:'no-store',credentials:'omit',signal:abort.signal});if(!response.ok)throw Error('分片访问失败，请保持登录并重新下载');
   const bytes=new Uint8Array(await response.arrayBuffer());if(bytes.length!==part.byte_size)throw Error('分片大小不匹配');
   const low=Math.max(0,start-offset),high=Math.min(bytes.length,end-offset+1);if(!cancelled)controller.enqueue(bytes.subarray(low,high));offset+=bytes.length;index++;
  }catch(e){if(!cancelled)controller.error(e);}
 },cancel(){cancelled=true;abort.abort();}});
 return new Response(body,{headers,status:range?206:200});
}
