// Isolated, synthetic DOM. No live URL is loaded, account, clipboard or provider access.
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {createRequire} from 'node:module';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import {fileURLToPath} from 'node:url';
import {assessReceiptCard,observeReceiptCard} from '../adapters/receipt_card_shadow.mjs';
const home=fileURLToPath(new URL('../',import.meta.url));
const repo=path.resolve(home);
const require=createRequire(path.join(repo,'compositor/package.json'));
const {chromium}=require('playwright');
const sharp=require('sharp');
const {sourceMatcher}=await import(new URL('../adapters/tweet_caption.mjs',import.meta.url));
const attempt=await fs.mkdtemp(path.join(os.tmpdir(),'lighthouse-card-'));
const file=path.join(attempt,'fixture.png');
const make=(w,h,color)=>sharp({create:{width:w,height:h,channels:3,background:color}}).png().toBuffer();
const full=await make(800,1000,'red'),thumb=await make(400,500,'red'),other=await make(400,500,'blue');
const square=await make(400,400,'green'),tiny=await make(200,250,'green');
await fs.writeFile(file,full);
const sha256=createHash('sha256').update(full).digest('hex');
const sourceURL='https://x.com/fixture/status/12600010';
const caption='Fixture text\nX 原帖编号 12600010';
const uid='12345678',name='Demo Group',url='https://t.bilibili.com/99001';
const input={file,sha256,uid,name,url,caption,sourcePattern:sourceMatcher(sourceURL),attempt};
const host='https://i0.hdslb.com/bfs/new_dyn/';
const img=(id='thumb')=>'<img style="width:300px" src="'+host+id+'.png?synthetic-secret=1">';
const dynamic=(opts={})=>{
 const author='<span class="bili-dyn-title__text" '+(opts.data||'')+'>'+(opts.name??name)+'</span>';
 const title=opts.noUid?author:'<a href="https://space.bilibili.com/'+(opts.uid??uid)+'">'+author+'</a>';
 return '<div class="bili-dyn-item" '+(opts.noId?'':'data-did="'+(opts.id??'99001')+'"')+'>'+
 '<div class="bili-dyn-item__header">'+title+(opts.extraHead??'')+'</div>'+
 '<div class="bili-dyn-item__body"><div class="dyn-card-opus__summary">'+(opts.body??caption).replaceAll('\n','<br>')+'</div>'+
 '<div class="dyn-card-opus__pics">'+(opts.media??img())+'</div></div></div>';
};
const browser=await chromium.launch({headless:true});
let count=0,requests=0;
try{
 const ctx=await browser.newContext({offline:true,serviceWorkers:'block'});
 const page=await ctx.newPage();
 const mock={thumb,other,square,tiny};
 await ctx.route('**/*',async route=>{
  ++requests;
  const req=route.request();
  assert.equal(req.method(),'GET');
  const u=new URL(req.url());
  if(req.resourceType()==='document'&&u.origin+u.pathname===url)
   return route.fulfill({status:200,contentType:'text/html',body:'<!doctype html><meta charset=utf-8><body></body>'});
  const id=u.pathname.split('/').at(-1).split('.')[0];
  if(req.resourceType()==='image'&&Object.hasOwn(mock,id))
   return route.fulfill({status:200,contentType:'image/png',body:mock[id]});
  return route.abort();
 });
 await page.goto(url);
 await page.evaluate(()=>{window.actions=0;for(const type of ['click','submit','change','input','scroll'])window.addEventListener(type,()=>window.actions++,true);});
 const target={...input,detail:page};
 async function check(caseName,markup,reason,override={}){
  await page.evaluate(async markup=>{
   document.body.innerHTML=markup;
   await Promise.all([...document.images].map(im=>im.decode().catch(()=>{})));
  },markup);
  const before=requests;
  const observation=await assessReceiptCard({...target,...override});
  assert.equal(before,requests,caseName+' no observer network');
  assert.equal(observation.code,reason,caseName);
  assert.equal(observation.status,reason==='MATCH'?'scoped_shape_match':'unconfirmed');
  assert.equal(observation.image_content_verified,false);
  assert.equal(observation.publication_verified,false);
  assert.equal(observation.resend_authorized,false);
  assert(!/synthetic-secret|12600010|Fixture|Demo Group|https|12345678/.test(JSON.stringify(observation)));
  count++;console.log('PASS',caseName);
 }
 await check('matching compressed image',dynamic(),'MATCH');
 await check('same shape different image never claims content verification',dynamic({media:img('other')}),'MATCH');
 await check('wrong thumb dimensions',dynamic({media:img('square')}),'MEDIA_SHAPE');
 await check('missing photo but loaded recommendation',dynamic({media:''})+'<aside>'+img()+'</aside>','MEDIA_COUNT');
 await check('other card image',dynamic({media:''})+dynamic({body:'other source',id:'99002'}),'MEDIA_COUNT');
 await check('recommendation inside picture group',dynamic({media:'<section class="recommendations">'+img()+'</section>'}),'MEDIA_COUNT');
 await check('nested quoted picture',dynamic({media:dynamic({body:'not ours',id:'99003'})}),'MEDIA_COUNT');
 await check('different opus same outer card',dynamic({media:'<div class="dyn-card-opus"><div class="bili-album">'+img()+'</div></div>'}),'MEDIA_COUNT');
 await check('partial caption with same source',dynamic({body:'wrong\nX 原帖编号 12600010'}),'CAPTION');
 await check('longer source',dynamic({body:caption+'0'}),'CARD_MISSING');
 await check('ambiguous source',dynamic()+dynamic({id:'99002'}),'CARD_AMBIGUOUS');
 await check('invalid detail ID',dynamic(),'DETAIL_ID',{url:'https://t.bilibili.com/99002'});
 await check('wrong card ID',dynamic({id:'99888'}),'CARD_ID');
 await check('absent card ID',dynamic({noId:true}),'CARD_ID');
 await check('authoritative permanent link',dynamic({noId:true,extraHead:'<a href="https://www.bilibili.com/opus/99001">12:00</a>'}),'MATCH');
 await check('wrong owner',dynamic({uid:'999'}),'UID_CONFLICT');
 await check('wrong author name',dynamic({name:'wrong group'}),'AUTHOR_NAME');
 await check('author without UID insufficient',dynamic({noUid:true}),'UID_MISSING');
 await check('UID from name span',dynamic({noUid:true,data:'data-mid="'+uid+'"'}),'MATCH');
 await check('conflicting UID',dynamic({data:'data-mid="9999"'}),'UID_CONFLICT');
 await check('foreign image host',dynamic({media:img().replace('hdslb.com','hdslb.com.example.invalid')}),'MEDIA_NOT_READY');
 await check('hidden image',dynamic({media:'<div style="display:none">'+img()+'</div>'}),'MEDIA_COUNT');
 await check('broken image',dynamic({media:img('unavailable')}),'MEDIA_NOT_READY');
 await check('tiny image',dynamic({media:img('tiny')}),'MEDIA_NOT_READY');
 await check('multiple images',dynamic({media:img()+img()}),'MEDIA_COUNT');
 await check('changed local artifact',dynamic(),'ARTIFACT_UNAVAILABLE',{sha256:'0'.repeat(64)});
 await check('DOM query fails safely',dynamic(),'DOM_UNAVAILABLE',{detail:{evaluate:async()=>{throw Error('synthetic-secret');}}});
 await check('bounded timeout',dynamic(),'DOM_UNAVAILABLE',{detail:{evaluate:()=>new Promise(()=>{})}});
 assert.equal(await page.evaluate(()=>window.actions),0);
 console.log('PASS no clicks, scrolls, input events or sends');count++;
 const legacy=path.join(attempt,'result.json');
 const original=Buffer.from('{"state":"published_visible","evidence":{"synthetic":true}}');
 await fs.writeFile(legacy,original);
 await observeReceiptCard(target);
 const side=path.join(attempt,'receipt-card-shadow-v1.json');
 const sideBefore=await fs.readFile(side);
 assert.equal(JSON.parse(sideBefore).status,'scoped_shape_match');
 await assert.rejects(observeReceiptCard(target),e=>e.code==='EEXIST');
 assert.deepEqual(await fs.readFile(side),sideBefore);
 assert.deepEqual(await fs.readFile(legacy),original);
 console.log('PASS independent sidecar preserves previous and legacy receipts');count++;
 console.log('TOTAL',count);
} finally {await browser.close()}
