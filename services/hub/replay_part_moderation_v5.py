"""Finite independent V5 per-part lookup jobs. No upload, reserve, submit or root grant.

Pending moderation and an unresolved send both retain the original parent
attempt and publication key. A missing submit intent is never permission to
send again. Actual platform-attempt counting starts after profile/heavy locks.
"""
from copy import deepcopy
from datetime import datetime,timezone
from pathlib import Path
from urllib.parse import urlsplit,urljoin,parse_qsl
import hashlib,json,re,time,uuid

from .db import encode
from .errors import HubError
from .locks import resource_guard
from .replay_parts_v5 import ReplayPartVideoWeb,ReplayPartGroupsV5,POLICY,PART_JOB_TYPES,STATE,KIND,index_from_job,document,reference_body
from .replay_moderation_common import assert_lookup_lease,day_bounds
from .youtube_download import digest
from .worker import Worker

LOOKUP_JOB_TYPE='replay_part_lookup_v5'
LOOKUP_PRINCIPAL='worker:replay-part-lookup-v5'
VERSION='replay-part-moderation-v5'
PAYLOAD_VERSION='replay-part-read-only-lookup-v5'
TABLE='replay_part_lookup_schedule_v5'
ATTEMPTS='replay_part_lookup_attempts_v5'
PLAYER_TIMEOUTS=('REPLAY_PART_NEAR_END_SEEK_UNKNOWN','REPLAY_PART_NEAR_END_PLAY_UNKNOWN')
PLAYER_TIMEOUT_LIMIT=3
WAIT_REASONS={
    'public_inventory_incomplete':'REPLAY_DRAFT_PUBLIC_INVENTORY_INCOMPLETE',
    'publication_not_observed':'REPLAY_LATER_PUBLICATION_NOT_OBSERVED',
    'public_result_not_ready':'REPLAY_LATER_PUBLIC_NOT_READY',
}
MANAGER_REASONS=('REPLAY_LATER_MANAGER_LIST_UNSTABLE','REPLAY_LATER_MANAGER_PAGE_LIMIT',
                 'REPLAY_LATER_MANAGER_PAGINATION_INCOMPLETE')


