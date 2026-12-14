"""One disk-backed part, two immutable original tracks. The V5 queue owns all publishing."""
import hashlib
import math
import os
from pathlib import Path
import shutil
import stat
import sys
import time
import uuid

from adapters.media_tools import process_lines, inspect_media, packet_evidence, empty_evidence
from .errors import HubError
from .locks import resource_guard
from .media_processing import sync_directory
from .replay_multipart_v4 import digest

MODEL = 'direct_tracks_sequential_v1'
RESERVE = 256_000_000

def require(ok,code='ROLLING_EVIDENCE_CHANGED'):
    if not ok:
        raise HubError(code,review=True)

def strategy(plan):
    p=plan['planning_policy']
    size=plan['whole_budget']['source_tracks_bytes']
    seconds=plan['duration']
    if not (p.get('prefer_single_whole_passthrough_v5') and p.get('raw_track_release_after_verified_merge')
            and (size>14_000_000_000 or seconds>36000)):
        return None
    cap=min(14_000_000_000,p['max_part_bytes'])
    count=max(2,math.ceil(seconds/(.92*p['max_part_seconds'])),math.ceil(size/(.85*cap)))
    if count>min(p['max_parts'],6):
        return None
    extra=max(RESERVE,p['workspace_overhead_bytes'])
    work=size+cap+extra
    if work>=plan['whole_budget']['required_working_bytes']:
        return None
    return dict(model=MODEL,parts=count,cap=cap,seconds=seconds,source_bytes=size,
                working_bytes=work,free_bytes=work+p['disk_floor_bytes'],floor=p['disk_floor_bytes'],
                headroom=extra,timeout=p['max_processing_seconds'],packets=p['max_total_packets'],
                max_seconds=p['max_part_seconds'])

def enabled(plan):
    if sys.platform=='linux' and os.environ.get('HUB_DIRECT_REPLAY')=='1':
        return strategy(plan)
    return None

def evaluate(plan,free,standard):
    spec=enabled(plan)
    if spec:
        standard.update(required_free_bytes=spec['free_bytes'],state='ready' if free>=spec['free_bytes'] else 'waiting_resource',
                        resource_model=MODEL)
    return standard

def spec_for(payload):
    spec=payload.get('direct_replay')
    if spec is not None:
        require(spec==strategy(payload['whole_replay_plan']),'ROLLING_PLAN_CHANGED')
    return spec

def checked_path(path):
    require(path.resolve()==path and all(not f.is_symlink() for f in (path,*path.parents)),
            'ROLLING_PATH_INVALID')

def identity(path,check):
    checked_path(path)
    st=path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_nlink==1 and st.st_size>0,'ROLLING_FILE_INVALID')
    key=lambda s:(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
    result=hashlib.sha256()
    with os.fdopen(os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)),'rb') as f:
        require(key(st)==key(os.fstat(f.fileno())))
        next_check=0
        while True:
            if time.monotonic()>=next_check:
                check()
                next_check=time.monotonic()+1
            chunk=f.read(2**20)
            if not chunk:break
            result.update(chunk)
        require(key(st)==key(os.fstat(f.fileno()))==key(path.lstat()))
    return dict(file=str(path),bytes=st.st_size,sha256=result.hexdigest())

def raw_paths(area,plan):
    selected=plan['source_plan_basis']['selected_formats']
    require(len(selected)==2)
    paths=[]
    for f in selected:
        name='stream-'+f['format_id']+'.'+f['ext']
        require(Path(name).name==name and f['ext'] in ('mp4','m4a'))
        path=area/name
        checked_path(path)
        paths.append(path)
    return paths

def compare(path,record,check):
    require(identity(path,check)=={k:record[k] for k in ('file','bytes','sha256')},
            'ROLLING_HASH_MISMATCH')

def guard_space(folder,spec,check):
    check()
    if shutil.disk_usage(folder).free<spec['floor']+spec['headroom']+spec['cap']:
        raise HubError('DISK_LOW',review=True)

def temporary(folder):
    checked_path(folder)
    folder.mkdir(mode=0o700,exist_ok=True)
    checked_path(folder)
    require(folder.is_dir() and folder.stat().st_uid==os.getuid())
    return folder/'.direct-mux.partial'

