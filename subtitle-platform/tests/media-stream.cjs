'use strict';
// Run the checked-in scripts in separate page and service-worker realms. Only
// synthetic fixtures pass over MessageChannel. Both fetch implementations are
// local functions; none of the test URLs is opened on the network.
const test = require('node:test');
const assert = require('node:assert/strict');
const {MessageChannel} = require('node:worker_threads');
const {createHash,webcrypto} = require('node:crypto');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const site = path.resolve(__dirname,'../site');
const run = (file, context) => vm.runInContext(fs.readFileSync(path.join(site,file),'utf8'),context,{filename:file,timeout:2000});
const origin = 'https://site.example.invalid', storage = 'https://objects.example.invalid';
const blocks = [Buffer.from([0,1,2]),Buffer.from([3,4,5,6]),Buffer.from([7,8])];
const full = Buffer.concat(blocks);
const digest = b => createHash('sha256').update(b).digest('hex');
const data = {
 id:'delivery',file_name:'测试.mp4',mime_type:'video/mp4',byte_size:full.length,
 sha256:digest(full),parts:blocks.map((bytes,i)=>({path:'fixture/part-'+i,byte_size:bytes.length}))
};
const bounded = {timeout:5000};

function setup(t, options={}) {
 const handlers={}, retrieved=[], signed=[], saved=[], channels=[];
 const artifact=structuredClone(data);
 let clock=0,clicks=0;
 const timer=(fn,ms)=>setTimeout(fn,ms).unref();
 const self={location:{origin},addEventListener(name,listener){handlers[name]=listener;},
  clients:{claim:async()=>{}},skipWaiting:async()=>{}};
 const worker=vm.createContext({
  self,URL,crypto:webcrypto,ReadableStream,Response,AbortController,Date:{now:()=>clock},
  setTimeout:timer, clearTimeout,
  async fetch(url,init) {
   assert.equal(init.cache,'no-store');
   assert.equal(init.credentials,'omit');
   assert.equal(new URL(url).origin, storage);
   const i=Number(new URL(url).pathname.split('/').at(-1));
   assert.ok(Number.isInteger(i)&&i>=0&&i<blocks.length);
   retrieved.push(i);
   if(options.fetch)return options.fetch(i,init.signal);
   return new Response(blocks[i]);
  }
 });
 let registered=false;
 const controller={postMessage(data,ports){handlers.message({data,ports});}};
 const serviceWorker={
  controller, ready:Promise.resolve({active:controller}),
  async register(file){
   assert.equal(file,'media-stream-worker.js');
   if(registered)return;
   run(file,worker);
   await handlers.install();
   let active;
   handlers.activate({waitUntil:task=>active=task});await active;
   registered=true;
  }
 };
 function deliver(url,init={}){
  let response;
  handlers.fetch({request:new Request(url,init),respondWith(task){response=task;}});
  return response;
 }
 const message={};
 class LocalURL extends URL {
  static createObjectURL(blob){saved.push(blob);return 'blob:fixture';}
  static revokeObjectURL(){}
 }
 const page=vm.createContext({
  navigator:{serviceWorker},location:{origin},BASE:storage,window:{},detail:{artifacts:[artifact]},
  Blob,URL:LocalURL,crypto:webcrypto,AbortController,Date,setTimeout:timer,clearTimeout,
  signedMedia:async()=>{throw Error('used single-file fallback');},
  MessageChannel:class extends MessageChannel {constructor(){super();channels.push(this);}},
  logout(){page.SessionFence.clear();},
  $:()=>message,
  document:{createElement:()=>({click(){clicks++;}})},
  fetch(url,init){
   assert.equal(init.cache,'no-store');assert.equal(init.credentials,'omit');
   assert.equal(new URL(url).origin,origin);
   return deliver(url,init);
  },
  async request(route,opts){
   assert.equal(opts.expiresIn,600);
   const i=artifact.parts.findIndex(p=>route==='/v1/storages/object/sign/subtitle-deliveries/'+p.path);
   assert.notEqual(i,-1);signed.push(i);
   return {signedURL:(options.signOrigin||storage)+'/part/'+i};
  }
 });
 for(const f of ['security.js','media-files.js','chunked-media.js'])run(f,page);
 t.after(()=>{for(const {port1,port2} of channels){port1.close();port2.close();}});
 return {artifact,page,signed,retrieved,saved,deliver,clicks:()=>clicks,
         url:async()=>(await page.signedMedia(artifact.id)).url.href,
         advance(ms){clock+=ms;}};
}

test('registration, ordered per-part signing and full-file SHA before download',bounded,async t=>{
 const b=setup(t);
 await b.page.downloadMedia(b.artifact.id);
 assert.deepEqual(b.signed,[0,1,2]);assert.deepEqual(b.retrieved,b.signed);
 assert.equal(b.clicks(),1);assert.equal(b.saved.length,1);
 assert.deepEqual(Buffer.from(await b.saved[0].arrayBuffer()),full);
});

