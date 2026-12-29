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
        catalog = {
            'cards': ('CinCin Cards', 'пополнение рублями РФ через СБП', ('CinCin_3.mov', 'cincin1.mov')),
            'exchange': ('CinCin Exchange', 'пополнение криптовалютой', ('banner.mp4', 'card.mp4')),
        }
        if direction not in (*catalog,'all'):raise ValueError('Неизвестное направление материалов.')
        async with self.lock:
            assets, captions = [], []
            for kind in (catalog if direction == 'all' else (direction,)):
                brand, description, names = catalog[kind]
                assets.extend(self.root / 'assets' / kind / name for name in names)
                captions.extend([
                    f'🎬 Материалы {brand} — {description}.\n\nИспользуйте эти материалы для своих роликов. Баннер должен присутствовать на протяжении всего видео, а ваша партнёрская ссылка — в описании.',
                    f'🎬 Дополнительный материал {brand} — {description}.',
                ])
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
                    filename = path.name if path.parent.name == 'cards' else f'CinCin_exchange_{path.name}'
                    document = file_id or InputFile(stack.enter_context(path.open('rb')),
                                                    filename=filename, attach=True, read_file_handle=False)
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