def discard_temp(path):
    # Reserved path under a single job lock. Never clean up an unknown file.
    checked_path(path)
    if path.exists():
        st=path.lstat()
        require(path.name=='.direct-mux.partial' and st.st_uid==os.getuid()
                and stat.S_ISREG(st.st_mode) and st.st_nlink==1,'ROLLING_STAGING_INVALID')
        path.unlink()
        sync_directory(path.parent)

def produce(paths,tmp,spec,index,check):
    require(sys.platform=='linux' and Path('/proc/self/fd').is_dir(),'ROLLING_LINUX_REQUIRED')
    check()
    discard_temp(tmp)
    guard_space(tmp.parent,spec,check)
    count=spec['parts']
    cmd=[sys.executable,'-IB',str(Path(__file__).resolve().parents[2]/'adapters/rolling_mux.py'),
         *map(str,paths),str(tmp),str(index),str(count),str(spec['seconds']),str(spec['cap']),str(os.getpid())]
    def monitor():
        check()
        if shutil.disk_usage(tmp.parent).free<spec['floor']:
            raise HubError('DISK_LOW',review=True)
    rows=[]
    for line in process_lines(cmd,tmp.parent,spec['timeout'],monitor):
        fields=line.decode('ascii').strip().split(',')
        require(len(fields)==3 and fields[0]==str(100+len(rows)) and len(rows)<count,
                'ROLLING_SEGMENT_ORDER')
        a,b=map(float,fields[1:])
        require(math.isfinite(a) and math.isfinite(b) and 0<=a<b and
                abs(a-(rows[-1][1] if rows else 0))<0.1,'ROLLING_SEGMENT_TIMELINE')
        rows.append([a,b])
    require(len(rows)==count and abs(rows[-1][1]-spec['seconds'])<=2,'ROLLING_SEGMENT_COUNT')
    info=identity(tmp,check)
    require(info['bytes']<=spec['cap'],'ROLLING_PART_TOO_LARGE')
    return info,rows

def stream_match(a,b):
    # Per-segment frame-rate fractions vary with the exact last packet duration.
    def stable(x):
        return {k:{n:v for n,v in t.items() if n not in ('r_frame_rate','avg_frame_rate')} for k,t in x.items()}
    return stable(a)==stable(b)

