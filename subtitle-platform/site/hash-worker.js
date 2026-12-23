importScripts('sha256.min.js');
self.onmessage=async({data:file})=>{
 try{
  const hash=sha256.create(),step=4*1024*1024;
  for(let offset=0;offset<file.size;offset+=step){hash.update(await file.slice(offset,offset+step).arrayBuffer());self.postMessage({progress:Math.min(file.size,offset+step)/file.size});}
  self.postMessage({hash:hash.hex()});
 }catch(e){self.postMessage({error:'无法计算文件校验，请重新选择文件'});}
};
