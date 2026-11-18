"""Migrate the standalone OA worker to a dedicated, persistent Chromium profile."""
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import time

ROOT = Path('/opt/lighthouse-hub')
NAME = 'lighthouse-oa-private-draft'
OLD = ROOT/'data/browser-profiles/bilibili-video'
NEW = OLD.with_name('oa-bilibili-video')
BROWSER = ROOT/'adapters/oa_private_draft.mjs'
RUNTIME = ROOT/'services/oa-draft-runtime'
def docker(*args):
    return subprocess.check_output(['docker',*args],text=True).strip()

class Engine(http.client.HTTPConnection):
    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX)
        self.sock.connect('/var/run/docker.sock')

def create(name,config):
    conn=Engine('localhost')
    try:
        conn.request('POST','/containers/create?name='+name,json.dumps(config),{'Content-Type':'application/json'})
        res=conn.getresponse()
        if res.status!=201:raise RuntimeError('container creation failed: HTTP '+str(res.status))
        return json.loads(res.read())['Id']
    finally:conn.close()

def seed():
    if NEW.exists():
        raise RuntimeError('destination already exists; inspect before migration')
    if OLD.resolve()!=OLD or NEW.parent.resolve()!=NEW.parent:raise RuntimeError('unexpected profile path')
    NEW.mkdir(mode=0o700);os.chown(NEW,10001,10001)
    # Only the local encryption state and the site's login cookies are needed.
    for rel in ['Local State','Default/Cookies','Default/Network/Cookies']:
        src=OLD/rel;dst=NEW/rel
        if not src.is_file():continue
        if src.resolve()!=src:raise RuntimeError('unexpected session file')
        for parent in reversed(dst.relative_to(NEW).parents):
            directory=NEW/parent
            directory.mkdir(mode=0o700,exist_ok=True);os.chown(directory,10001,10001)
        if src.name=='Cookies':
            with sqlite3.connect(src.as_uri()+'?mode=ro',uri=True) as rd,sqlite3.connect(dst) as wr:
                rd.backup(wr)
                wr.execute("delete from cookies where lower(host_key)!='bilibili.com' and lower(host_key) not like '%.bilibili.com'")
        else:shutil.copyfile(src,dst)
        os.chmod(dst,0o600);os.chown(dst,10001,10001)

CHECK="""import {chromium} from './compositor/node_modules/playwright/index.mjs';
const ctx=await chromium.launchPersistentContext('/opt/lighthouse-hub/data/browser-profiles/oa-bilibili-video',{channel:'chromium',headless:true,chromiumSandbox:true});
try{
const p=ctx.pages()[0];await p.goto('https://t.bilibili.com/',{waitUntil:'domcontentloaded'});
const a=p.locator('a.header-entry-mini:visible');await a.first().waitFor({timeout:25000});if(await a.count()!==1||new URL(await a.getAttribute('href'),p.url()).href.replace(/\\/$/,'')!=='https://space.bilibili.com/'+process.env.OA_TARGET_UID)throw Error('account');
await p.goto('https://member.bilibili.com/platform/upload/video/frame',{waitUntil:'domcontentloaded'});
await p.locator('.bcc-upload .upload-area:visible').waitFor({timeout:25000});await p.waitForTimeout(1200);
if(await p.getByText('继续编辑',{exact:true}).filter({visible:true}).count())throw Error('stale editor');
console.log('verified OA identity and clean editor');
}finally{await ctx.close()}"""

def main():
    os.umask(0o077)
    old=json.loads(docker('inspect',NAME))[0]
    js=(RUNTIME/'browser.mjs').read_bytes()
    before=("const profile='"+str(OLD)+"';").encode();after=("const profile='"+str(NEW)+"';").encode()
    if js.count(before)!=1:raise RuntimeError('unexpected OA browser version')
    seed()
    newjs=RUNTIME/'browser-oa-profile.mjs';newjs.write_bytes(js.replace(before,after));newjs.chmod(0o644)
    cfg=old['Config'].copy();cfg['Image']=old['Image']
    host=old['HostConfig'].copy()
    pairs={str(OLD)+':'+str(OLD)+':rw':str(NEW)+':'+str(NEW)+':rw',
           str(RUNTIME/'browser.mjs')+':'+str(BROWSER)+':ro':str(newjs)+':'+str(BROWSER)+':ro'}
    if not set(pairs)<=set(host['Binds']):raise RuntimeError('unexpected OA mounts')
    host['Binds']=[pairs.get(b,b) for b in host['Binds']]
    cfg['HostConfig']=host
    probe=create(NAME+'-profile-check',{**cfg,'Entrypoint':['node'],'Cmd':['--input-type=module','-e',CHECK],
        'HostConfig':{**host,'RestartPolicy':{'Name':'no','MaximumRetryCount':0}}})
    try:
        docker('start',probe)
        if docker('wait',probe)!='0':raise RuntimeError('OA account or editor check failed')
        print(docker('logs',probe))
    finally:docker('rm',probe)
    replacement=create(NAME+'-isolated',cfg)
    backup=NAME+'-before-profile-split'
    stopped=False
    try:
        # Only switch while the OA worker is sleeping between polls, outside its shared locks.
        top=docker('top',NAME,'-eo','pid,comm,wchan')
        worker=[line.split() for line in top.splitlines() if len(line.split())>=3 and line.split()[1]=='python']
        if len(top.splitlines())!=3 or len(worker)!=1 or 'nanosleep' not in worker[0][2]:raise RuntimeError('OA is busy')
        docker('stop',NAME);stopped=True
        docker('update','--restart=no',NAME);docker('rename',NAME,backup)
        docker('rename',replacement,NAME);docker('start',replacement);time.sleep(3)
        live=json.loads(docker('inspect',replacement))[0]
        if not live['State']['Running'] or any(x['Source']==str(OLD) for x in live['Mounts']):raise RuntimeError('cutover check failed')
        print('OA worker running with isolated profile')
    except BaseException:
        docker('rm','-f',replacement)
        if stopped:
            if json.loads(docker('inspect',old['Id']))[0]['Name']!='/'+NAME:docker('rename',old['Id'],NAME)
            docker('update','--restart='+old['HostConfig']['RestartPolicy']['Name'],old['Id']);docker('start',old['Id'])
        raise
if __name__=='__main__':main()
