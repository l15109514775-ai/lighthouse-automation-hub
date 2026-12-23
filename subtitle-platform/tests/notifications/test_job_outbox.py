"""Synthetic private destinations. Never load the AstrBot SDK or open a socket."""
import asyncio
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import test_notify as fixture
from astrbot_plugin_subtitle_notify import main as plugin, schedule
from astrbot_plugin_subtitle_notify.job_outbox import JobReceipts, job_events

EVENT = {
    **fixture.E, 'event': 'completed', 'job_state': 'succeeded', 'stream_title': 'synthetic',
    'job_id': '30000000-0000-4000-8000-000000000001',
    'member_id': '40000000-0000-4000-8000-000000000001',
    'owner_id': '50000000-0000-4000-8000-000000000001',
    'member_eligible': True,
}
OWNER = {'mode':'private','openid':'OWNER'}
MEMBER = {'mode':'private','openid':'MEMBER'}
PLATFORM = 'fixture-platform'


class JobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=fixture.ROOT/'tests')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.bot = plugin.SubtitleNotify(None)
        self.bot.base = self.root
        self.ledger = self.root/'subtitle_notifications.sqlite3'
        self.state = {'enabled':True, 'job_enabled':True, 'dual':True,
                      'owner_sender':plugin.sender_hash(PLATFORM,'OWNER'),
                      'private_target':OWNER, 'platform_id':PLATFORM}
        self.bot.ensure_ledger(self.state)
        plugin.save_state(self.bot.state_path,self.state)
        (self.root/'subtitle_bridge.json').write_text(json.dumps({'platform_id':PLATFORM}))
        self.links = self.root/'subtitle_member_links.json'
        self.link()
        self.bot.feed = AsyncMock(return_value={'enabled':True,'events':[deepcopy(EVENT)]})
        self.bot.send = AsyncMock(return_value='confirmed')
        self.bot.job_member_lookup = AsyncMock(return_value=EVENT['member_id'])

    def link(self, platform=PLATFORM, openid='MEMBER'):
        self.links.write_text(json.dumps({EVENT['member_id']:{'openid':openid,'platform_id':platform}}))

    def records(self):
        box = JobReceipts(self.ledger)
        try:
            return box.db.execute('SELECT lane,state,reason FROM job_delivery ORDER BY lane DESC').fetchall()
        finally:
            box.close()

    def cursor(self):
        box = JobReceipts(self.ledger)
        try:
            return box.cursor()
        finally:
            box.close()

    async def test_pair_receipts_durable_without_mutating_notification_settings(self):
        old = self.bot.state_path.read_bytes()
        await self.bot.job_tick()
        await self.bot.job_tick()
        self.assertEqual(self.bot.state_path.read_bytes(),old)
        self.assertEqual([x.args[1] for x in self.bot.send.await_args_list],[OWNER,MEMBER])
        self.assertEqual(self.cursor(),(EVENT['created_at'],EVENT['id']))
        self.assertEqual(self.records(),[('owner','sent','receipt'),('member','sent','receipt')])
        self.assertEqual(self.bot.job_member_lookup.await_args.args[1],plugin.sender_hash(PLATFORM,'MEMBER'))
        self.assertEqual(self.bot.feed.await_args_list[1].kwargs['ids'],[EVENT['id']])
        self.assertIn('已确认 2',self.bot.job_summary(self.state))
        box=JobReceipts(self.ledger)
        try:
            dump=' '.join(box.db.iterdump())
            for item in ('synthetic','MEMBER','OWNER'):
                self.assertNotIn(item,dump)
        finally:
            box.close()

    async def test_no_legacy_cursor_replay(self):
        self.state['job_cursor']={'at':EVENT['created_at'],'id':EVENT['id']}
        plugin.save_state(self.bot.state_path,self.state)
        await self.bot.job_tick()
        self.bot.send.assert_not_called()
        self.assertEqual(self.cursor(),(EVENT['created_at'],EVENT['id']))
        self.assertEqual(self.bot.feed.await_args.args[2:],self.cursor())

    async def test_timeout_owner_does_not_resend_or_block_member(self):
        self.bot.send.side_effect=[TimeoutError(),'member-ok']
        await self.bot.job_tick()
        await self.bot.job_tick()
        self.assertEqual(self.bot.send.await_count,2)
        self.assertEqual(self.records(),[('owner','uncertain','receipt_unknown'),('member','sent','receipt')])
        self.assertIn('待核对 1',self.bot.job_summary(self.state))

    async def test_member_failure_stays_visible_after_cursor(self):
        self.bot.send.side_effect=['owner-ok',RuntimeError('SDK failure')]
        await self.bot.job_tick()
        await self.bot.job_tick()
        self.assertEqual(self.bot.send.await_count,2)
        self.assertEqual(self.records(),[('owner','sent','receipt'),('member','uncertain','receipt_unknown')])
        self.assertEqual(self.cursor(),(EVENT['created_at'],EVENT['id']))

    async def test_attempt_before_call_survives_unknown_process_exit(self):
        box=JobReceipts(self.ledger)
        try:
            self.assertTrue(box.reserve(EVENT,'owner',self.state['owner_sender']))
            with self.assertRaises(ValueError):box.advance(EVENT)
        finally:box.close()
        await self.bot.job_tick()
        self.assertEqual([x.args[1] for x in self.bot.send.await_args_list],[MEMBER])
        self.assertEqual(self.records()[0][1],'sending')
        self.assertIn('待核对 1',self.bot.job_summary(self.state))

    async def test_cancelled_send_not_repeated(self):
        self.bot.send.side_effect=[asyncio.CancelledError(),'member-ok']
        with self.assertRaises(asyncio.CancelledError):
            await self.bot.job_tick()
        self.assertEqual(self.cursor(),(None,None))
        self.assertEqual(self.records()[0][1],'uncertain')
        await self.bot.job_tick()
        self.assertEqual([x.args[1] for x in self.bot.send.await_args_list],[OWNER,MEMBER])

    async def test_missing_receipt_is_uncertain(self):
        self.bot.send.side_effect=['owner-ok',None]
        await self.bot.job_tick()
        self.assertEqual(self.records()[1][1],'uncertain')

    async def test_parallel_tick_uses_one_intent_per_recipient(self):
        await asyncio.gather(self.bot.job_tick(),self.bot.job_tick())
        self.assertEqual(self.bot.send.await_count,2)
        self.assertEqual([r[1]for r in self.records()],['sent','sent'])

    async def test_empty_source_has_no_extra_cloud_calls(self):
        self.bot.feed.return_value={'enabled':True,'events':[]}
        await self.bot.job_tick()
        self.assertEqual(self.bot.feed.await_count,1)
        self.bot.job_member_lookup.assert_not_called()
        self.bot.send.assert_not_called()

    async def test_stop_command_while_fetching_does_not_restore_settings(self):
        started=asyncio.Event()
        resume=asyncio.Event()
        async def delayed(*a,**kw):
            if kw.get('job'):
                started.set()
                await resume.wait()
            return {'enabled':True,'events':[EVENT]}
        self.bot.feed.side_effect=delayed
        task=asyncio.create_task(self.bot.job_tick())
        await asyncio.wait_for(started.wait(),timeout=2)
        reply=[msg async for msg in self.bot.message(fixture.Event('字幕通知关闭'))]
        self.assertIn('已停止',reply[0])
        resume.set()
        await asyncio.wait_for(task,timeout=2)
        self.bot.send.assert_not_called()
        self.assertFalse(plugin.read_state(self.bot.state_path)['enabled'])
        self.assertEqual(self.cursor(),(None,None))

    async def test_owner_rebound_while_processing_stops_next_recipient(self):
        async def send(*args):
            new={**self.state,'owner_sender':plugin.sender_hash(PLATFORM,'OTHER'),
                 'private_target':{'mode':'private','openid':'OTHER'}}
            self.bot.save_binding(new)
            return 'confirmed'
        self.bot.send.side_effect=send
        await self.bot.job_tick()
        self.assertEqual(self.bot.send.await_count,1)
        self.assertIsNone(self.cursor()[0])
        self.assertEqual(plugin.read_state(self.bot.state_path)['private_target']['openid'],'OTHER')

    async def test_reactivation_does_not_buy_an_old_event(self):
        plugin.save_state(self.bot.state_path,{**self.state,'job_active_from':2_000_000_000})
        await self.bot.job_tick()
        self.bot.send.assert_not_called()
        self.assertEqual([r[1]for r in self.records()],['skipped','skipped'])

    async def test_server_unlinked_after_feed(self):
        self.bot.job_member_lookup.return_value=None
        await self.bot.job_tick()
        self.assertEqual([x.args[1] for x in self.bot.send.await_args_list],[OWNER])
        self.assertEqual(self.records()[1][1:3],('held','member_binding_changed'))

    async def test_cache_platform_is_peer_checked(self):
        self.link(platform='NOT_THIS_PLATFORM')
        await self.bot.job_tick()
        self.bot.job_member_lookup.assert_not_called()
        self.assertEqual([x.args[1] for x in self.bot.send.await_args_list],[OWNER])
        self.assertEqual(self.records()[1][1],'held')

    async def test_cache_change_between_check_and_dispatch(self):
        async def lookup(*args):
            self.link(openid='NEW')
            return EVENT['member_id']
        self.bot.job_member_lookup.side_effect=lookup
        await self.bot.job_tick()
        self.assertEqual([x.args[1] for x in self.bot.send.await_args_list],[OWNER])
        self.assertEqual(self.records()[1][1],'held')

    async def test_no_delivery_if_remote_event_withdrawn(self):
        initial={'enabled':True,'events':[EVENT]}
        empty={'enabled':True,'events':[]}
        self.bot.feed.side_effect=[initial,empty,empty]
        await self.bot.job_tick()
        self.bot.send.assert_not_called()
        self.assertEqual([r[1]for r in self.records()],['held','held'])

    async def test_current_owner_hash_must_match_local_private_destination(self):
        plugin.save_state(self.bot.state_path,{**self.state,'owner_sender':'other'})
        with self.assertRaises(ValueError):
            await self.bot.job_tick()
        self.bot.feed.assert_not_called()

    async def test_owner_stop_after_reservation_before_scheduled_send(self):
        wait=asyncio.wait_for
        async def disable_then_dispatch(call, timeout):
            plugin.save_state(self.bot.state_path,{**self.state,'enabled':False})
            return await wait(call,timeout)
        with patch.object(plugin.asyncio,'wait_for',side_effect=disable_then_dispatch):
            await self.bot.job_tick()
        self.bot.send.assert_not_called()
        self.assertEqual(self.records(),[('owner','held','binding_changed_before_send')])
        self.assertFalse(plugin.read_state(self.bot.state_path)['enabled'])

    async def test_second_job_uses_persisted_cursor_after_first_is_uncertain(self):
        second={**EVENT,'id':'10000000-0000-4000-8000-000000000002','event':'failed'}
        async def events(*a,**kw):
            ids=kw.get('ids')
            return {'enabled':True,'events':[x for x in (EVENT,second) if not ids or x['id'] in ids]}
        self.bot.feed.side_effect=events
        self.bot.send.side_effect=[TimeoutError(),'member','owner2','member2']
        await self.bot.job_tick()
        await self.bot.job_tick()
        self.assertEqual(self.bot.send.await_count,4)
        self.assertEqual(self.cursor(),(second['created_at'],second['id']))
        self.assertEqual(sum(state=='sent' for _,state,_ in self.records()),3)
        self.assertEqual(sum(state=='uncertain' for _,state,_ in self.records()),1)

    async def test_resume_rejects_corrupt_or_incomplete_ledger(self):
        await self.bot.job_tick()
        with sqlite3.connect(self.ledger) as db:
            db.execute('DROP TABLE job_progress')
        db.close()
        self.bot.send.reset_mock()
        with self.assertRaises(ValueError):
            await self.bot.job_tick()
        self.bot.send.assert_not_called()

    async def test_upgrade_required_before_using_older_unscoped_feed(self):
        del self.bot.feed.return_value['events'][0]['member_eligible']
        with self.assertRaises(ValueError):
            await self.bot.job_tick()
        self.bot.send.assert_not_called()

    async def test_missing_ledger_is_not_recreated(self):
        self.ledger.unlink()
        with self.assertRaises(ValueError):
            await self.bot.job_tick()
        self.assertFalse(self.ledger.exists())
        self.bot.feed.assert_not_called()

    async def test_member_not_eligible_or_owner_not_sent_twice(self):
        self.bot.feed.return_value['events'][0]['member_eligible']=False
        await self.bot.job_tick()
        self.bot.job_member_lookup.assert_not_called()
        self.assertEqual([x.args[1] for x in self.bot.send.await_args_list],[OWNER])
        self.assertEqual(self.records()[1][1],'skipped')

    async def test_bad_event_cannot_advance(self):
        for row in ({**EVENT,'created_at':'invalid'},{**EVENT,'job_id':'invalid'},
                    {**EVENT,'event':'unknown'},{**EVENT,'member_eligible':1}):
            with self.assertRaises(ValueError):
                job_events({'enabled':True,'events':[row]})
        with self.assertRaises(ValueError):
            job_events({'enabled':True,'events':[EVENT,EVENT]})

    async def test_filtered_parameters_sent_on_job_feed(self):
        class Response:
            status=200
            def __init__(self):
                self.content=type('Read',(),{'read':AsyncMock(return_value=b'{"enabled":true,"events":[]}')})()
            async def __aenter__(self):return self
            async def __aexit__(self,*args):return False
        class Session(Response):
            def post(self,url,**kw):
                self.payload=kw
                self.url=url
                return Response()
        obj=Session()
        with patch.object(plugin.aiohttp,'ClientSession',return_value=obj,create=True), \
                patch.object(plugin.aiohttp,'ClientTimeout',return_value=None,create=True):
            await plugin.SubtitleNotify.feed(self.bot,{'gateway_key':'mock','publishable_key':'mock'},
                                             'owner',job=True,ids=[EVENT['id']])
        self.assertTrue(obj.url.endswith('st_qq_job_feed'))
        self.assertEqual(obj.payload['json']['p_ids'],[EVENT['id']])
        self.assertFalse(obj.payload['allow_redirects'])

    async def test_job_not_called_every_15_seconds(self):
        self.bot.job_tick=AsyncMock()
        with patch.object(plugin,'claim_slot',return_value=False), \
                patch.object(plugin.asyncio,'sleep',side_effect=asyncio.CancelledError()):
            with self.assertRaises(asyncio.CancelledError):
                await self.bot.run()
        self.bot.job_tick.assert_not_called()


class ManagedSlotTests(unittest.TestCase):
    def test_4_hour_windows_and_two_cleanups(self):
        with tempfile.TemporaryDirectory(dir=fixture.ROOT/'tests') as folder:
            db=Path(folder)/'slots.sqlite3'
            for hour in range(24):
                t=datetime(2026,12,24,hour,1,tzinfo=schedule.BEIJING)
                self.assertEqual(schedule.claim_slot(db,t,managed=True),hour%4==0)
                self.assertFalse(schedule.claim_slot(db,t,managed=True))
                self.assertEqual(schedule.cleanup_due(t),hour in (0,12))
                self.assertFalse(schedule.claim_slot(db,t.replace(minute=0),managed=True))
