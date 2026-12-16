import threading
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

from consent_backup import ConsentBackup, ConsentSheet
from core import Store, iso, now
from settings import Settings


class ConsentBackupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.db.close)
        self.cfg = Settings(telegram_token='123:dummy', google_spreadsheet_id='sheet',
                            google_service_account={'private_key': 'dummy'})
        self.session = Mock()
        self.sheets = SimpleNamespace(url='https://example.invalid/sheet', session=self.session,
                                      lock=threading.RLock())
        self.sheet = ConsentSheet(self.sheets, self.cfg)
        self.at = now() - timedelta(days=3)
        self.uid = 987654321
        self.store.user(self.uid, 'Author')

    @staticmethod
    def response(body):
        return Mock(ok=True, json=Mock(return_value=body))

    def existing_sheet(self, rows):
        metadata = {'sheets': [{'properties': {'title': self.sheet.title}}]}
        self.session.get.side_effect = [self.response(metadata), self.response({'values': rows})]

    async def test_existing_acceptance_backfilled_and_restored_to_fresh_database_once(self):
        self.store.accept_terms(self.uid, self.at)
        self.session.get.return_value = self.response({'sheets': []})
        self.session.post.side_effect = [self.response({}), self.response({'updates': {'updatedRows': 1}})]
        initial = ConsentBackup(self.sheet)
        await initial.sync(self.store)
        await initial.sync(self.store)
        creation, upload = self.session.post.call_args_list
        props = creation.kwargs['json']['requests'][0]['addSheet']['properties']
        self.assertTrue(props['hidden'])
        self.assertNotIn('Автор', props['title'])
        self.assertTrue(upload.args[0].endswith(':append'))
        self.assertEqual(upload.kwargs['params']['valueInputOption'], 'RAW')
        rows = upload.kwargs['json']['values']
        self.assertNotIn(str(self.uid), str(rows))
        self.assertNotIn('Author', str(rows))
        self.assertNotIn(iso(self.at), str(rows))

        fresh = Store(':memory:')
        self.addCleanup(fresh.db.close)
        self.existing_sheet(rows)
        restarted = ConsentBackup(ConsentSheet(self.sheets, self.cfg))
        await restarted.sync(fresh)
        self.assertFalse(restarted.restore(fresh, fresh.user(42))['accepted'])
        fresh.user(self.uid, 'New name')
        fresh.run("UPDATE users SET blocked=1, wallet='existing' WHERE id=?", (self.uid,))
        for _ in range(2):
            user = restarted.restore(fresh, fresh.user(self.uid))
            self.assertEqual(user['accepted'], 1)
            self.assertEqual(user['accepted_at'], iso(self.at))
            self.assertEqual(user['joined'], iso(self.at))
            self.assertEqual(user['name'], 'New name')
            self.assertEqual(user['blocked'], 1)
            self.assertEqual(user['wallet'], 'existing')
        self.assertEqual([r['action'] for r in fresh.rows('SELECT action FROM audit')], ['restore_rules'])
        self.assertEqual(self.session.post.call_count, 2)

    async def test_no_forgery_or_other_bot_or_future_record(self):
        from dataclasses import replace
        foreign = ConsentSheet(self.sheets, replace(self.cfg, telegram_token='456:dummy'))
        self.existing_sheet([[], ['bad'], [f'{self.uid}/{self.at.isoformat()}'],
                             [foreign.cipher.encrypt(f'{self.uid}/{self.at.isoformat()}'.encode()).decode()],
                             [self.sheet.cipher.encrypt(f'{self.uid}/{iso(now()+timedelta(days=1))}'.encode()).decode()]])
        backup = ConsentBackup(self.sheet)
        await backup.sync(self.store)
        self.assertFalse(backup.restore(self.store, self.store.user(self.uid))['accepted'])

    async def test_lost_response_does_not_duplicate_upload(self):
        self.existing_sheet([])
        backup = ConsentBackup(self.sheet)
        await backup.sync(self.store)
        self.store.accept_terms(self.uid, self.at)
        backup.queue(self.store.user(self.uid))
        self.session.post.side_effect = TimeoutError()
        await backup.sync(self.store)
        self.assertFalse(backup.loaded)
        rows = self.session.post.call_args.kwargs['json']['values']
        self.existing_sheet(rows)
        await backup.sync(self.store)
        self.assertTrue(backup.loaded)
        self.assertFalse(backup.pending)
        self.session.post.assert_called_once()

    async def test_offline_does_not_lose_acceptance_or_change_existing_date(self):
        self.store.accept_terms(self.uid, self.at)
        backend = Mock()
        backend.read.side_effect = [TimeoutError(), {self.uid: now()}]
        backup = ConsentBackup(backend)
        await backup.sync(self.store)
        self.assertTrue(backup.read_failed)
        self.assertTrue(backup.restore(self.store, self.store.user(self.uid))['accepted'])
        await backup.sync(self.store)
        self.assertFalse(backup.read_failed)
        self.assertEqual(backup.restore(self.store, self.store.user(self.uid))['joined'], iso(self.at))
        backend.append.assert_not_called()