test('HEAD returns only metadata, byte ranges cross boundaries, malformed ranges are rejected',bounded,async t=>{
 const b=setup(t),url=await b.url();
 const head=await b.deliver(url,{method:'HEAD'});
 assert.equal(head.status,200);assert.equal(head.body,null);assert.equal(head.headers.get('content-length'),'9');
 assert.equal(head.headers.get('cache-control'),'no-store');assert.deepEqual(b.signed,[]);
 for(const range of ['bytes=9-','bytes=5-1','bytes=-','bytes=0-1,5-6']){
  assert.equal((await b.deliver(url,{headers:{Range:range}})).status,416);
 }
 assert.deepEqual(b.signed,[]);
 const part=await b.deliver(url,{headers:{Range:'bytes=2-6'}});
 assert.equal(part.status,206);assert.equal(part.headers.get('content-range'),'bytes 2-6/9');
 assert.deepEqual(Buffer.from(await part.arrayBuffer()),full.subarray(2,7));
 assert.deepEqual(b.retrieved,[0,1]);
 const suffix=await b.deliver(url,{headers:{Range:'bytes=-2'}});
 assert.deepEqual(Buffer.from(await suffix.arrayBuffer()),full.subarray(-2));
 assert.deepEqual(b.retrieved,[0,1,2]);
 assert.equal(b.deliver(origin+'/unrelated'),undefined);
 assert.equal(b.deliver(url.replace(origin,storage)),undefined);
});

for(const [name,body,error] of [
 ['truncated',()=>new Response(blocks[1].subarray(1)),/分片大小/],
 ['oversized',()=>new Response(Buffer.alloc(5)),/分片大小/],
 ['missing',()=>new Response(null,{status:404}),/分片访问失败/],
 ['same-size corruption',()=>new Response(Buffer.alloc(4)),/SHA-256/]
])test('no saved file on '+name+' part',bounded,async t=>{
 const b=setup(t,{fetch:i=>i===1?body():new Response(blocks[i])});
 await assert.rejects(b.page.downloadMedia(b.artifact.id),error);
 assert.equal(b.saved.length,0);assert.equal(b.clicks(),0);
 assert.deepEqual(b.retrieved,name==='same-size corruption'?[0,1,2]:[0,1]);
});

test('a signature from an unapproved origin is never fetched',bounded,async t=>{
 const b=setup(t,{signOrigin:'https://other.example.invalid'});
 await assert.rejects(b.page.downloadMedia(b.artifact.id),/域名不匹配/);
 assert.deepEqual(b.signed,[0]);assert.deepEqual(b.retrieved,[]);assert.equal(b.clicks(),0);
});

test('a cancelled reader aborts the current part and never requests the next',bounded,async t=>{
 const started=Promise.withResolvers();
 const b=setup(t,{fetch:(i,signal)=>new Promise((_,reject)=>{
  signal.addEventListener('abort',()=>reject(Error('cancelled')),{once:true});started.resolve(signal);
 })});
 const response=await b.deliver(await b.url());
 const reader=response.body.getReader(), pending=reader.read();
 const signal=await started.promise;
 await reader.cancel();
 assert.equal(signal.aborted,true);assert.equal((await pending).done,true);
 assert.deepEqual(b.signed,[0]);assert.deepEqual(b.retrieved,[0]);
});

test('logout revokes delivery handles and expiry never causes another signing request',bounded,async t=>{
 const b=setup(t),first=await b.url();
 b.advance(3_600_001);
 assert.equal((await b.deliver(first)).status,410);
 const second=await b.url();b.page.logout();
 assert.equal((await b.deliver(second)).status,410);
 assert.deepEqual(b.signed,[]);assert.deepEqual(b.retrieved,[]);
});

// Exercise the upload checksum contract with the bundled browser SHA module.
// The emulated worker has no fetch, disk or user profile APIs.
function hashRealm(){
 const instances=[];
 class Worker {
  constructor(file){
   assert.equal(file,'hash-worker.js');
   this.terminated=false;
   const ctx=vm.createContext({ArrayBuffer,Uint8Array,
    importScripts(file){
     assert.equal(file,'sha256.min.js');
     run(file,ctx);
    },
    postMessage:data=>{if(!this.terminated)this.onmessage({data});}
   });
   ctx.self=ctx;
   run(file,ctx);
   this.ctx=ctx;
   instances.push(this);
  }
  postMessage(data){this.task=this.ctx.onmessage({data});}
  terminate(){this.terminated=true;}
 }
 const page=vm.createContext({Worker});
 run('media-files.js',page);
 return {instances,hash:page.MediaFiles.hash};
}

test('upload hashes the entire file including bytes after the 4 MiB boundary',bounded,async()=>{
 const {instances,hash}=hashRealm();
 const contents=Buffer.concat([Buffer.alloc(4*1024*1024,5),Buffer.from('tail')]);
 const progress=[];
 assert.equal(await hash(new Blob([contents]),fraction=>progress.push(fraction)),digest(contents));
 assert.deepEqual(progress,[4194304/contents.length,1]);
 assert.equal(instances.length,1);assert.equal(instances[0].terminated,true);
});

test('a failed slice rejects without returning a partial digest',bounded,async()=>{
 const {instances,hash}=hashRealm(),progress=[];
 const file={size:1,slice(){throw Error('owned read error');}};
 await assert.rejects(hash(file,value=>progress.push(value)),/无法计算文件校验/);
 assert.deepEqual(progress,[]);
 assert.equal(instances[0].terminated,true);
});

test('abort terminates the checksum worker before a late result can report success',bounded,async()=>{
 const {instances,hash}=hashRealm(),pending=Promise.withResolvers(),signal=new AbortController();
 const file={size:1,slice:()=>({arrayBuffer:()=>pending.promise})};
 const progress=[],result=hash(file,value=>progress.push(value),signal.signal);
 signal.abort();
 await assert.rejects(result,/已取消上传/);
 assert.equal(instances[0].terminated,true);
 pending.resolve(new Uint8Array([1]).buffer);await instances[0].task;
 assert.deepEqual(progress,[]);
});