def make_manifest(area,job,binding,result,check):
    from adapters.ytdlp_highest_v2 import probe_track
    from adapters.ytdlp_replay import source_packet_evidence
    from .youtube_download_v3 import validate_quality
    from .replay_delivery_v5 import _immutable,MANIFEST_VERSION,VERSION
    from .youtube_download_v4 import VERSION as DOWNLOAD_VERSION
    plan=binding['whole_replay_plan']
    spec=spec_for(job['payload'])
    require(spec and spec==binding['direct_replay'] and result['binding_sha256']==digest(binding)
            and result['source_plan']==binding['source_plan'] and
            result['selected_formats']==binding['source_plan']['selected_formats'] and len(result['tracks'])==2)
    paths=raw_paths(area,plan)
    config={}
    tracks=[]
    for kind,path,entry,fmt in zip(('video','audio'),paths,result['tracks'],result['selected_formats']):
        require(all(entry.get(k)==v for k,v in fmt.items()) and entry['bytes']==fmt['filesize'])
        item=identity(path,check)
        require(item['sha256']==entry['sha256'] and item['bytes']==entry['bytes'])
        config[kind],duration=probe_track(path,kind,check)
        require(abs(duration-spec['seconds'])<=2,'ROLLING_DURATION_CHANGED')
        tracks.append(item)
    validate_quality(config['video'],config['audio'],binding)
    raw=source_packet_evidence(paths,check,max_packets=spec['packets'],timeout=spec['timeout'])
    asset=dict(file=None,tracks=tracks,bytes=sum(t['bytes'] for t in tracks),sha256=digest(tracks),
               duration=spec['seconds'],stream_config=config,packet_evidence=raw,
               selected_formats=result['selected_formats'],source_plan=binding['source_plan'])
    require(asset['bytes']==spec['source_bytes'])
    ref=digest(plan)
    outputs=[]
    coverage=[]
    combined=empty_evidence()
    timeline=None
    tmp=temporary(area/'parts-v4')
    for i in range(spec['parts']):
        info,rows=produce(paths,tmp,spec,i,check)
        require(timeline is None or rows==timeline)
        timeline=rows
        actual=inspect_media(tmp,check=check,include_frame_rates=True)
        validate_quality(actual['stream_config']['video'],actual['stream_config']['audio'],binding)
        require(stream_match(actual['stream_config'],config) and actual['duration']<=spec['max_seconds']
                and abs(actual['duration']-(rows[i][1]-rows[i][0]))<=.5,'ROLLING_STREAM_CHANGED')
        after=packet_evidence(tmp,actual['stream_types'],initial=combined,check=check,
                              max_packets=spec['packets'],timeout=spec['timeout'])
        require(all(after[k]['packets']>combined[k]['packets'] for k in ('audio','video')))
        coverage.append(dict(index=i,packet_before=combined,packet_after=after))
        combined=after
        key=digest(dict(version='replay-delivery-output-idempotency-v5',job_id=job['job_id'],
                        whole_plan_sha256=ref,source_sha256=asset['sha256'],processing_model=MODEL,
                        index=i,output_sha256=info['sha256']))
        outputs.append({**info,'file':str(tmp.parent/f'part-{i:03d}.mp4'),'index':i,
                        'duration':actual['duration'],'part_idempotency_key':key})
        check()
        discard_temp(tmp)
    require(combined==raw and abs(sum(o['duration'] for o in outputs)-asset['duration'])<=2,
            'ROLLING_PACKET_CHAIN_MISMATCH')
    for path,item in zip(paths,tracks):compare(path,item,check)
    proof=dict(version=MODEL,source_sha256=asset['sha256'],source_packets=raw,whole_plan_sha256=ref,
               tracks=tracks,timeline=timeline,packet_coverage_verified=True)
    proofref=_immutable(tmp.parent/'manifest.json',proof)
    receipt=dict(source_plan=asset['source_plan'],source_stream_config=config,
                 source_to_parts_packet_coverage_verified=True,track_set_sha256=asset['sha256'],
                 http=result['http'])
    acquisition=dict(version=DOWNLOAD_VERSION,binding_sha256=digest(binding),source_asset=asset,
                     receipt=receipt,publication_authorized=False,human_review=False,creator_original_bytes_verified=False)
    _immutable(area/'verified.json',acquisition)
    delivery=area/'delivery-v5'
    checked_path(delivery)
    delivery.mkdir(mode=0o700,exist_ok=True)
    body=dict(version=MANIFEST_VERSION,processing_model=MODEL,whole_plan_sha256=ref,source=asset,
              outputs=outputs,output_packet_coverage=coverage,processing_evidence=proofref)
    manifest=_immutable(delivery/'manifest.json',body)
    summary=dict(version=VERSION,processing_model=MODEL,outputs=outputs,manifest=manifest['file'],
                 manifest_reference=manifest,whole_plan_sha256=ref,source_sha256=asset['sha256'],
                 source_duration_seconds=asset['duration'],packet_coverage_verified=True,publishable=False)
    return acquisition,summary,body

def check_asset(area,asset,plan,check,deep=False):
    tracks=asset['tracks']
    require(len(tracks)==2 and digest(tracks)==asset['sha256'] and asset['file'] is None)
    paths=raw_paths(area,plan)
    for i,(path,t) in enumerate(zip(paths,tracks)):
        require(set(t)=={'file','bytes','sha256'} and t['file']==str(path) and
                t['bytes']==plan['source_plan_basis']['selected_formats'][i]['filesize'])
        if deep:compare(path,t,check)
    require(sum(t['bytes'] for t in tracks)==asset['bytes'])
    return paths

def prepare(settings,store,job,binding,area,result,check):
    from .replay_delivery_v5 import ReplayDeliveryV5
    with resource_guard(settings.root/'data/locks/heavy'):
        acquired,summary,body=make_manifest(area,job,binding,result,check)
        processor=ReplayDeliveryV5(settings,store,policy=binding['planning_policy'],
                                   plan=binding['whole_replay_plan'],check=check)
        processor._ledger(job,body,summary['manifest_reference'])
        return {**acquired,'direct_delivery':summary}

