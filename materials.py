"""Direction-specific media kits with per-bot Telegram file-id caching."""
import asyncio
from contextlib import ExitStack
import hashlib
from pathlib import Path
from telegram import InputFile, InputMediaDocument
from telegram.error import BadRequest

class MaterialKit:
    def __init__(self, store, root, bot_id):
        self.store=store
        self.root=Path(root)
        self.bot_id=str(bot_id)
        self.lock=asyncio.Lock()
        self.store.run('CREATE TABLE IF NOT EXISTS material_files(cache_key TEXT PRIMARY KEY,file_id TEXT)')

    async def send_cards(self, bot, uid):
        return await self.send(bot,uid,'cards')

    async def send_exchange(self, bot, uid):
        return await self.send(bot,uid,'exchange')

    async def send_all(self, bot, uid):
        return await self.send(bot,uid,'all')

    async def send(self, bot, uid, direction):
        folder = self.root / 'assets'
        shared = folder / 'cards/CinCin_3.mov'
        cards = folder / 'cards/cincin1.mov'
        crypto = folder / 'exchange/CinCin2_Crypto.mov'
        rules = ('\n\nИспользуйте эти материалы для своих роликов. Баннер должен присутствовать '
                 'на протяжении всего видео, а ваша партнёрская ссылка — в описании.')
        cards_title = 'CinCin Cards — пополнение рублями РФ через СБП.'
        exchange_title = 'CinCin Exchange — пополнение криптовалютой.'
        catalog = {
            'cards': [
                (shared, '🎬 Материалы ' + cards_title + rules),
                (cards, '🎬 Дополнительный материал ' + cards_title),
            ],
            'exchange': [
                (crypto, '🎬 Материалы ' + exchange_title + rules),
                (shared, '🎬 Дополнительный материал ' + exchange_title),
            ],
            'all': [
                (shared, '🎬 Общий баннер для CinCin Cards и CinCin Exchange.' + rules),
                (cards, '🎬 ' + cards_title),
                (crypto, '🎬 ' + exchange_title),
            ],
        }
        if direction not in catalog:
            raise ValueError('Неизвестное направление материалов.')
        async with self.lock:
            assets, captions = zip(*catalog[direction])
            keys=[];cached=[]
            for path in assets:
                if not path.is_file() or path.stat().st_size>50*1024*1024:
                    raise ValueError('Видеоматериалы временно недоступны.')
                with path.open('rb') as source:
                    digest = hashlib.file_digest(source, 'sha256').hexdigest()
                key=f'{self.bot_id}:document:{path.parent.name}:{path.name}:{digest}'
                row=self.store.one('SELECT file_id FROM material_files WHERE cache_key=?',(key,))
                keys.append(key);cached.append(row['file_id'] if row else None)
            with ExitStack() as stack:
                media = []
                for path, file_id, caption in zip(assets, cached, captions):
                    document = file_id or InputFile(stack.enter_context(path.open('rb')),
                                                    filename=path.name, attach=True, read_file_handle=False)
                    media.append(InputMediaDocument(document, caption=caption, disable_content_type_detection=True))
                try:
                    messages=await bot.send_media_group(chat_id=uid,media=media,write_timeout=120,read_timeout=120)
                except BadRequest:
                    for key,file_id in zip(keys,cached):
                        if file_id:self.store.run('DELETE FROM material_files WHERE cache_key=?',(key,))
                    raise
            for key,message in zip(keys,messages):
                if message.document:
                    self.store.run('INSERT INTO material_files VALUES(?,?) ON CONFLICT(cache_key) DO UPDATE SET file_id=excluded.file_id',(key,message.document.file_id))
            return messages
