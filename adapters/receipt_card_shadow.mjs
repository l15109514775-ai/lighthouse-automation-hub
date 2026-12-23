// Passive, bounded, independent from the transport's operational receipt.
// No raw text, HTML, remote URL, hash or identifiers are copied out of the DOM.
import fs from 'node:fs/promises';
import {constants} from 'node:fs';
import path from 'node:path';
import {createHash} from 'node:crypto';

const codes = new Set([
  'DETAIL_ID', 'CARD_MISSING', 'CARD_AMBIGUOUS', 'CAPTION', 'CARD_ID', 'AUTHOR_NAME',
  'UID_MISSING', 'UID_CONFLICT', 'MEDIA_COUNT', 'MEDIA_NOT_READY', 'MEDIA_SHAPE',
  'ARTIFACT_UNAVAILABLE', 'DOM_UNAVAILABLE', 'MATCH',
]);
const baseline = {
  version:'receipt-card-shadow-v1', shadow_only:true, publication_verified:false,
  image_content_verified:false, resend_authorized:false,
};

// Executed once, entirely in the existing page. Do not introduce page actions,
// requests, fetches, scrolling, image decoding or waiting for a selector.
function inspectCard({url,caption,sourcePattern,uid,name,width,height}) {
  const source = new RegExp(sourcePattern,'u');
  const cardSelector = '.bili-dyn-item';
  const excluded = 'aside,nav,footer,[role="complementary"],[class*="recommend" i],'+
      '.bili-dyn-item__forward,.bili-dyn-item__orig,.bili-dyn-item__comment,.bili-dyn-comment';
  const clean = text=>text.replace(/^\u200B/,'').trimEnd();
  const visible = el=>{
    const box=el.getBoundingClientRect();
    if(box.width<=0 || box.height<=0)return false;
    for(let p=el;p;p=p.parentElement){
      const css=getComputedStyle(p);
      if(p.hidden||p.getAttribute('aria-hidden')==='true'||css.visibility!=='visible'||
         css.display==='none'||Number(css.opacity)===0)return false;
    }
    return true;
  };
  const within=(scope,selector,card)=>[...scope.querySelectorAll(selector)]
    .filter(el=>el.closest(cardSelector)===card && !el.closest(excluded) && visible(el));
  const parse=value=>{
    try{
      const u=new URL(value,document.baseURI);
      if(u.protocol==='https:'&&!u.port&&!u.username&&!u.password)return u;
    }catch{/* Non-URLs never provide identity evidence. */}
    return null;
  };
  function dynamic(value) {
    const u=parse(value);
    if(u?.hostname==='t.bilibili.com')return /^\/(\d+)\/?$/.exec(u.pathname)?.[1];
    if(u?.hostname==='www.bilibili.com')return /^\/opus\/(\d+)\/?$/.exec(u.pathname)?.[1];
  }
  const expected=dynamic(url);
  if(!expected || dynamic(location.href)!==expected)return {code:'DETAIL_ID'};
  const cards=[...document.querySelectorAll(cardSelector)].filter(c=>
      visible(c)&&!c.closest(excluded)&&!c.parentElement?.closest(cardSelector));
  const candidates=[];
  for(const card of cards){
    for(const body of within(card,'.bili-dyn-item__body',card)){
      for(const summary of within(body,'.dyn-card-opus__summary',card)){
        if(source.test(summary.innerText))candidates.push({card,body,summary});
      }
    }
  }
  if(!candidates.length)return {code:'CARD_MISSING'};
  if(candidates.length!==1)return {code:'CARD_AMBIGUOUS'};
  const {card,body,summary}=candidates[0];
  if(clean(summary.innerText)!==caption)return {code:'CAPTION'};
  const headers=within(card,'.bili-dyn-item__header',card);
  if(headers.length!==1)return {code:'AUTHOR_NAME'};
  const header=headers[0];
  const ids=['data-did','data-dynamic-id','data-opus-id'].map(k=>card.getAttribute(k)).filter(Boolean);
  for(const link of within(header,'a[href]',card)){
    const id=dynamic(link.href);
    if(id)ids.push(id);
  }
  if(!ids.length||ids.some(id=>id!==expected))return {code:'CARD_ID'};

  const authors=within(header,'.bili-dyn-title__text',card);
  if(authors.length!==1||clean(authors[0].innerText)!==name)return {code:'AUTHOR_NAME'};
  const author=authors[0];
  const uids=['data-mid','data-uid'].map(k=>author.getAttribute(k)).filter(Boolean);
  const anchor=author.closest('a[href]');
  if(anchor && header.contains(anchor)){
    const u=parse(anchor.href);
    const mid=u?.hostname==='space.bilibili.com' && /^\/(\d+)(?:\/dynamic)?\/?$/.exec(u.pathname)?.[1];
    if(!mid)return {code:'UID_CONFLICT'};
    uids.push(mid);
  }
  const authorIssue=!uids.length?'UID_MISSING':uids.some(id=>id!==uid)?'UID_CONFLICT':null;
  // Collect dimensions for a name-only card too, without upgrading its verdict.
  const content=summary.closest('.dyn-card-opus') || summary.parentElement;
  if(!content || !body.contains(content))return {code:'MEDIA_COUNT'};
  const imgs=within(content,'img',card).filter(img=>{
    const group=img.closest('.dyn-card-opus__pics,.bili-album,.bili-dyn-album,.bili-dyn-image');
    return group&&content.contains(group)&&!summary.contains(img)
      && img.closest('.dyn-card-opus')===summary.closest('.dyn-card-opus');
  });
  const count=imgs.length;
  if(count!==1)return {code:authorIssue||'MEDIA_COUNT',count};
  const img=imgs[0], src=parse(img.currentSrc), box=img.getBoundingClientRect();
  const w=img.naturalWidth, h=img.naturalHeight;
  if(!src || !src.hostname.endsWith('.hdslb.com') || !/^\/bfs\/(?:new_dyn|album)\//.test(src.pathname)
    || !img.complete || w<=200 || h<=0 || box.width<=100 || box.height<=0)
    return {code:authorIssue||'MEDIA_NOT_READY',count};
  const ratio=Math.abs((w*height)/(h*width)-1);
  return {code:authorIssue||(ratio>0.035?'MEDIA_SHAPE':'MATCH'),count,width:w,height:h};
}