def process_receipt(settings,store,job,binding,state,acquired,check):
    from .youtube_download_v4 import STATE
    check()
    require(acquired['binding_sha256']==digest(binding) and
            acquired['receipt']['source_to_parts_packet_coverage_verified'] is True)
    state.update(state='parts_verified',source_asset=acquired['source_asset'],
                 receipt=acquired['receipt'],delivery_v5=acquired['direct_delivery'],
                 publishable=False,publication_authorized=False)
    result={**job['result'],STATE:state,'download_performed':True,'publish_performed':False,
            'publication_authorized':False,'human_review':False}
    store.checkpoint(job,'youtube_whole_parts_verified',result)
    return result

def ensure_selected(service,job,binding):
    from .replay_parts_v5 import verified_delivery
    from .db import encode
    check=service.assert_worker_lease
    root=service.settings.root
    with resource_guard(root/'data/locks/heavy'):
        check()
        service._validate_snapshot_binding(job,binding,verify_artifact_hash=False)
        index=service.part_index
        ctx=verified_delivery(service.settings,service.store,binding['download_job_id'],check=check)
        spec=spec_for(ctx['source']['payload'])
        require(spec and ctx['delivery']['processing_model']==MODEL)
        outputs=ctx['delivery']['outputs']
        selected=outputs[index]
        dest=Path(selected['file'])
        paths=check_asset(dest.parent.parent,ctx['asset'],ctx['plan'],check,deep=True)
        with service.store.read_transaction() as db:
            service._previous_parts_complete(job,binding,db)
        # No transaction spans a file operation. A successful, independent
        # public lookup of every predecessor is mandatory, also after restart.
        for prev in outputs[:index]:
            file=Path(prev['file'])
            checked_path(file)
            ident=binding['download_job_id']+':'+str(prev['index'])
            def log(action):
                return service.store.query('SELECT outcome FROM audit WHERE action=? AND target=?',(action,ident))
            intent='rolling_release_intent_v1'
            done='rolling_release_done_v1'
            note=encode(dict(output=prev,manifest_sha256=ctx['manifest']['sha256'],
                             parent=binding['parent_job_id']))
            def write(action):
                check()
                with service.store.transaction() as db:
                    db.execute('INSERT INTO audit(at,principal,action,target,outcome) VALUES(?,?,?,?,?)',
                               (time.time(),'worker:rolling',action,ident,note))
            done_rows=log(done)
            if done_rows:
                require(done_rows==[{'outcome':note}] and not file.exists(),'ROLLING_RELEASE_CONFLICT')
                continue
            old=log(intent)
            if not old:
                require(file.is_file(),'ROLLING_PREVIOUS_FILE_MISSING')
                compare(file,prev,check)
                write(intent)
            else:
                require(old==[{'outcome':note}])
            if file.exists():
                st=file.lstat()
                compare(file,prev,check)
                check()
                require(st==file.lstat() and st.st_nlink==1 and st.st_uid==os.getuid())
                file.unlink()
                sync_directory(file.parent)
            write(done)
        checked_path(dest)
        require(not any(os.path.lexists(o['file']) for o in outputs[index+1:]),'ROLLING_FUTURE_OUTPUT_PRESENT')
        if dest.exists():
            compare(dest,selected,check)
            return
        tmp=temporary(dest.parent)
        info,_=produce(paths,tmp,spec,index,check)
        require(info['sha256']==selected['sha256'] and info['bytes']==selected['bytes'],
                'ROLLING_REPRODUCTION_MISMATCH')
        check()
        with tmp.open('rb') as stream:os.fsync(stream.fileno())
        require(not os.path.lexists(dest))
        os.rename(tmp,dest)
        sync_directory(dest.parent)
        compare(dest,selected,check)

def remaining_files(ctx):
    # Group retention calls this only with a verified manifest. Prior pieces
    # have independent receipt + release records. Both originals remain.
    return [*ctx['asset']['tracks'],ctx['delivery']['outputs'][-1]]
