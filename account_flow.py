"""Verified accounts and platform-first, single-link video submission."""
from html import escape
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup
from social import PLATFORMS
from settings import settings

class AccountFlow:
    def __init__(self,store):self.store=store

    def accounts(self,uid,platform=None):
        rows=[dict(r,platform='youtube',url='https://youtube.com/channel/'+r['id']) for r in self.store.rows('SELECT * FROM channels WHERE user_id=? ORDER BY title,id',(uid,))]
        rows += [dict(r) for r in self.store.rows('SELECT * FROM social_accounts WHERE user_id=? ORDER BY platform,title,id',(uid,))]
        return [r for r in rows if platform is None or r['platform']==platform]

    def available(self,platform):return platform=='youtube' or (settings.apify_enabled and bool(settings.apify_token))

    async def connect_menu(self,message):
        await message.reply_text('Выберите площадку для подключения аккаунта:',reply_markup=Markup([[Button(label,callback_data='accounts:connect:'+platform)] for platform,label in PLATFORMS.items()]))

    async def choose_platform(self,message,uid):
        platforms={a['platform'] for a in self.accounts(uid) if self.available(a['platform'])}
        if not platforms:
            await message.reply_text('Сначала подключите аккаунт кнопкой «➕ Подключить аккаунт».');return
        await message.reply_text('Выберите площадку, где опубликован ролик:',reply_markup=Markup([[Button(label,callback_data='accounts:platform:'+key)] for key,label in PLATFORMS.items() if key in platforms]))

    async def choose_account(self,message,context,uid,platform='youtube',page=0):
        rows=self.accounts(uid,platform)
        if not self.available(platform) or not rows:raise ValueError('Сначала подключите доступный аккаунт выбранной площадки.')
        if len(rows)==1:
            await self.select_account(message,context,uid,rows[0]['id']);return
        page=max(0,min(page,(len(rows)-1)//8));buttons=[[Button(row['title'][:70],callback_data='accounts:video:'+row['id'])] for row in rows[page*8:page*8+8]]
        nav=[]
        if page:nav.append(Button('⬅️',callback_data=f'accounts:page:{platform}:{page-1}'))
        if (page+1)*8<len(rows):nav.append(Button('➡️',callback_data=f'accounts:page:{platform}:{page+1}'))
        if nav:buttons.append(nav)
        await message.reply_text('Выберите аккаунт, где опубликован ролик:',reply_markup=Markup(buttons))

    async def select_account(self,message,context,uid,account_id):
        account=next((a for a in self.accounts(uid) if a['id']==account_id),None)
        if not account or not self.available(account['platform']):raise ValueError('Аккаунт не подключён к вашему профилю или сбор статистики недоступен.')
        context.user_data['state']=('video',account_id)
        await message.reply_text('Отправьте одну ссылку на новый ролик '+PLATFORMS[account['platform']]+' из аккаунта «'+account['title']+'». Срок подачи — 24 часа с публикации. /cancel — отмена.')

    async def callback(self,update,context):
        q=update.callback_query;uid=update.effective_user.id
        parts=q.data.split(':',2)
        if len(parts)!=3:return
        _,action,key=parts;context.user_data.pop('state',None)
        if action=='connect':
            if key not in PLATFORMS:raise ValueError('Неизвестная площадка.')
            if not self.available(key):
                await q.message.reply_text('Сбор статистики этой площадки пока не подключён.');return
            user=self.store.user(uid)
            context.user_data['state']=('channel',) if key=='youtube' else ('social_account',key)
            example={'youtube':'youtube.com/@имя','tiktok':'https://www.tiktok.com/@имя','instagram':'https://www.instagram.com/имя/'}[key]
            await q.message.reply_text('<b>Подключение '+PLATFORMS[key]+'</b>\n\n1. Откройте описание своего публичного аккаунта.\n\n2. Добавьте код отдельной строкой:\n<code>'+escape(user['code'])+'</code>\n\n3. Сохраните изменения. Оставьте код на всё время работы с нами.\n\n4. Отправьте сюда ссылку на профиль: '+example+'\n\nМожно подключить несколько аккаунтов. Для TikTok в профиле должен быть хотя бы один публичный ролик. /cancel — отмена.',parse_mode='HTML')
        elif action=='platform' and key in PLATFORMS:await self.choose_account(q.message,context,uid,key)
        elif action=='page':
            platform,page=key.split(':');await self.choose_account(q.message,context,uid,platform,int(page))
        elif action=='video':await self.select_account(q.message,context,uid,key)
