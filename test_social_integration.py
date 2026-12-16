import importlib
import tempfile
import unittest
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock,Mock,patch
from dataclasses import replace
import settings,core,services,account_flow
from core import Store,iso,now
from test_social import tt,ig
from social import normalize_video,account_key,SocialUnavailable

class SocialIntegrationTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder=tempfile.TemporaryDirectory()
        cfg=replace(settings.Settings(),config_supplied=True,telegram_token='123:fake',owner_ids=(999,),youtube_api_key='fake',google_spreadsheet_id='fake',google_service_account={'client_email':'fake','private_key':'fake','project_id':'fake'},storage_directory=cls.folder.name,apify_enabled=True,apify_token='fake')
        with patch.object(settings,'settings',cfg),patch.object(core,'settings',cfg),patch.object(services,'Sheets',return_value=Mock()):
            cls.bot=importlib.import_module('bot')
        cls.cfg=cfg
    @classmethod
    def tearDownClass(cls):
        cls.bot.store.db.close();cls.folder.cleanup()
    def setUp(self):
        self.s=Store(':memory:');self.addCleanup(self.s.db.close)
        self.s.user(1);self.s.run('UPDATE users SET joined=?,accepted=1 WHERE id=1',(iso(now()-timedelta(days=1)),))
        self.s.save_partner_link(1,338,'https://partner.test/a')
        self.patches=[patch.object(self.bot,'store',self.s),patch.object(self.bot,'account_flow',account_flow.AccountFlow(self.s)),patch.object(self.bot,'apify',NS(videos=AsyncMock())),patch.object(self.bot,'sheets',NS(sync=Mock())),patch.object(self.bot,'store_snapshot',return_value=self.s),patch.object(self.bot,'settings',self.cfg)]
        for p in self.patches:p.start();self.addCleanup(p.stop)
        self.account={'id':account_key('tiktok','123'),'platform':'tiktok','title':'creator'}
        self.s.run('INSERT INTO social_accounts VALUES(?,?,?,?,?,?,?)',(self.account['id'],1,'tiktok','123','creator','creator','https://www.tiktok.com/@creator'))
        data=tt();data['createTimeISO']=iso(now()-timedelta(hours=1))
        self.remote=normalize_video('tiktok',data)
        self.bot.apify.videos.return_value=[self.remote]
        self.context=NS(bot=NS(send_message=AsyncMock()))
    async def add(self):return await self.bot.add_social_video(1,tt()['webVideoUrl'],self.account)
    async def test_submission_credits_per_video_and_saves_platform(self):
        await self.add();self.assertEqual(self.s.balance(1),1000)
        self.assertEqual(self.s.one('SELECT platform FROM video_sources')['platform'],'tiktok')
        self.assertIn('tiktok.com',self.bot.stored_url(self.s,self.s.one('SELECT * FROM videos')))
        with self.assertRaises(ValueError):await self.add()
    async def test_wrong_owner_and_missing_link_not_added(self):
        self.remote['account_id']='someone-else'
        with self.assertRaises(ValueError):await self.add()
        self.remote['account_id']=self.account['id'];self.remote['snippet']['description']='no link'
        with self.assertRaises(ValueError):await self.add()
        self.assertIsNone(self.s.one('SELECT * FROM videos'))
    async def test_old_publication_not_accepted(self):
        self.remote['snippet']['publishedAt']=iso(now()-timedelta(hours=25))
        with self.assertRaises(ValueError):await self.add()
    async def test_provider_failure_preserves_balance_and_blocks_payout_refresh(self):
        await self.add();before=self.s.balance(1)
        self.bot.apify.videos.side_effect=SocialUnavailable('offline')
        with self.assertRaises(ValueError):await self.bot.refresh(self.context,force=True,user_id=1)
        self.assertEqual(self.s.balance(1),before)
        self.assertEqual(self.s.one('SELECT views FROM videos')['views'],250000)
        self.assertEqual(self.s.one('SELECT status FROM videos')['status'],'pending')
    async def test_missing_link_suspends_and_no_more_views_credited(self):
        await self.add();self.remote['snippet']['description']='removed'
        self.remote['statistics']['viewCount']=400000
        await self.bot.refresh(self.context,force=True,user_id=1)
        self.assertEqual(self.s.one('SELECT views FROM videos')['views'],250000)
        self.assertEqual(self.s.one('SELECT valid FROM video_link_checks')['valid'],0)
    async def test_daily_interval_skips_paid_api_calls(self):
        await self.add();self.bot.apify.videos.reset_mock()
        await self.bot.refresh(self.context)
        self.bot.apify.videos.assert_not_awaited()
    async def test_different_accounts_cannot_pass_manager_link_check(self):
        await self.add();self.remote['account_id']='other'
        with self.assertRaises(ValueError):await self.bot.check_video_link(self.context,self.s.one('SELECT * FROM videos'),self.remote)
    async def test_60_day_freeze_excludes_current_counter(self):
        await self.add();self.s.run('UPDATE videos SET deadline=?',(iso(now()-timedelta(seconds=1)),))
        self.remote['statistics']['viewCount']=9999999
        await self.bot.refresh(self.context,force=True,user_id=1)
        v=self.s.one('SELECT * FROM videos');self.assertEqual(v['views'],250000);self.assertEqual(v['final'],1)

    async def test_provider_outage_cancels_prepared_transfer_without_erasing_earnings(self):
        await self.add()
        pid=self.s.run("INSERT INTO payouts(user_id,amount,wallet,created,manager_id) VALUES(1,1000,'wallet',?,10)",(iso(),)).lastrowid
        for row in self.s.rows("SELECT id FROM ledger WHERE source='views'"):
            self.s.run('INSERT INTO payout_items VALUES(?,?)',(pid,row['id']))
        self.bot.apify.videos.side_effect=SocialUnavailable('offline')
        with self.assertRaises(ValueError):await self.bot.refresh(self.context,force=True,user_id=1)
        self.assertEqual(self.s.one('SELECT status FROM payouts WHERE id=?',(pid,))['status'],'cancelled')
        self.assertEqual(self.s.balance(1),1000)
        with self.assertRaises(ValueError):self.s.pay(pid,'a'*64,10)

    async def test_profile_check_does_not_block_start_or_clear_new_input(self):
        import asyncio
        from background import BackgroundChecks
        gate=asyncio.Event()
        async def slow_profile(platform,text):
            await gate.wait()
            return {'id':'account2','remote_id':'456','username':'creator2','title':'Creator2','url':'https://www.instagram.com/creator2/','bio':self.s.user(1)['code']}
        self.bot.apify.profile=AsyncMock(side_effect=slow_profile)
        checks=BackgroundChecks()
        update=NS(effective_user=NS(id=1,full_name='Author',username='author'),message=NS(text='https://www.instagram.com/creator2/',reply_text=AsyncMock()))
        update.effective_message=update.message
        context=NS(user_data={'state':('social_account','instagram')},application=NS(create_task=asyncio.create_task))
        with patch.object(self.bot,'background_checks',checks):
            await self.bot.text(update,context)
            await asyncio.sleep(0)
            self.assertTrue(checks.running(1))
            await self.bot.start(update,context)
            self.assertIn('С возвращением',update.message.reply_text.call_args.args[0])
            context.user_data['state']=('wallet',)
            task=checks.tasks[1];gate.set();await task
            self.assertEqual(context.user_data['state'],('wallet',))
            self.assertIsNotNone(self.s.one("SELECT id FROM social_accounts WHERE id='account2'"))

    async def test_accept_then_start_with_empty_db_skips_terms_for_same_id_only(self):
        import asyncio
        from consent_backup import ConsentBackup
        from terms_flow import TermsFlow, RULE_PAGES
        archive = {}
        backend = NS(read=archive.copy, append=archive.update)
        user = NS(id=709, full_name='Reader', username='reader')
        msg = NS(reply_text=AsyncMock())
        q = NS(data='accept', message=msg, answer=AsyncMock(), edit_message_reply_markup=AsyncMock())
        update = NS(effective_user=user, message=msg, effective_message=msg, callback_query=q)
        tasks = []
        ctx = NS(user_data={}, application=NS(create_task=lambda c: tasks.append(asyncio.create_task(c))))
        initial = ConsentBackup(backend)
        with patch.object(self.bot, 'consents', initial), patch.object(self.bot, 'terms_flow', TermsFlow(self.s)):
            await initial.sync(self.s)
            await self.bot.start(update, ctx)
            for page in range(1, len(RULE_PAGES)):
                q.data = f'terms:{page}'
                await self.bot.callback(update, ctx)
            q.data = 'accept'
            await self.bot.callback(update, ctx)
            await asyncio.gather(*tasks)
            accepted = self.s.user(user.id)['accepted_at']
            self.assertIn(user.id, archive)

        fresh = Store(':memory:')
        self.addCleanup(fresh.db.close)
        restored = ConsentBackup(backend)
        with patch.object(self.bot, 'store', fresh), patch.object(self.bot, 'consents', restored), patch.object(self.bot, 'terms_flow', TermsFlow(fresh)):
            await self.bot.sync_consents(None)
            ctx.user_data = {}
            user.username = 'renamed'
            msg.reply_text.reset_mock()
            await self.bot.start(update, ctx)
            msg.reply_text.assert_awaited_once()
            self.assertIn('С возвращением', msg.reply_text.call_args.args[0])
            self.assertEqual(fresh.user(user.id)['accepted_at'], accepted)
            await self.bot.show_rules(update, ctx)
            self.assertEqual(msg.reply_text.call_args.args[0], '\n\n'.join(RULE_PAGES))
            self.assertNotIn('reply_markup', msg.reply_text.call_args.kwargs)
            q.data = 'terms:1'
            await self.bot.callback(update, ctx)
            self.assertIn('уже приняты', msg.reply_text.call_args.args[0])
            user.id += 1
            await self.bot.start(update, ctx)
            self.assertEqual(msg.reply_text.call_args.args[0], RULE_PAGES[0])
            self.assertFalse(fresh.user(user.id)['accepted'])

    async def test_sheet_read_failure_does_not_repeat_terms_or_lock_out_local_user(self):
        from consent_backup import ConsentBackup
        offline = ConsentBackup(Mock())
        offline.read_failed = True
        msg = NS(reply_text=AsyncMock())
        user = NS(id=1, full_name='User', username='name')
        update = NS(effective_user=user, message=msg, effective_message=msg)
        with patch.object(self.bot, 'consents', offline):
            await self.bot.start(update, NS(user_data={}))
            self.assertIn('С возвращением', msg.reply_text.call_args.args[0])
            user.id = 17
            await self.bot.start(update, NS(user_data={}))
            self.assertIn('/start через минуту', msg.reply_text.call_args.args[0])
            self.assertFalse(self.s.user(17)['accepted'])


class MigrationTests(unittest.TestCase):
    def test_existing_users_videos_balance_and_consent_survive_schema_extension(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'old.sqlite3';s=Store(path)
            s.user(42,'Existing author');s.accept_terms(42)
            s.run("INSERT INTO videos(id,user_id,title,published,deadline) VALUES('abcdefghijk',42,'Old video',?,?)",(iso(),iso(now()+timedelta(days=60))))
            s.run("INSERT INTO ledger(user_id,source,external_id,amount,created) VALUES(42,'cpa','old-event',1000,?)",(iso(),))
            for table in ('social_runs','social_accounts','social_spend','video_sources'):s.run('DROP TABLE '+table)
            s.db.close();new=Store(path)
            self.assertTrue(new.user(42)['accepted']);self.assertEqual(new.balance(42),1000)
            self.assertEqual(new.one('SELECT title FROM videos')['title'],'Old video')
            self.assertEqual(new.rows('SELECT * FROM social_accounts'),[]);new.db.close()