def _lookup_round(root,parent,state):
    folder=root/'media'/parent['job_id']/'replay-browser-part-v5'/state['attempt_id']/'later-lookups-v2'
    if folder.resolve()!=folder:fail('REPLAY_PART_LOOKUP_EVIDENCE_INVALID')
    seen={p.name for p in folder.iterdir()} if folder.exists() else set()
    return folder,seen,(time.time_ns()//1_000_000)/1000


def _waiting_reason(native):
    state=native.get('state')
    if state=='public_inventory_incomplete' and native.get('manager_reason') in MANAGER_REASONS:
        return native['manager_reason']
    return WAIT_REASONS.get(state,'REPLAY_PART_LOOKUP_NOT_OBSERVED') if isinstance(state,str) else 'REPLAY_PART_LOOKUP_NOT_OBSERVED'

def fail(code):raise HubError(code,review=True)
def limits(settings):
    result={k:settings.config.get('part_lookup_'+k,v) for k,v in
        {'fast_seconds':300,'slow_seconds':1800,'max_hours':48,'daily_polls':96,'daily_attempts':384,'total_polls':192}.items()}
    ranges={'fast_seconds':(60,600),'slow_seconds':(300,3600),'max_hours':(1,48),'daily_polls':(1,1000),
        'daily_attempts':(1,4000),'total_polls':(1,1000)}
    if any(type(result[k]) is not int or not low<=result[k]<=high for k,(low,high) in ranges.items()):fail('REPLAY_PART_LOOKUP_POLICY_INVALID')
    return result

def initialize(store):
    with store.transaction() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS replay_part_lookup_schedule_v5(parent_job_id TEXT PRIMARY KEY,
            binding_sha256 TEXT NOT NULL,intent_sha256 TEXT,first_seen REAL NOT NULL,deadline REAL NOT NULL,
            next_check REAL, polls_total INTEGER NOT NULL,active_child_id TEXT,status TEXT NOT NULL,record TEXT NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS replay_part_lookup_attempts_v5(id TEXT PRIMARY KEY,
            child_job_id TEXT NOT NULL,lease_owner TEXT NOT NULL,parent_job_id TEXT NOT NULL,started_at REAL NOT NULL,
            state TEXT NOT NULL,code TEXT,UNIQUE(child_job_id,lease_owner))''')

def parent_context(settings,store,service,parent_id):
    parent,binding,state=service.snapshot(parent_id,write=False)
    try:valid_attempt=str(uuid.UUID(state.get('attempt_id','')))==state.get('attempt_id')
    except (ValueError,TypeError,AttributeError):valid_attempt=False
    if (parent['job_type']!=service.JOB_TYPE or index_from_job(parent)!=service.part_index or
            type(binding.get('part_index')) is not int or binding['part_index']!=service.part_index or
            type(binding.get('part_count')) is not int or not service.part_index<binding['part_count']<=32 or
            parent['policy_version']!=POLICY or parent['source_platform']!='youtube' or parent['queue']!='video' or
            parent['state'] not in ('awaiting_moderation','publish_unknown') or parent['lease_owner'] is not None or parent['lease_until'] is not None or
            state.get('state') not in ('awaiting_moderation','submit_unknown','submitting') or state.get('public_submission_approved') is not False or
            binding.get('human_review') is not False or binding['site_uid']!=str(settings.config['target_bilibili_site_uid']) or
            binding['source_id']!=parent['source_id'] or binding['source_url']!='https://www.youtube.com/watch?v='+parent['source_id'] or
            digest(binding['metadata'])!=binding['metadata_sha256'] or not valid_attempt):fail('REPLAY_PART_LOOKUP_PARENT_SCOPE_REQUIRED')
    rows=store.query("SELECT * FROM publications WHERE job_id=? AND idempotency_key=?",(parent_id,state['key']))
    if len(rows)!=1:fail('REPLAY_PART_LOOKUP_PUBLICATION_REQUIRED')
    pub=rows[0];known=parent['external_publish_id'];previous=state.get('result_observation')
    if (pub['job_id']!=parent_id or pub['kind']!=service.KIND or pub['idempotency_key']!=state['key'] or
            pub['source_platform']!='youtube' or pub['source_id']!=parent['source_id'] or
            pub['account_id']!='site_uid:'+binding['site_uid'] or pub['platform']!='bilibili' or
            pub['state'] not in ('dispatching','unknown','awaiting_moderation')):fail('REPLAY_PART_LOOKUP_PUBLICATION_REQUIRED')
    if known is not None:
        if (not re.fullmatch('BV[A-Za-z0-9]{10}',known) or pub['external_id']!=known or pub['external_url']!='https://www.bilibili.com/video/'+known or
                not previous or previous.get('external_id')!=known or previous.get('state')!='awaiting_moderation' or state['state']!='awaiting_moderation' or
                previous.get('version')!=service.RESULT_OBSERVATION_VERSION or previous.get('attempt_id')!=state['attempt_id'] or
                previous.get('site_uid')!=binding['site_uid'] or previous.get('source_url')!=binding['source_url'] or
                previous.get('metadata_sha256')!=binding['metadata_sha256']):
            fail('REPLAY_PART_LOOKUP_KNOWN_BV_CHANGED')
    elif (pub['external_id'] is not None or pub['external_url'] is not None or previous or parent['state']!='publish_unknown' or
            state['state'] not in ('submit_unknown','submitting') or pub['state'] not in ('dispatching','unknown')):fail('REPLAY_PART_LOOKUP_UNKNOWN_BINDING_REQUIRED')
    file=settings.root/'media'/parent_id/'replay-native-intents/public-submit.json'
    try:intent,ref=document(settings.root,file,maximum=1_000_000)
    except (HubError,OSError):fail('REPLAY_PART_LOOKUP_SUBMIT_INTENT_REQUIRED')
    base=service._native_base(parent,binding,state)
    if (intent.get('version')!='replay-part-one-use-intent-v5' or intent.get('kind')!='public-submit' or
            any(intent.get(k)!=v or type(intent.get(k)) is not type(v) for k,v in base.items()) or
            intent.get('reservation',{}).get('idempotency_key')!=state['key']):fail('REPLAY_PART_LOOKUP_SUBMIT_INTENT_REQUIRED')
    try:created=datetime.fromisoformat(intent['created_at'].replace('Z','+00:00'))
    except (ValueError,KeyError,AttributeError):fail('REPLAY_PART_LOOKUP_SUBMIT_INTENT_REQUIRED')
    if created.tzinfo is None or created.timestamp()>time.time()+30:fail('REPLAY_PART_LOOKUP_SUBMIT_INTENT_REQUIRED')
    return parent,binding,state,pub,ref,created.timestamp()

def child_payload(context,number):
    parent,binding,state,pub,ref,_=context
    return {'version':PAYLOAD_VERSION,'parent_publish_job_id':parent['job_id'],'part_index':binding['part_index'],
        'part_job_type':parent['job_type'],'group_parent_job_id':binding['parent_job_id'],'parent_binding_sha256':digest(binding),
        'attempt_id':state['attempt_id'],'site_uid':binding['site_uid'],'source_id':parent['source_id'],
        'source_url':binding['source_url'],'metadata_sha256':binding['metadata_sha256'],'publication_key':state['key'],
        'external_id':parent['external_publish_id'],'submit_intent':ref,'poll_number':number,
        'human_review':False,'publication_authorized':False}

def assert_child(store,job):return assert_lookup_lease(store,job,job_type=LOOKUP_JOB_TYPE,policy=POLICY)

def lookup_context(settings,store,service,child,*,now=None):
    assert_child(store,child);p=child['payload'];context=parent_context(settings,store,service,p.get('parent_publish_job_id'))
    rows=store.query('SELECT * FROM '+TABLE+' WHERE parent_job_id=?',(p.get('parent_publish_job_id'),))
    if (len(rows)!=1 or rows[0]['active_child_id']!=child['job_id'] or rows[0]['status']!='waiting' or
            (time.time() if now is None else now)>=rows[0]['deadline'] or p!=child_payload(context,rows[0]['polls_total'])):
        fail('REPLAY_PART_LOOKUP_CHILD_PARENT_CHANGED')
    return context,rows[0]

class LookupService(ReplayPartVideoWeb):
    def __init__(self,*a,**k):super().__init__(*a,**k);self._lookup_job=None
    def _operator(self,principal):
        if principal==LOOKUP_PRINCIPAL and self._lookup_job is not None:
            lookup_context(self.settings,self.store,self,self._lookup_job);return
        return super()._operator(principal)
    def assert_worker_lease(self):
        if self._lookup_job is not None:return assert_child(self.store,self._lookup_job)
        return super().assert_worker_lease()
    def _checkpoint_matches(self,current,job):
        if self._lookup_job is not None:
            context,_=lookup_context(self.settings,self.store,self,self._lookup_job)
            if context[0]['job_id']!=job['job_id']:return False
        return super()._checkpoint_matches(current,job)
    def record_lookup(self,child,observation,*,result_reference):
        context,_=lookup_context(self.settings,self.store,self,child)
        if self._lookup_job is not None:fail('REPLAY_PART_LOOKUP_CONTEXT_ALREADY_BOUND')
        self._lookup_job=child
        try:return self.record_result(LOOKUP_PRINCIPAL,context[0]['job_id'],observation,lookup=True,result_reference=result_reference)
        finally:self._lookup_job=None

    def pending_evidence(self,context,round_,*,pending=None,timeout=None):
        """Return a hint for the read-only schedule, never a publication receipt.

        The native process creates one UUID directory per lookup. The profile
        lock covers the snapshot, this RPC and the subsequent file checks.
        """
        from .replay_part_public_evidence_v5 import common,manager_video_url,title_display_matches,video_url
        from .replay_video_web import _timestamp
        parent,binding,state,_,_,_=context
        root=self.settings.root
        base=self._native_base(parent,binding,state)
        folder,existing,started=round_
        now=time.time()
        def check(condition):
            if not condition:fail('REPLAY_PART_LOOKUP_EVIDENCE_INVALID')
        def scoped(value,*,seek=False):
            common(base,value,now,_timestamp,allow_seek=seek)
            check(_timestamp(value['observed_at'])>=started)
        try:
            check(folder.resolve()==folder)
            output,=(p for p in folder.iterdir() if p.name not in existing)
            check(output.resolve()==output and output.is_dir() and str(uuid.UUID(output.name))==output.name)
            if timeout is not None:
                check(timeout in PLAYER_TIMEOUTS)
                obs,proof=document(root,output/'publication-observed.json')
                scoped(obs,seek=True)
                check(obs['version']=='replay-part-publication-observed-v5' and obs['player_seeks']==1
                      and obs['reason']==timeout)
                bv=obs['external_id']
                check(isinstance(bv,str) and video_url(obs['visible_dom']['url'],bv))
            else:
                obs=pending['result_observation']
                scoped(obs)
                bv=obs['candidate_external_id']
                check(obs['version']=='replay-part-native-pending-observation-v5'
                      and obs['state']==pending['state']=='awaiting_moderation'
                      and obs['manager_observation']==pending['manager_observation']
                      and pending['candidate_external_id']==bv and obs['public_accessible'] is False
                      and obs['server_file_hash_verified'] is False and obs['human_review'] is False)
                proof=obs['manager_observation']
            check(bv is None or (isinstance(bv,str) and re.fullmatch('BV[A-Za-z0-9]{10}',bv)))
            manager=reference_body(root,obs['manager_observation'],expected=output/'manager-row.json')
            scoped(manager)
            known=parent['external_publish_id']
            dom=manager['visible_dom']
            check(manager['version']=='replay-native-manager-row-v2' and manager['known_external_id']==known
                  and known in (None,bv) and dom['url']=='https://member.bilibili.com/platform/upload-manager/article'
                  and dom['truncated'] is False and 0<len(dom['rows'])<=60)
            matches=[r for r in dom['rows'] if any(title_display_matches(a.get('text'),binding['metadata']['title'])
                                                     for a in r['title_links'])]
            check(len(matches)==1 and matches[0]==manager['selected_row'])
            row=matches[0]
            check({'article-card','clearfix','v2'}<=set(row['class'].split())
                  and row['row_text_truncated'] is False and len(row['title_links'])==len(row['covers'])==1)
            title,cover=row['title_links'][0],row['covers'][0]
            check(title['visible'] is cover['visible'] is True and title['tag']==cover['tag']=='A'
                  and {'name','ellipsis'}<=set(title['class'].split()) and 'cover-wrp' in cover['class'].split())
            hints={'evidence_sha256':proof['sha256']}
            if bv is not None:
                check(manager_video_url(title,bv) and manager_video_url(cover,bv))
                hints['candidate_external_id']=bv
            if timeout is None:
                lines=[v.strip() for v in row['row_text'].splitlines()]
                labels=[s for s in ('转码中','审核中') if s in lines]
                check(labels and labels==obs['native_status_labels'])
                # Moderation may finish while transcoding continues. This is
                # display evidence only and is never proof of public playback.
                if '审核通过' in lines and '审核中' not in labels:
                    labels.append('审核通过')
                hints['native_status_labels']=labels
                hints['last_code']='REPLAY_PART_PENDING_MODERATION' if '审核中' in labels else 'REPLAY_PART_PENDING_TRANSCODING'
            return hints
        except (HubError,ValueError,OSError,KeyError,AttributeError,TypeError,OverflowError,RecursionError):
            fail('REPLAY_PART_LOOKUP_EVIDENCE_INVALID')

    def record_draft_lookup(self,child,observation,*,result_reference):
        """Save a source-bound native draft location; never complete or resend."""
        context,_=lookup_context(self.settings,self.store,self,child)
        parent,binding,state,pub,_,_=context
        if parent['external_publish_id'] is not None or self._lookup_job is not None:fail('REPLAY_PART_DRAFT_CONTEXT_REQUIRED')
        base=self._native_base(parent,binding,state)
        def check():return lookup_context(self.settings,self.store,self,child)
        def require(value):
            if not value:fail('REPLAY_PART_DRAFT_EVIDENCE_REQUIRED')
        def link(value):
            u=urlsplit(urljoin('https://member.bilibili.com',value));query=parse_qsl(u.query,keep_blank_values=True)
            require(u.scheme=='https' and u.netloc=='member.bilibili.com' and u.path=='/platform/upload/video/frame' and not u.fragment and
                sorted(k for k,v in query)==['draftId','type'] and dict(query)['type']=='draft' and re.fullmatch('[1-9][0-9]{0,17}',dict(query)['draftId']))
            return dict(query)['draftId'],u.geturl()
        folder=self.settings.root/'media'/parent['job_id']/'replay-browser-part-v5'/state['attempt_id']/'later-lookups-v2'
        require(isinstance(result_reference,dict) and Path(result_reference.get('file','')).name=='draft-observation.json')
        output=Path(result_reference['file']).parent
        require(output.parent==folder and re.fullmatch('[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}',output.name))
        def raw(ref,name):
            value=reference_body(self.settings.root,ref,expected=output/name,check=check)
            require(all(value.get(k)==v and type(value.get(k)) is type(v) for k,v in base.items()))
            require(all(type(value.get(k)) is int and value[k]==0 for k in ('file_selections','save_clicks','submit_clicks','player_seeks')) and value.get('source_or_media_modified') is False)
            return value
        saved=raw(result_reference,'draft-observation.json');require(saved==observation)
        require(saved.get('version')=='replay-part-native-draft-observation-v5' and saved.get('state')=='draft_found' and saved.get('read_only') is True and
            all(saved.get(k) is False for k in ('public_accessible','server_file_hash_verified','human_review','publication_authorized')) and
            saved.get('navigation_actions')=={'draft_tab_clicks':1,'draft_editor_navigations':1})
        observed=datetime.fromisoformat(saved['observed_at'].replace('Z','+00:00'))
        require(observed.tzinfo is not None and -30<=time.time()-observed.timestamp()<=300)
        manager=raw(saved['manager_observation'],'manager-row.json')
        require(manager.get('selected_row') is None and manager.get('known_external_id') is None and manager['visible_dom']['truncated'] is False and
            type(manager['visible_dom'].get('declared_all_count')) is int and manager['visible_dom']['declared_all_count']==len(manager['visible_dom']['rows']) and
            not any(a['text']==binding['metadata']['title'] for row in manager['visible_dom']['rows'] for a in row['title_links']))
        drafts=raw(saved['draft_manager_observation'],'draft-manager.json');editor=raw(saved['draft_editor_observation'],'draft-editor.json')
        for value,version in ((drafts,'replay-part-native-draft-manager-v5'),(editor,'replay-part-native-draft-editor-v5')):
            require(value.get('version')==version and value.get('read_only') is True)
            identity=value['account_observation'];u=urlsplit(urljoin('https://t.bilibili.com/',identity['profile_href']))
            require(identity['site_uid']==binding['site_uid'] and identity['url']=='https://t.bilibili.com/' and
                u.scheme=='https' and u.netloc=='space.bilibili.com' and u.path in ('/'+binding['site_uid'],'/'+binding['site_uid']+'/') and not u.query and not u.fragment)
            reference_body(self.settings.root,value['screenshot'],expected=output/('draft-manager.png' if value is drafts else 'draft-editor.png'),maximum=5_000_000,check=check,json_body=False)
        dom=drafts['visible_dom'];count=drafts['declared_draft_count']
        require(type(count) is int and 1<=count<=60 and dom['section_count']==1 and dom['truncated'] is False and len(dom['rows'])==count and
            len(dom['pagination'])==1 and re.fullmatch(r'\s*共\s*1\s*页\s*/\s*'+str(count)+r'\s*个\s*[，,]?\s*',dom['pagination'][0]) and dom['selected_pages']==['1'])
        matches=[];ids=set()
        for row in dom['rows']:
            require(len(row['titles'])==len(row['covers'])==len(row['saved_times'])==1 and len(row['titles'][0]['links'])==len(row['covers'][0]['alts'])==1)
            title=row['titles'][0];a=title['links'][0];identity=link(a['href'])
            require(identity==link(row['covers'][0]['href']) and title['title']==a['text']==row['covers'][0]['alts'][0] and identity[0] not in ids)
            ids.add(identity[0])
            if a['text']==binding['metadata']['title']:matches.append((identity,row['saved_times'][0]))
        require(len(matches)==1 and matches[0]==(link(saved['draft_url']),saved['saved_at_text']) and matches[0][0][0]==saved['draft_id'])
        require(link(editor['visible_dom']['url'])==matches[0][0] and editor['visible_dom']['title']==binding['metadata']['title'] and editor['visible_dom']['source_url']==binding['source_url'])
        check();self._lookup_job=child
        try:
            return self._update(LOOKUP_PRINCIPAL,parent,{**state,'draft_observation':saved,'draft_observation_reference':result_reference},
                job_state=parent['state'],stage='replay_part_native_draft_observed',code=parent['error_code'])
        finally:self._lookup_job=None

def schedule_tick(settings,store,service=None,*,now=None):
    now=time.time() if now is None else now;cfg=limits(settings);initialize(store)
    start,end=day_bounds(now);out={'version':VERSION,'scheduled':[],'stalled':[],'blocked':[],'external_calls':0,'submissions':0,'parent_attempts_reset':False}
    with resource_guard(settings.root/'data/locks/part-lookup-schedule-v5'):
        placeholders=','.join('?' for _ in PART_JOB_TYPES)
        ids=store.query("SELECT job_id FROM jobs WHERE job_type IN ("+placeholders+") AND policy_version=? AND source_platform='youtube' AND state IN ('awaiting_moderation','publish_unknown') ORDER BY created_at,job_id",(*PART_JOB_TYPES,POLICY))
        for identity in ids:
            parent=store.get(identity['job_id']);rows=store.query('SELECT * FROM '+TABLE+' WHERE parent_job_id=?',(parent['job_id'],));old=rows[0] if rows else None
            try:
                selected=service or LookupService(settings,store,part_index=index_from_job(parent))
                context=parent_context(settings,store,selected,parent['job_id']);code=None
            except HubError as exc:context=None;code=exc.code
            with store.transaction() as db:
                current=db.execute('SELECT * FROM jobs WHERE job_id=?',(parent['job_id'],)).fetchone()
                if not current or current['payload']!=encode(parent['payload']) or current['state']!=parent['state'] or current['updated_at']!=parent['updated_at']:continue
                row=db.execute('SELECT * FROM '+TABLE+' WHERE parent_job_id=?',(parent['job_id'],)).fetchone()
                if old and (not row or dict(row)!=old):continue
                if row is None:
                    first=min(now,context[5] if context else parent['updated_at']);deadline=first+cfg['max_hours']*3600
                    db.execute('INSERT INTO '+TABLE+' VALUES(?,?,?,?,?,?,0,NULL,?,?)',(parent['job_id'],digest(parent['payload']),context[4]['sha256'] if context else None,
                        first,deadline,now,'waiting' if context else 'blocked',encode({'last_code':code})))
                    row=db.execute('SELECT * FROM '+TABLE+' WHERE parent_job_id=?',(parent['job_id'],)).fetchone()
                row=dict(row)
                active=db.execute('SELECT state FROM jobs WHERE job_id=?',(row['active_child_id'],)).fetchone() if row['active_child_id'] else None
                running=bool(active and active['state'] in ('pending','processing','retry_scheduled'))
                if now>=row['deadline'] or row['polls_total']>=cfg['total_polls'] and not running:
                    if row['status']!='stalled':
                        db.execute('UPDATE '+TABLE+" SET status='stalled',next_check=NULL,record=? WHERE parent_job_id=?",(encode({**json.loads(row['record']),'last_code':'REPLAY_PART_LOOKUP_TIME_OR_POLL_LIMIT'}),parent['job_id']))
                        store._event(db,'pipeline.stalled',{'job_id':parent['job_id'],'code':'REPLAY_PART_LOOKUP_TIME_OR_POLL_LIMIT'})
                        store._event(db,'task.failed',{'job_id':parent['job_id'],'code':'REPLAY_PART_LOOKUP_TIME_OR_POLL_LIMIT','lookup_only':True})
                    out['stalled'].append(parent['job_id']);continue
                if code:
                    if old is None or row['status']!='blocked' or json.loads(row['record']).get('last_code')!=code:
                        store._event(db,'review.required',{'job_id':parent['job_id'],'code':code,'lookup_only':True})
                    db.execute('UPDATE '+TABLE+" SET status='blocked',record=?,next_check=? WHERE parent_job_id=?",(encode({'last_code':code}),now+cfg['fast_seconds'],parent['job_id']))
                    out['blocked'].append({'job_id':parent['job_id'],'code':code});continue
                if row['binding_sha256']!=digest(context[1]) or row['intent_sha256'] not in (None,context[4]['sha256']):
                    db.execute('UPDATE '+TABLE+" SET status='blocked',record=? WHERE parent_job_id=?",(encode({'last_code':'REPLAY_PART_LOOKUP_BINDING_CHANGED'}),parent['job_id']));continue
                if row['active_child_id']:
                    child=db.execute('SELECT * FROM jobs WHERE job_id=?',(row['active_child_id'],)).fetchone()
                    if child and child['state'] in ('pending','processing','retry_scheduled'):continue
                    if child and child['state'] in ('auth_expired','awaiting_review'):
                        db.execute('UPDATE '+TABLE+" SET status='blocked',record=? WHERE parent_job_id=?",(encode({**json.loads(row['record']),'last_code':child['error_code']}),parent['job_id']));continue
                if row['next_check'] is None or row['next_check']>now:continue
                if db.execute("SELECT paused FROM pipelines WHERE name='video'").fetchone()['paused']:continue
                daily=db.execute("SELECT COUNT(*) FROM jobs WHERE job_type=? AND policy_version=? AND created_at>=? AND created_at<?",(LOOKUP_JOB_TYPE,POLICY,start,end)).fetchone()[0]
                spent=db.execute('SELECT COUNT(*) FROM '+ATTEMPTS+' WHERE started_at>=? AND started_at<?',(start,end)).fetchone()[0]
                if daily>=cfg['daily_polls'] or spent>=cfg['daily_attempts']:
                    db.execute('UPDATE '+TABLE+' SET next_check=? WHERE parent_job_id=?',(min(end,row['deadline']),parent['job_id']));continue
                ident=str(uuid.uuid4());number=row['polls_total']+1;payload=child_payload(context,number)
                db.execute("INSERT INTO jobs(job_id,source_platform,source_id,job_type,queue,state,created_at,updated_at,policy_version,payload) VALUES(?,'bilibili',?,?,'video','pending',?,?,?,?)",
                    (ident,parent['job_id']+':lookup:'+str(number),LOOKUP_JOB_TYPE,now,now,POLICY,encode(payload)))
                interval=cfg['fast_seconds'] if now-row['first_seen']<3600 else cfg['slow_seconds']
                db.execute('UPDATE '+TABLE+" SET intent_sha256=?,polls_total=?,active_child_id=?,status='waiting',next_check=?,record=? WHERE parent_job_id=?",
                    (context[4]['sha256'],number,ident,now+interval,row['record'],parent['job_id']))
                out['scheduled'].append(ident);break
    return out

class QueueView:
    def __init__(self,store):self.store=store
    def __getattr__(self,name):return getattr(self.store,name)
    def beat(self,name):self.store.beat('worker:video-part-moderation-v5')
    def claim(self,queue,lease_seconds,max_attempts,*,job_types=None):
        if queue!='moderation':raise ValueError('REPLAY_PART_LOOKUP_QUEUE_SCOPE')
        from .job_scope import job_type_filter
        scope,types=job_type_filter(job_types)
        now=time.time();owner=str(uuid.uuid4())
        with self.store.transaction() as db:
            if db.execute("SELECT paused FROM pipelines WHERE name='video'").fetchone()['paused']:return None
            row=db.execute(f"SELECT job_id FROM jobs WHERE queue='video' AND {scope} AND source_platform='bilibili' AND job_type=? AND policy_version=? AND state IN ('pending','retry_scheduled') AND next_run<=? AND attempts<? ORDER BY created_at,job_id LIMIT 1",(*types,LOOKUP_JOB_TYPE,POLICY,now,max_attempts)).fetchone()
            if not row:return None
            db.execute("UPDATE jobs SET state='processing',attempts=attempts+1,lease_owner=?,lease_until=?,updated_at=? WHERE job_id=?",(owner,now+lease_seconds,now,row['job_id']))
        return self.store.get(row['job_id'])
    def recover(self,queue,max_attempts,*,all_processing=False,job_types=None):
        if queue!='moderation':raise ValueError('REPLAY_PART_LOOKUP_QUEUE_SCOPE')
        from .job_scope import job_type_filter
        from .locks import require_queue_lock
        scope,types=job_type_filter(job_types)
        if all_processing:require_queue_lock(self.store,queue)
        now=time.time()
        with self.store.transaction() as db:
            rows=db.execute(f"SELECT * FROM jobs WHERE queue='video' AND {scope} AND source_platform='bilibili' AND job_type=? AND policy_version=? AND state='processing' AND (? OR lease_until<?)",(*types,LOOKUP_JOB_TYPE,POLICY,all_processing,now)).fetchall()
            for row in rows:
                state='failed' if row['attempts']>=max_attempts else 'retry_scheduled'
                db.execute('UPDATE jobs SET state=?,error_code=?,lease_owner=NULL,lease_until=NULL,next_run=?,updated_at=? WHERE job_id=?',(state,'REPLAY_PART_LOOKUP_INTERRUPTED',now,now,row['job_id']))
                if state=='failed':self.store._event(db,'task.failed',{'job_id':row['job_id'],'code':'REPLAY_PART_LOOKUP_RETRY_EXHAUSTED','lookup_only':True})
        return len(rows)

class LookupWorker(Worker):
    def _defer_resource_busy(self,job):
        assert_child(self.store,job);now=time.time()
        with self.store.transaction() as db:
            row=db.execute('SELECT * FROM jobs WHERE job_id=?',(job['job_id'],)).fetchone()
            launched=db.execute('SELECT 1 FROM '+ATTEMPTS+' WHERE child_job_id=? AND lease_owner=?',(job['job_id'],job['lease_owner'])).fetchone()
            if not row or row['lease_owner']!=job['lease_owner'] or row['state']!='processing':return False
            used=row['attempts'] if launched else row['attempts']-1
            state='failed' if used>=self.settings.config['max_attempts'] else 'retry_scheduled'
            db.execute('UPDATE jobs SET state=?,attempts=?,error_code=?,lease_owner=NULL,lease_until=NULL,next_run=?,updated_at=? WHERE job_id=?',(state,used,'REPLAY_PART_LOOKUP_RESOURCE_BUSY',now+30,now,job['job_id']))
            if state=='failed':self.store._event(db,'task.failed',{'job_id':job['job_id'],'code':'REPLAY_PART_LOOKUP_RETRY_EXHAUSTED','lookup_only':True})
        return True

class LookupHandler:
    def __init__(self,settings,store,*,service=None,browser=None,manifest_builder=None):
        self.settings,self.store=settings,store;self.service=service
        self.browser,self.manifest_builder=browser,manifest_builder
    def process(self,child):
        index=child['payload'].get('part_index')
        if type(index) is not int or not 0<=index<32:fail('REPLAY_PART_LOOKUP_ORDINAL_REQUIRED')
        service=self.service or LookupService(self.settings,self.store,part_index=index)
        context,row=lookup_context(self.settings,self.store,service,child);cfg=limits(self.settings)
        def check():return lookup_context(self.settings,self.store,service,child)
        def before_launch():
            check();now=time.time();start,end=day_bounds(now)
            with self.store.transaction() as db:
                current=db.execute('SELECT state,lease_owner,lease_until,payload FROM jobs WHERE job_id=?',(child['job_id'],)).fetchone()
                if (not current or current['state']!='processing' or current['lease_owner']!=child['lease_owner'] or
                        (current['lease_until'] or 0)<=now or current['payload']!=encode(child['payload'])):raise RuntimeError('LEASE_LOST')
                count=db.execute('SELECT COUNT(*) FROM '+ATTEMPTS+' WHERE started_at>=? AND started_at<?',(start,end)).fetchone()[0]
                if count>=cfg['daily_attempts']:raise HubError('REPLAY_PART_LOOKUP_DAILY_ATTEMPT_LIMIT',retryable=True,retry_after=end-now)
                db.execute('INSERT INTO '+ATTEMPTS+' VALUES(?,?,?,?,?,?,NULL)',(str(uuid.uuid4()),child['job_id'],child['lease_owner'],context[0]['job_id'],now,'reserved'))
        if self.browser is None or self.manifest_builder is None:
            from .replay_part_publish_worker_v5 import PartReplayBrowser,part_replay_manifest
            self.browser=self.browser or PartReplayBrowser(self.settings);self.manifest_builder=self.manifest_builder or part_replay_manifest
        parent,binding,state,_,_,_=context
        manifest=self.manifest_builder(self.settings,self.store,parent,binding,state,state['attempt_id'],require_cover=False)
        options={}
        if (self.settings.root/'config/bilibili-video-handoff-v5.json').exists():
            from .replay_part_owner_handoff_v5 import record_lookup_handoff
            options['owner_handoff']=lambda body,ref:record_lookup_handoff(service,child,body,ref)
        evidence={}
        deferred_error=None
        player_timeout=None
        with self.browser.session(manifest,assert_lease=check,before_launch=before_launch,**options) as session:
            round_=_lookup_round(self.settings.root,parent,state)
            try:
                value=session.operation('lookup',**({'external_id':child['payload']['external_id']} if child['payload']['external_id'] else {}))
            except HubError as exc:
                if exc.code in PLAYER_TIMEOUTS:
                    player_timeout=exc.code
                    value={'state':'unknown'}
                    try:
                        evidence=service.pending_evidence(context,round_,timeout=exc.code)
                    except HubError as invalid:
                        # A missing, stale or ambiguous directory cannot justify another poll.
                        deferred_error=exc.code
                        evidence={'evidence_code':invalid.code}
                elif exc.code in ('REPLAY_PART_OWNER_VERIFIED_RECONCILE_REQUIRED','REPLAY_PART_OWNER_RECONCILE_REQUIRED'):
                    # Owner inspection ended. It is never a second submit.
                    value={'state':'unknown','owner_handoff_ended':True}
                    evidence={'last_code':exc.code}
                else:
                    raise
            check()
            observation=value.get('result_observation')
            if isinstance(observation,dict) and observation.get('version')=='replay-part-native-pending-observation-v5':
                try:
                    evidence=service.pending_evidence(context,round_,pending=value)
                except HubError as invalid:
                    deferred_error=invalid.code
                    evidence={'last_code':invalid.code}
        result_ref=value.get('result_reference')
        outcome='unknown';unverified=None
        draft=value.get('native_result_evidence',{})
        if player_timeout:
            outcome='public_verification_pending'
            evidence['last_code']=player_timeout
        elif draft.get('state')=='draft_found':
            service.record_draft_lookup(child,draft.get('draft_observation'),result_reference=draft.get('draft_reference'));outcome='draft_found'
        elif observation is not None:
            if not isinstance(observation,dict) or observation.get('state') not in ('awaiting_moderation','completed','failed'):fail('REPLAY_PART_LOOKUP_RESULT_REFERENCE_REQUIRED')
            if observation['state']=='completed':
                if not isinstance(result_ref,dict):fail('REPLAY_PART_LOOKUP_RESULT_REFERENCE_REQUIRED')
                service.record_lookup(child,observation,result_reference=result_ref);outcome='completed'
            else:
                # The publisher admits only full public owner/source/player
                # evidence. A candidate BV or pending/rejection label alone is
                # not that proof, nor permission to resend.
                unverified=observation['state'];outcome='pending_unverified'
                evidence.setdefault('last_code','REPLAY_PART_UNVERIFIED_BROWSER_STATE')
        else:
            evidence.setdefault('last_code',_waiting_reason(draft))
        assert_child(self.store,child);now=time.time()
        with self.store.transaction() as db:
            schedule=db.execute('SELECT * FROM '+TABLE+' WHERE parent_job_id=?',(parent['job_id'],)).fetchone()
            if not schedule or schedule['active_child_id']!=child['job_id']:fail('REPLAY_PART_LOOKUP_SCHEDULE_CHANGED')
            if outcome!='completed':lookup_context(self.settings,self.store,service,child)
            interval=cfg['fast_seconds'] if now-schedule['first_seen']<3600 else cfg['slow_seconds']
            next_check=None if outcome in ('completed','failed','draft_found') else now+interval
            if player_timeout:
                old=json.loads(schedule['record'])
                count=old.get('near_end_timeouts',0)
                if type(count) is not int or not 0<=count<PLAYER_TIMEOUT_LIMIT:fail('REPLAY_PART_LOOKUP_SCHEDULE_CHANGED')
                evidence['near_end_timeouts']=count+1
                if (count+1>=PLAYER_TIMEOUT_LIMIT or schedule['polls_total']>=cfg['total_polls']
                        or next_check>=schedule['deadline']):
                    deferred_error=player_timeout
            details={'last_state':outcome,'unverified_browser_state':unverified,'last_child_id':child['job_id'],**evidence}
            if outcome=='draft_found':
                details.update(draft_id=draft['draft_observation']['draft_id'],draft_url=draft['draft_observation']['draft_url'],
                               draft_reference=draft['draft_reference'])
            status='blocked' if deferred_error else outcome if outcome in ('completed','draft_found') else 'waiting'
            db.execute('UPDATE '+TABLE+' SET active_child_id=?,status=?,next_check=?,record=? WHERE parent_job_id=?',
                (child['job_id'] if deferred_error else None,status,None if deferred_error else next_check,encode(details),parent['job_id']))
            db.execute('UPDATE '+ATTEMPTS+" SET state='completed',code=? WHERE child_job_id=? AND lease_owner=?",
                       (evidence.get('last_code',outcome),child['job_id'],child['lease_owner']))
        if deferred_error:
            ReplayPartGroupsV5(self.settings,self.store).mark_parent_review(binding['parent_job_id'],deferred_error)
            fail(deferred_error)
        return {'version':VERSION,'parent_job_id':parent['job_id'],'observed_state':outcome,'lookup_only':True,'public_submits':0,'parent_attempts_changed':False}

def build_lookup_worker(settings,store,*,service=None,browser=None,manifest_builder=None):
    initialize(store);handler=LookupHandler(settings,store,service=service,browser=browser,manifest_builder=manifest_builder)
    return LookupWorker(settings,QueueView(store),{LOOKUP_JOB_TYPE:handler.process})