function result(data) {
  const code=codes.has(data?.code)?data.code:'DOM_UNAVAILABLE';
  const value={...baseline,code,status:code==='MATCH'?'scoped_shape_match':'unconfirmed'};
  for(const k of ['count','width','height']) {
    if(Number.isSafeInteger(data?.[k])&&data[k]>=0&&data[k]<=100000)value[k]=data[k];
  }
  return value;
}

export async function assessReceiptCard({detail,url,caption,sourcePattern,uid,name,file,sha256}) {
  let timer;
  try{
    const resolved=await fs.realpath(file);
    if(resolved!==path.resolve(file))return result({code:'ARTIFACT_UNAVAILABLE'});
    const source=await fs.open(file,constants.O_RDONLY | (constants.O_NOFOLLOW || 0));
    let bytes;
    try{
      const info=await source.stat();
      if(!info.isFile()||info.size<24||info.size>16*1024*1024)return result({code:'ARTIFACT_UNAVAILABLE'});
      bytes=Buffer.alloc(info.size);
      if((await source.read(bytes,0,bytes.length,0)).bytesRead!==bytes.length)
        return result({code:'ARTIFACT_UNAVAILABLE'});
    }finally{await source.close();}
    if(bytes.length<24 || bytes.subarray(0,8).toString('hex')!=='89504e470d0a1a0a' ||
       bytes.toString('ascii',12,16)!=='IHDR'||createHash('sha256').update(bytes).digest('hex')!==sha256)
      return result({code:'ARTIFACT_UNAVAILABLE'});
    const width=bytes.readUInt32BE(16),height=bytes.readUInt32BE(20);
    if(!width||!height)return result({code:'ARTIFACT_UNAVAILABLE'});
    return result(await Promise.race([
      detail.evaluate(inspectCard,{url,caption,sourcePattern:sourcePattern.source,uid,name,width,height}),
      new Promise(resolve=>{timer=setTimeout(resolve,1500);}),
    ]));
  }catch{/* Normalized below. Do not emit browser error messages or page data. */}
  finally{clearTimeout(timer);}
  return result({code:'DOM_UNAVAILABLE'});
}

export async function observeReceiptCard(input) {
  const value=await assessReceiptCard(input);
  // The caller already wrote result.json. Never replace this or an old sample.
  const folder=await fs.realpath(input.attempt);
  if(folder!==path.resolve(input.attempt))throw new Error('SHADOW_DIRECTORY_INVALID');
  const handle=await fs.open(path.join(folder,'receipt-card-shadow-v1.json'),'wx',0o600);
  try {
    await handle.writeFile(JSON.stringify({...value,observed_at:new Date().toISOString()}));
    await handle.sync();
  } finally {await handle.close();}
}
