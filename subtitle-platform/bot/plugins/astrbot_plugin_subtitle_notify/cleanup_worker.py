"""Exact-object Storage API cleanup; no arbitrary paths, credentials in logs or model calls."""
import asyncio
from dataclasses import dataclass
import json
import re
from urllib.parse import quote
from uuid import UUID
import aiohttp

BASE='https://example-env.api.tcloudbasegateway.com'
RPC=BASE+'/v1/rdb/rest/rpc/st_purge_worker'
RETENTION_RPC=BASE+'/v1/rdb/rest/rpc/st_subtitle_retention_worker'

@dataclass
class CleanupProgress:
    """Only phase outcomes leave this pass. Job IDs and lease data stay local."""
    retention: str = 'not_started'
    objects: str = 'not_started'

    def sample(self, at, *, failed):
        event = 'cleanup_incomplete'
        if failed:
            event = 'cleanup_failed'
        elif self.retention == 'ok' and self.objects == 'verified':
            event = 'cleanup_succeeded'
        return {'clock': at, 'records': [{'at': at, 'event': event,
                'retention': self.retention, 'objects': self.objects}]}


def validate(value):
    if not isinstance(value,dict) or not isinstance(value.get('idle'),bool):raise ValueError('Invalid cleanup response')
    if value['idle']:
        if set(value) == {'idle'} or any(set(value) == {'idle', key} and value[key] is True
                                          for key in ('deferred', 'blocked')):
            return []
        raise ValueError('Invalid idle response')
    UUID(value['job_id'])
    if value.get('completed') is True:
        if set(value) != {'idle', 'job_id', 'completed'}:
            raise ValueError('Invalid completion receipt')
        return []
    if value.get('completed', False) is not False or 'deferred' in value or 'blocked' in value:
        raise ValueError('Invalid cleanup status')
    if not re.fullmatch('[0-9a-f]{64}',value.get('capability','')):raise ValueError('Invalid cleanup lease')
    rows=value.get('objects')
    if not isinstance(rows,list) or not 1<=len(rows)<=20:raise ValueError('Invalid cleanup batch')
    seen=set()
    for row in rows:
        if set(row)!={'object_id','bucket_id','name'}:raise ValueError('Unexpected cleanup fields')
        UUID(row['object_id'])
        if row['bucket_id'] not in ('subtitle-inputs','subtitle-deliveries'):raise ValueError('Wrong cleanup bucket')
        name=row['name']
        if not isinstance(name,str) or len(name)>1024 or not re.fullmatch('[A-Za-z0-9._/-]+',name) or any(part in ('','.','..') for part in name.split('/')):raise ValueError('Unsafe cleanup path')
        if not re.fullmatch(r'(requests/)?[0-9a-f-]{36}/.+',name):raise ValueError('Wrong cleanup path scope')
        identity=(row['bucket_id'],name)
        if identity in seen:raise ValueError('Duplicate cleanup object')
        seen.add(identity)
    return rows

async def cleanup_pass(conf,sender,deadline,transport=None,*,progress=None):
    """Deletion is reconciled by the next RPC's real storage metadata, never a guessed receipt."""
    if progress is None:
        progress = CleanupProgress()
    async def operate(call):
        count=0
        pending=set()
        progress.retention='failed'
        retention=await call('POST',RETENTION_RPC,{'Authorization':'Bearer '+conf['publishable_key']},
            {'p_key':conf['gateway_key'],'p_sender':sender,'p_days':30})
        if (not isinstance(retention,dict)
                or not {'requests','jobs'} <= retention.keys() <= {'requests','jobs','days','policies'}
                or any(type(n) is not int or n<0 for n in retention.values())
                or retention.get('days',30)!=30):
            raise ValueError('Invalid retention response')
        progress.retention='ok'
        progress.objects='failed'
        for _ in range(100):
            if asyncio.get_running_loop().time()>=deadline:
                return count,'deadline'
            result=await call('POST',RPC,{'Authorization':'Bearer '+conf['publishable_key']},
                {'p_key':conf['gateway_key'],'p_sender':sender})
            rows=validate(result)
            if result['idle']:
                if result.get('deferred'):return count,'deferred'
                if result.get('blocked'):return count,'blocked'
                # SKIP LOCKED can return idle before our own jobs are reconciled.
                return count,'unconfirmed' if pending else 'verified'
            if result.get('completed') is True:
                pending.discard(result['job_id'])
                count+=1
                continue
            pending.add(result['job_id'])
            for bucket in sorted({r['bucket_id'] for r in rows}):
                names=[r['name'] for r in rows if r['bucket_id']==bucket]
                # Official manager-node PG deleteObjects contract: exact names despite 'prefixes'.
                await call('DELETE',BASE+'/v1/storages/object/'+quote(bucket,safe=''),
                    {'Authorization':'Bearer '+conf['publishable_key'],'x-subtitle-purge':result['capability']},
                    {'prefixes':names})
            await asyncio.sleep(0.1)
        return count,'batch_limit'
    if transport:
        count,objects=await operate(transport)
    else:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async def call(method,url,headers,body):
                async with session.request(method,url,headers=headers,json=body,allow_redirects=False) as response:
                    raw=await response.content.read(1048577)
                    if response.status<200 or response.status>=300:raise ValueError('Cleanup API rejected: HTTP '+str(response.status))
                    if len(raw)>1048576:raise ValueError('Oversized cleanup response')
                    return json.loads(raw) if raw else {}
            count,objects=await operate(call)
    if objects == 'verified' and asyncio.get_running_loop().time() >= deadline:
        objects = 'deadline'
    progress.objects=objects
    return count
