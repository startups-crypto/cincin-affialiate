import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from telegram import InputFile
from telegram.error import BadRequest
from core import Store
from materials import MaterialKit

class MaterialTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root=Path(self.folder.name)
        directory=self.root/'assets/cards';directory.mkdir(parents=True)
        (directory/'CinCin_3.mov').write_bytes(b'video-one')
        (directory/'cincin1.mov').write_bytes(b'video-two')
        self.store=Store(':memory:')
        self.kit=MaterialKit(self.store,self.root,'test-bot')
        self.messages=[NS(document=NS(file_id='cached-one')),NS(document=NS(file_id='cached-two'))]
        self.bot=NS(send_media_group=AsyncMock(return_value=self.messages))

    async def test_first_upload_has_both_cards_videos_and_caches_ids(self):
        await self.kit.send_cards(self.bot,123)
        args=self.bot.send_media_group.call_args.kwargs
        self.assertEqual(args['chat_id'],123)
        self.assertEqual(len(args['media']),2)
        self.assertTrue(all(isinstance(v.media,InputFile) for v in args['media']))
        self.assertEqual([v.media.filename for v in args['media']], ['CinCin_3.mov', 'cincin1.mov'])
        self.assertTrue(all('СБП' in v.caption for v in args['media']))
        self.assertTrue(all(v.type == 'document' for v in args['media']))
        self.assertTrue(all(v.disable_content_type_detection for v in args['media']))
        self.assertEqual(len(self.store.rows('SELECT * FROM material_files')),2)

    async def test_repeat_uses_telegram_ids_instead_of_uploading(self):
        await self.kit.send_cards(self.bot,123)
        await self.kit.send_cards(self.bot,456)
        self.assertEqual([v.media for v in self.bot.send_media_group.call_args.kwargs['media']],['cached-one','cached-two'])

    async def test_cache_is_specific_to_bot(self):
        await self.kit.send_cards(self.bot,123)
        other=MaterialKit(self.store,self.root,'another-bot')
        await other.send_cards(self.bot,123)
        self.assertTrue(all(isinstance(v.media,InputFile) for v in self.bot.send_media_group.call_args.kwargs['media']))

    async def test_updated_file_does_not_reuse_old_content(self):
        await self.kit.send_cards(self.bot,123)
        (self.root/'assets/cards/cincin1.mov').write_bytes(b'new-video')
        await self.kit.send_cards(self.bot,123)
        media=self.bot.send_media_group.call_args.kwargs['media']
        self.assertEqual(media[0].media,'cached-one')
        self.assertIsInstance(media[1].media,InputFile)

    async def test_invalid_cached_ids_are_cleared_for_manual_retry(self):
        await self.kit.send_cards(self.bot,123)
        self.bot.send_media_group.side_effect=BadRequest('Wrong file identifier')
        with self.assertRaises(BadRequest):await self.kit.send_cards(self.bot,123)
        self.assertEqual(self.store.rows('SELECT * FROM material_files'),[])

    async def test_missing_asset_does_not_send_partial_album(self):
        (self.root/'assets/cards/cincin1.mov').unlink()
        with self.assertRaises(ValueError):await self.kit.send_cards(self.bot,123)
        self.bot.send_media_group.assert_not_awaited()

    def add_exchange_assets(self):
        folder=self.root/'assets/exchange'
        folder.mkdir()
        (folder/'CinCin2_Crypto.mov').write_bytes(b'exchange-banner')

    async def test_exchange_sends_crypto_captions(self):
        self.add_exchange_assets()
        await self.kit.send_exchange(self.bot,123)
        media=self.bot.send_media_group.call_args.kwargs['media']
        self.assertEqual(len(media),2)
        self.assertEqual([v.media.filename for v in media], ['CinCin2_Crypto.mov', 'CinCin_3.mov'])
        self.assertTrue(all('CinCin Exchange' in v.caption for v in media))
        self.assertTrue(all('СБП' not in v.caption for v in media))

        self.assertTrue(all(v.type == 'document' and v.disable_content_type_detection for v in media))

    async def test_exchange_reuses_only_the_shared_cards_file(self):
        self.add_exchange_assets()
        await self.kit.send_cards(self.bot,123)
        await self.kit.send_exchange(self.bot,123)
        crypto, shared = self.bot.send_media_group.call_args.kwargs['media']
        self.assertEqual(crypto.media.filename, 'CinCin2_Crypto.mov')
        self.assertEqual(shared.media, 'cached-one')
        self.assertEqual(len(self.store.rows('SELECT * FROM material_files')),3)

    async def test_exchange_does_not_depend_on_ruble_only_asset(self):
        self.add_exchange_assets()
        (self.root/'assets/cards/cincin1.mov').unlink()
        await self.kit.send_exchange(self.bot,123)
        self.assertEqual(len(self.bot.send_media_group.call_args.kwargs['media']),2)

    async def test_unknown_direction_sends_nothing(self):
        with self.assertRaises(ValueError):
            await self.kit.send(self.bot,123,'unknown')
        self.bot.send_media_group.assert_not_awaited()

    async def test_all_materials_send_shared_document_once(self):
        self.add_exchange_assets()
        self.bot.send_media_group.return_value=self.messages+[NS(document=NS(file_id='third'))]
        await self.kit.send_all(self.bot,123)
        media=self.bot.send_media_group.call_args.kwargs['media']
        self.assertEqual(len(media),3)
        self.assertTrue(all(v.type=='document' for v in media))
        self.assertEqual([v.media.filename for v in media], [
            'CinCin_3.mov', 'cincin1.mov', 'CinCin2_Crypto.mov'])
        self.assertIn('Cards и CinCin Exchange', media[0].caption)
        self.assertIn('СБП', media[1].caption)
        self.assertIn('Exchange', media[2].caption)
        await self.kit.send_cards(self.bot,123)
        self.assertEqual([v.media for v in self.bot.send_media_group.call_args.kwargs['media']], ['cached-one', 'cached-two'])
        await self.kit.send_exchange(self.bot,123)
        self.assertEqual([v.media for v in self.bot.send_media_group.call_args.kwargs['media']], ['third', 'cached-one'])

    async def test_old_video_cache_is_not_used_for_documents(self):
        import hashlib
        for path in (self.root/'assets/cards').iterdir():
            digest=hashlib.sha256(path.read_bytes()).hexdigest()
            self.store.run('INSERT INTO material_files VALUES(?,?)',(f'test-bot:cards:{path.name}:{digest}','old-video-id'))
        await self.kit.send_cards(self.bot,123)
        self.assertTrue(all(isinstance(v.media,InputFile) for v in self.bot.send_media_group.call_args.kwargs['media']))
