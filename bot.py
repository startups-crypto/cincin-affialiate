import asyncio
from datetime import datetime, timedelta
import logging
import re
import sqlite3
import os
import requests
from telegram import Update, ReplyKeyboardMarkup, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, ContextTypes, filters
from core import Store, ROOT, now, iso, video_id, MSK, contains_partner_link
from services import YouTube, Sheets, RemoteError, Tracknow
from terms import CARD_REWARD, RULES, WELCOME
from terms_flow import TermsFlow
from consent_backup import ConsentBackup, ConsentSheet
from income_format import format_source, format_partner_report
from settings import settings
from partner_program import PartnerProgram
from materials import MaterialKit
from account_flow import AccountFlow
from background import BackgroundChecks
from social import Apify, SocialUnavailable, publication, stored_url, PLATFORMS, resolve_tiktok_url

settings.validate()

store = Store()
youtube = YouTube()
sheets = Sheets()
# Independent HTTP session so a large report cannot delay the receipt queue.
consents = ConsentBackup(ConsentSheet(Sheets(), settings))
tracknow = Tracknow()
campaign_id = settings.tracknow_campaign_id
partner_program = PartnerProgram(store,tracknow,settings)
material_kit = MaterialKit(store,ROOT,settings.telegram_token.split(':',1)[0])
account_flow = AccountFlow(store)
apify = Apify(store,settings)
terms_flow = TermsFlow(store)
background_checks = BackgroundChecks()
log = logging.getLogger('cincin')
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(name)s %(levelname)s %(message)s')
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)



def money(cents):
    return f'${cents / 100:.2f}'

def staff(uid):
    u = store.one('SELECT * FROM users WHERE id=?', (uid,))
    return bool(u and u['role'] in ('owner', 'manager') and not u['blocked'])

def menu(uid):
    rows = [['📹 Добавить ролик', '📊 Мои ролики'], ['📺 Мои аккаунты', '➕ Подключить аккаунт'], ['💰 Баланс', '💳 CPA и оборот'], ['🔗 Партнёрская ссылка'], ['👛 Кошелёк', '📜 Выплаты'], ['🎨 Материалы', '📋 Условия пользования'], ['💬 Поддержка']]
    if staff(uid):
        rows.append(['🛠 Панель менеджера'])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)

def current_user(update):
    person = update.effective_user
    user = store.user(person.id, person.full_name, person.username or '')
    return consents.restore(store, user)


async def start(update, context):
    context.user_data.pop('state',None)
    u = current_user(update)
    if staff(u['id']):
        await manager_panel.home(update, context)
        return
    if not u['accepted'] and consents.read_failed:
        await update.message.reply_text('Не удалось проверить, принимали ли вы условия. Повторите /start через минуту. Если вы впервые в боте, откройте условия командой /terms.')
        return
    if not u['accepted']:
        await update.message.reply_text(WELCOME, parse_mode='HTML')
        await terms_flow.begin(update.effective_message, context, u['id'])
    else:
        await update.message.reply_text('С возвращением в CinCin Partners 👋\n\nВыберите действие в меню.', reply_markup=menu(u['id']))

async def show_rules(update, context):
    context.user_data.pop('state',None)
    u = current_user(update)
    await terms_flow.begin(update.effective_message, context, u['id'])

async def identify(update, context):
    await update.message.reply_text(f'Ваш Telegram ID: {update.effective_user.id}')

async def admin(update, context):
    uid = update.effective_user.id
    store.user(uid, update.effective_user.full_name, update.effective_user.username or '')
    if staff(uid):
        await manager_panel.home(update, context)

async def authors(update, context):
    if staff(update.effective_user.id):
        await manager_panel.listing(update, context)

async def review(update, context):
    if not staff(update.effective_user.id): return
    if not context.args: raise ValueError('Укажите /review ID_АВТОРА')
    uid = int(context.args[0])
    store.claim_review(uid, update.effective_user.id)
    for v in store.rows('SELECT * FROM videos WHERE user_id=? ORDER BY published', (uid,)):
        await update.message.reply_text(f"{stored_url(store,v)}\n{v['title']}\nПросмотры: {v['views']:,}\nНачислено: {money(v['earned'])}\nПроверка: {v['status']}\n{v['reason']}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('✅ Одобрить', callback_data='approve:' + v['id']), InlineKeyboardButton('❌ Отклонить', callback_data='reject:' + v['id'])]]))
    if not store.one('SELECT 1 FROM videos WHERE user_id=?', (uid,)):
        await update.message.reply_text('У автора пока нет роликов.')

async def callback(update, context):
    q = update.callback_query
    await q.answer()
    uid = update.effective_user.id
    u = current_user(update)
    if q.data.startswith('mgr:'):
        if staff(uid) and q.data.split(':')[1] in ('approve','prepare'):
            await background_checks.launch(uid,context.application,q.message,lambda:manager_panel.handle_callback(update,context))
        else:
            await manager_panel.handle_callback(update, context)
        return
    if q.data.startswith('terms:'):
        if u['accepted']:
            await q.message.reply_text('✅ Условия уже приняты.', reply_markup=menu(uid))
            return
        await terms_flow.next(update, context)
        return
    if q.data.startswith('accounts:'):
        if not u['accepted'] or u['blocked']: raise ValueError('Сначала примите условия участия.')
        await account_flow.callback(update, context)
        return
    if q.data == 'cancel:affiliate_email':
        if (context.user_data.get('state') or ('',))[0] == 'affiliate_email':
            context.user_data.pop('state', None)
            await q.message.reply_text('Действие отменено.', reply_markup=menu(uid))
        await q.edit_message_reply_markup(reply_markup=None)
    elif q.data.startswith('materials:'):
        if not u['accepted'] or u['blocked']: raise ValueError('Сначала примите условия участия.')
        await send_materials(update,context,q.data.split(':',1)[1])
    elif q.data.startswith('partner:'):
        if not u['accepted'] or u['blocked']: raise ValueError('Сначала примите условия участия.')
        await show_link(update,context,None if q.data=='partner:choose' else q.data.split(':',1)[1])
    elif q.data == 'accept':
        terms_flow.require_complete(context, uid)
        first=store.accept_terms(uid)
        context.user_data.pop('terms_page', None)
        if first:
            consents.queue(store.user(uid))
            context.application.create_task(consents.sync(store))
            await q.edit_message_reply_markup(reply_markup=None)
        await q.message.reply_text('✅ Условия приняты. Начните с подключения канала.' if first else '✅ Вы уже приняли условия. Выберите действие в меню.',reply_markup=menu(uid))
    elif q.data.startswith('income:') and u['accepted']:
        source = q.data.split(':', 1)[1]
        if source not in ('views','cpa','turnover'): return
        await sync_partner(context)
        await q.message.reply_text(source_text(uid, source), parse_mode='HTML')
    elif staff(uid) and q.data.startswith('approve:'):
        vid = q.data.split(':', 1)[1]
        v = store.one('SELECT * FROM videos WHERE id=?', (vid,))
        if not v or v['status'] == 'rejected':
            raise ValueError('Отклонённый ролик нельзя одобрить повторно. Обратитесь к владельцу.')
        store.claim_review(v['user_id'],uid)
        remote = await fetch_videos([v], fresh=True)
        if not remote or remote[0]['status'].get('privacyStatus') != 'public':
            raise ValueError('Видео недоступно. Одобрение невозможно.')
        if not await check_video_link(context, v, remote[0]):
            raise ValueError('В описании нет партнёрской ссылки автора. Одобрение невозможно.')
        store.run("UPDATE videos SET status='approved',reason='' WHERE id=?", (vid,))
        store.audit(uid, 'approve', vid)
        await q.message.reply_text('Ролик одобрен.')
        await context.bot.send_message(v['user_id'], f'Менеджер одобрил ролик: {stored_url(store,v)}')
    elif staff(uid) and q.data.startswith('reject:'):
        v = store.one('SELECT * FROM videos WHERE id=?',(q.data.split(':',1)[1],))
        if not v:raise ValueError('Ролик не найден.')
        store.claim_review(v['user_id'],uid)
        context.user_data['state'] = ('reject', q.data.split(':', 1)[1])
        await q.message.reply_text('Напишите причину отказа. Автор получит её в боте. /cancel — отмена.')

async def cancel(update, context):
    context.user_data.pop('state', None)
    await update.message.reply_text('Действие отменено.', reply_markup=menu(update.effective_user.id))

async def add_video(uid, text, channel_id=None):
    account=next((a for a in account_flow.accounts(uid) if a['id']==channel_id),None) if channel_id else None
    if account and account['platform']!='youtube':
        return await add_social_video(uid,text,account)
    vid = video_id(text)
    if store.one('SELECT 1 FROM videos WHERE id=?', (vid,)):
        raise ValueError('Этот ролик уже добавлен.')
    items = await asyncio.to_thread(youtube.videos, [vid])
    if not items: raise ValueError('Видео недоступно или не найдено.')
    v = items[0]
    if v['status'].get('privacyStatus') != 'public':
        raise ValueError('Ролик должен быть общедоступным.')
    if not store.one('SELECT 1 FROM channels WHERE id=? AND user_id=?', (v['snippet']['channelId'], uid)):
        raise ValueError('Сначала подтвердите канал, на котором опубликован ролик.')
    if channel_id and v['snippet']['channelId'] != channel_id:
        raise ValueError('Ролик опубликован в другом аккаунте. Выберите нужный аккаунт и отправьте ссылку повторно.')
    published = datetime.fromisoformat(v['snippet']['publishedAt'].replace('Z', '+00:00'))
    u = store.one('SELECT * FROM users WHERE id=?', (uid,))
    links = store.partner_links(uid)
    if not links:
        raise ValueError('Сначала получите свою ссылку кнопкой «Партнёрская ссылка» и добавьте её в описание видео.')
    matched = next((link for link in links if contains_partner_link(v['snippet'].get('description', ''),link['link'])),None)
    if not matched:
        raise ValueError('В описании видео не найдена ваша партнёрская ссылка. Добавьте ссылку и отправьте ролик повторно в течение 24 часов после публикации.')
    if published < datetime.fromisoformat(u['joined']):
        raise ValueError('Принимаются только ролики после принятия условий.')
    if now() - published > timedelta(hours=24) or published > now():
        raise ValueError('Ссылку нужно подать в течение 24 часов после публикации.')
    duration = v['contentDetails']['duration']
    m = re.fullmatch(r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', duration)
    seconds = sum(int(x or 0) * n for x,n in zip(m.groups(), [3600,60,1])) if m else 9999
    if seconds > 180:
        raise ValueError('Принимаются только Shorts длительностью до 3 минут.')
    # The public API does not expose a reliable isShort flag or banner presence: manager checks these.
    store.run('INSERT INTO videos(id,user_id,title,published,deadline) VALUES(?,?,?,?,?)', (vid, uid, v['snippet']['title'], iso(published), iso(published + timedelta(days=60))))
    store.record_link_check(vid, matched['link'], True)
    store.run('INSERT INTO video_campaigns VALUES(?,?)',(vid,matched['campaign_id']))
    store.run('INSERT INTO video_sources VALUES(?,?,?,?)',(vid,'youtube','https://youtube.com/shorts/'+vid,v['snippet']['channelId']))
    store.update_views(vid, int(v['statistics'].get('viewCount', 0)))
    return '✅ Ролик добавлен. Партнёрская ссылка найдена в описании. Просмотры и наличие ссылки отслеживаются автоматически; формат Shorts и баннер проверит менеджер перед выплатой.'

async def text(update, context):
    uid = update.effective_user.id
    u = current_user(update)
    message = update.message.text.strip()
    if message in ('💬 Поддержка','✉️ Менеджер'):
        await support(update,context)
        return
    if message in ('📋 Условия пользования','📋 Правила'):
        await show_rules(update,context)
        return
    if u['blocked']:
        await update.message.reply_text('Участие заблокировано. Для уточнения обратитесь к менеджеру через /support.')
        return
    if staff(uid):
        if await manager_panel.handle_text(update, context): return
        if await manager_panel.input(update, context): return
    if not u['accepted']:
        await start(update, context); return
    state = context.user_data.get('state')
    buttons = {'📹 Добавить ролик','📊 Мои ролики','📺 Мои каналы','➕ Подключить канал','📺 Мои аккаунты','➕ Подключить аккаунт','💰 Баланс','💳 CPA','💳 CPA и оборот','🔗 Партнёрская ссылка','👛 Кошелёк','📜 Выплаты','🎨 Материалы','📋 Правила','📋 Условия пользования','✉️ Менеджер','💬 Поддержка','🛠 Панель менеджера'}
    if message in buttons:
        context.user_data.pop('state', None)
        state = None
    if state:
        kind = state[0]
        if kind == 'video':
            account=next((a for a in account_flow.accounts(uid) if len(state)>1 and a['id']==state[1]),None)
            if account and account['platform']!='youtube':
                if background_checks.running(uid):
                    await update.message.reply_text('⏳ Проверка ещё выполняется. Дождитесь результата; меню доступно.');return
                context.user_data.pop('state',None)
                async def submit():
                    result=await add_video(uid,message,state[1])
                    await update.message.reply_text(result)
                await background_checks.launch(uid,context.application,update.message,submit)
                return
            result = await add_video(uid, message, state[1] if len(state)>1 else None)
            await update.message.reply_text(result)
        elif kind == 'social_account':
            if background_checks.running(uid):
                await update.message.reply_text('⏳ Проверка ещё выполняется. Дождитесь результата; меню доступно.');return
            context.user_data.pop('state',None)
            async def connect():
                await connect_social_account(uid,state[1],message)
                await update.message.reply_text('✅ Аккаунт подключён. Теперь нажмите «📹 Добавить ролик».')
            await background_checks.launch(uid,context.application,update.message,connect)
            return
        elif kind == 'channel':
            c = await asyncio.to_thread(youtube.channel, message)
            if u['code'] not in c['snippet'].get('description', ''):
                raise ValueError('Код пока не найден в описании канала. Добавьте его и повторите отправку ссылки.')
            existing = store.one('SELECT * FROM channels WHERE id=?', (c['id'],))
            if existing and existing['user_id'] != uid:
                raise ValueError('Канал уже принадлежит другому участнику. Напишите менеджеру.')
            store.run('INSERT OR IGNORE INTO channels VALUES(?,?,?)', (c['id'], uid, c['snippet']['title']))
            await update.message.reply_text('✅ Канал подключён! Оставьте код в описании канала на всё время работы с нами. Теперь можно добавлять ролики.')
        elif kind == 'wallet':
            if not valid_tron(message): raise ValueError('Неверный адрес TRON. Проверьте адрес USDT TRC20.')
            store.run('UPDATE users SET wallet=? WHERE id=?', (message, uid))
            store.audit(uid, 'wallet_changed', message)
            await update.message.reply_text('Кошелёк сохранён: ' + message)
        elif kind == 'affiliate_email':
            if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',message) or len(message)>254:
                raise ValueError('Отправьте корректный email для создания партнёрского аккаунта.')
            direction = state[1] if len(state)>1 else 'exchange'
            await show_link(update,context,direction,email=message)
            return
        elif kind == 'reject' and staff(uid):
            vid = state[1]
            if len(message) < 5: raise ValueError('Опишите причину отказа подробнее.')
            store.reject(vid, message, uid)
            v = store.one('SELECT * FROM videos WHERE id=?', (vid,))
            await context.bot.send_message(v['user_id'], f'Отказ по ролику {stored_url(store,v)}\nПричина: {message}\nНевыплаченное вознаграждение за этот ролик отменено.')
            await update.message.reply_text('Отказ сохранён, автор уведомлён.')
        context.user_data.pop('state', None)
        return
    if message == '📹 Добавить ролик':
        await account_flow.choose_platform(update.message, uid)
    elif message in ('➕ Подключить аккаунт', '➕ Подключить канал'):
        await account_flow.connect_menu(update.message)
    elif message in ('📺 Мои аккаунты', '📺 Мои каналы'):
        rows = account_flow.accounts(uid)
        for account in rows:
            await update.message.reply_text(PLATFORMS[account['platform']]+'\n'+account['title']+'\n'+account['url'])
        if not rows:await update.message.reply_text('Аккаунтов пока нет.')
    elif message == '📊 Мои ролики':
        rows = store.rows('SELECT * FROM videos WHERE user_id=? ORDER BY published DESC LIMIT 20', (uid,))
        for v in rows:
            await update.message.reply_text(f'{stored_url(store,v)}\nПросмотры: {v["views"]:,}\nРасчёт: {money(v["earned"])}\nПроверка: {v["status"]}\nКонец учёта: {v["deadline"]}\n{v["reason"]}')
        if not rows: await update.message.reply_text('Роликов пока нет.')
    elif message == '💰 Баланс':
        await sync_partner(context)
        income = store.income(uid)
        lines = [f'<b>💰 Сумма баланса: {money(store.balance(uid))}</b>', '', f"📹 Просмотры: {money(income['views']['balance'])}", f"💳 Оформление карт: {money(income['cpa']['balance'])}", f"🔄 Оборот по картам (0,1%): {money(income['turnover']['balance'])}", '', 'Просмотры требуют проверки менеджером. Выплаты от $20 суммарно, 5–10 числа за предыдущий месяц.', '', partner_sync_text()]
        profile = store.one('SELECT tracking_link FROM users WHERE id=?', (uid,))
        if not (profile['tracking_link'] or '').strip():
            lines += ['', '<code>Для учёта карт подключите партнёрский аккаунт кнопкой «Партнёрская ссылка».</code>']
        await update.message.reply_text('\n'.join(lines), parse_mode='HTML', reply_markup=income_buttons())
    elif message in ('💳 CPA', '💳 CPA и оборот'):
        await sync_partner(context)
        await update.message.reply_text(format_partner_report(store.income(uid), partner_sync_text()), parse_mode='HTML', reply_markup=income_buttons())
    elif message == '🔗 Партнёрская ссылка':
        await show_link(update, context)
    elif message == '👛 Кошелёк':
        context.user_data['state'] = ('wallet',)
        await update.message.reply_text('Текущий кошелёк: ' + (u['wallet'] or 'не указан') + '\nОтправьте адрес USDT в сети TRC20. /cancel — отмена.')
    elif message == '📜 Выплаты':
        rows = store.rows('SELECT * FROM payouts WHERE user_id=? ORDER BY id DESC LIMIT 20', (uid,))
        await update.message.reply_text('\n\n'.join(f'№{p["id"]}: {money(p["amount"])} · {p["status"]}\n{p["tx"] or "Ожидает перевода"}' for p in rows) or 'Выплат пока нет.')
    elif message == '🎨 Материалы':
        await send_materials(update,context,'all')
    elif message == '🛠 Панель менеджера': await admin(update, context)
    else: await update.message.reply_text('Выберите действие в меню.', reply_markup=menu(uid))

def valid_tron(address):
    import hashlib
    alphabet = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
    if len(address) != 34 or not address.startswith('T'): return False
    try:
        n = 0
        for ch in address: n = n * 58 + alphabet.index(ch)
        data = n.to_bytes(25, 'big')
        return data[0] == 0x41 and hashlib.sha256(hashlib.sha256(data[:-4]).digest()).digest()[:4] == data[-4:]
    except (ValueError, OverflowError): return False

def income_buttons():
    return InlineKeyboardMarkup([[InlineKeyboardButton('📹 Просмотры',callback_data='income:views')], [InlineKeyboardButton('💳 Оформление карт',callback_data='income:cpa')], [InlineKeyboardButton('🔄 Оборот по картам — 0,1%',callback_data='income:turnover')]])

def partner_sync_text():
    if not settings.tracknow_enabled: return 'Карточные начисления пока не подключены.'
    state = store.one("SELECT * FROM sync_state WHERE name='tracknow'")
    if not state: return 'Информация ещё не обновлена.'
    if state['error']: return 'Не удалось обновить информацию. Показаны последние сохранённые данные.'
    date = datetime.fromisoformat(state['at']).astimezone(MSK).strftime('%d.%m.%Y, %H:%M')
    return f'Информация обновлена: {date} (GMT+3)'

def source_text(uid, source):
    return format_source(store.income(uid)[source], source)

async def show_link(update, context, direction=None, email=None):
    if not settings.tracknow_enabled:
        raise ValueError('Партнёрская программа пока не подключена. Обратитесь к менеджеру.')
    uid=update.effective_user.id
    if direction is None:
        context.user_data.pop('state',None)
        choices=partner_program.directions()
        buttons=[[InlineKeyboardButton(item['button'],callback_data='partner:'+key)] for key,item in choices.items() if item['campaign_id']>0]
        await update.effective_message.reply_text('🔗 Куда направлять пользователей?\n\n💱 CinCin Exchange — пополнение криптовалютой.\n💳 CinCin Cards — пополнение рублями РФ через СБП.\n\nДля каждого направления выдаётся отдельная ссылка. Можно получить обе.',reply_markup=InlineKeyboardMarkup(buttons))
        return
    selected=partner_program.direction(direction)
    user=store.user(uid)
    if not user['affiliate_id'] and not email:
        context.user_data['state']=('affiliate_email',direction)
        await update.effective_message.reply_text('Для создания отдельного партнёрского аккаунта отправьте свой email.\n\nРекламные письма отключены.',reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('❌ Отмена',callback_data='cancel:affiliate_email')]]))
        return
    selected,link=await partner_program.issue(uid,direction,email)
    context.user_data.pop('state',None)
    await update.effective_message.reply_text('🔗 '+selected['title']+'\n'+selected['description']+'\n\nВаша партнёрская ссылка:\n'+link+'\n\n'+CARD_REWARD,reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('🎬 Материалы для СБП' if direction=='cards' else '🎬 Материалы для криптовалюты',callback_data='materials:'+direction)]]+[[InlineKeyboardButton('🔀 Другое направление',callback_data='partner:choose')]]),disable_web_page_preview=True)
    try:
        await asyncio.to_thread(sheets.sync,store_snapshot())
    except Exception as error:
        log.warning('Author sheet synchronization delayed: %s',type(error).__name__)
    await send_materials(update,context,direction)

async def send_materials(update, context, direction):
    if direction not in ('cards','exchange','all'):
        raise ValueError('Неизвестное направление материалов.')
    try:
        await material_kit.send(context.bot,update.effective_user.id,direction)
    except Exception as error:
        log.warning('Material delivery failed: %s',type(error).__name__)
        await update.effective_message.reply_text('Не удалось отправить видео. Ваша партнёрская ссылка сохранена. Нажмите кнопку, чтобы повторить загрузку материалов.',reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('🔄 Получить материалы',callback_data='materials:'+direction)]]))

async def support(update, context):
    context.user_data.pop('state',None)
    await update.effective_message.reply_text('💬 Свяжитесь с менеджером: @'+settings.support_username,reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('💬 Связаться с менеджером',url=settings.support_url)]]))

async def staff_command(update, context):
    actor = update.effective_user.id
    if not staff(actor): return
    command = update.message.text.split()[0].split('@')[0][1:]
    args = context.args
    if command == 'payouts':
        rows = store.rows("SELECT * FROM payouts WHERE status='review'")
        await update.message.reply_text('\n\n'.join(f'№{p["id"]} · Автор {p["user_id"]} · {money(p["amount"])}\nКошелёк: {p["wallet"]}\nПосле перевода: /paid {p["id"]} ХЭШ' for p in rows) or 'Подготовленных выплат нет.')
        return
    if command == 'sync':
        await update.message.reply_text('Обновляю статистику и таблицу…')
        await sync_partner(context, required=True)
        await refresh(context)
        await update.message.reply_text('Обновление завершено.')
        return
    if not args: raise ValueError('Укажите ID после команды.')
    target = int(args[0])
    if command == 'bindaffiliate':
        if store.user(actor)['role'] != 'owner': return
        if len(args) != 2: raise ValueError('Формат: /bindaffiliate TELEGRAM_ID AFFILIATE_ID')
        affiliate_id = int(args[1])
        user = store.one('SELECT * FROM users WHERE id=?', (target,))
        if not user: raise ValueError('Автор должен сначала запустить бота.')
        if user['affiliate_id'] and user['affiliate_id'] != affiliate_id:
            raise ValueError('У автора уже другая привязка. Автоматическая замена запрещена.')
        members=[]
        for cid in settings.active_campaign_ids:
            members.extend(await asyncio.to_thread(tracknow.get,f'{cid}/affiliates'))
        if not any(str(m.get('value')) == str(affiliate_id) for m in members):
            raise ValueError('Партнёр не найден среди участников нашей тестовой кампании. Сначала проверьте и добавьте его в Tracknow.')
        owner = store.one('SELECT id FROM users WHERE affiliate_id=?', (affiliate_id,))
        if owner and owner['id'] != target: raise ValueError('Этот партнёр уже привязан к другому автору.')
        store.run('UPDATE users SET affiliate_id=? WHERE id=?', (affiliate_id, target))
        store.audit(actor, 'bind_affiliate', f'{target}:{affiliate_id}')
        await sync_partner(context, required=True)
    elif command in ('manager','unmanager'):
        if store.user(actor)['role'] != 'owner': return
        user = store.one('SELECT * FROM users WHERE id=?', (target,))
        if not user: raise ValueError('Пользователь должен сначала запустить бота.')
        if user['role'] == 'owner': raise ValueError('Роль владельца здесь изменить нельзя.')
        store.run('UPDATE users SET role=? WHERE id=?', ('manager' if command=='manager' else 'author', target))
        store.audit(actor, command, target)
    elif command in ('block','unblock'):
        user = store.one('SELECT * FROM users WHERE id=?', (target,))
        if not user or user['role'] != 'author': raise ValueError('Можно блокировать только авторов.')
        store.run('UPDATE users SET blocked=? WHERE id=?', (int(command=='block'), target))
        store.audit(actor, command, target)
    elif command == 'reply':
        body = ' '.join(args[1:])
        if not body: raise ValueError('Добавьте текст ответа.')
        await context.bot.send_message(target, 'Менеджер CinCin Partners:\n' + body)
        store.run('INSERT INTO messages(user_id,staff_id,text,at) VALUES(?,?,?,?)', (target, actor, body, iso()))
    elif command == 'prepare':
        store.claim_review(target,actor)
        await sync_partner(context, required=True)
        if refresh_lock.locked():
            async with refresh_lock: pass
        await refresh(context,force=True,user_id=target)
        pid = store.prepare_payout(target, actor)
        await update.message.reply_text(f'Выплата №{pid} подготовлена. /payouts — реквизиты. После фактического перевода укажите /paid {pid} ХЭШ')
        return
    elif command == 'paid':
        if len(args)!=2: raise ValueError('Формат: /paid ID_ВЫПЛАТЫ ХЭШ')
        payment = store.one('SELECT * FROM payouts WHERE id=?',(target,))
        if not payment:raise ValueError('Выплата не найдена.')
        store.claim_review(payment['user_id'],actor)
        await sync_partner(context, required=True)
        p = store.pay(target, args[1], actor)
        store.release_review(p['user_id'],actor)
        await context.bot.send_message(p['user_id'], f'Выплачено {money(p["amount"])} USDT TRC20.\nХэш: {args[1]}\nОстаток баланса: {money(store.balance(p["user_id"]))}')
    elif command == 'cancelpay':
        with store.db:
            p = store.one("SELECT * FROM payouts WHERE id=? AND status='review'", (target,))
            if not p: raise ValueError('Подготовленная выплата не найдена.')
            store.db.execute('DELETE FROM payout_items WHERE payout_id=?', (target,))
            store.db.execute("UPDATE payouts SET status='cancelled' WHERE id=?", (target,))
        store.audit(actor, command, target)
    await update.message.reply_text('Готово.')

refresh_lock = asyncio.Lock()
partner_lock = asyncio.Lock()

async def sync_partner(context, required=False):
    if not settings.tracknow_enabled: return
    if partner_lock.locked():
        if required:
            async with partner_lock: pass
        else: return
    async with partner_lock:
        try:
            snapshots = []
            for cid in settings.active_campaign_ids:
                events,rules=await asyncio.to_thread(tracknow.fetch_income,cid)
                snapshots.append((cid,events,rules))
            changes=[]
            for cid,events,rules in snapshots:
                changes.extend(store.apply_partner_events(events,cid,rules))
        except Exception as error:
            previous = store.one("SELECT * FROM sync_state WHERE name='tracknow'")
            code = type(error).__name__
            store.run("INSERT INTO sync_state(name,at,error) VALUES('tracknow','',?) ON CONFLICT(name) DO UPDATE SET error=excluded.error", (code,))
            log.warning('Tracknow sync failed: %s', code)
            if not previous or previous['error'] != code:
                for manager in store.rows("SELECT id FROM users WHERE role IN ('owner','manager') AND blocked=0"):
                    try: await context.bot.send_message(manager['id'], 'Не удалось обновить Tracknow. Последние данные сохранены; подготовка и подтверждение выплат приостановлены до восстановления импорта.')
                    except Exception: pass
            if required: raise ValueError('Сначала необходимо успешно обновить Tracknow. Выплата не изменена.') from None
            return
        totals={}
        for uid,source,delta in changes:
            totals[(uid,source)]=totals.get((uid,source),0)+delta
        for (uid,source),delta in totals.items():
            if not delta: continue
            name = 'Оформление карт' if source == 'cpa' else 'Оборот по картам (0,1%)'
            try:
                await context.bot.send_message(uid, f'{name}: {"начисление" if delta>0 else "корректировка"} {money(delta)}.\nОбщий баланс: {money(store.balance(uid))}\nПодробности — в разделе «Баланс».')
            except Exception: log.warning('Could not deliver income notification to user %s', uid)

async def fetch_videos(videos, fresh=False):
    result=[]
    yt=[v['id'] for v in videos if not store.one("SELECT 1 FROM video_sources WHERE video_id=? AND platform!='youtube'",(v['id'],))]
    if yt:result += await asyncio.to_thread(youtube.videos,yt)
    for platform in ('tiktok','instagram'):
        sources=[store.one('SELECT * FROM video_sources WHERE video_id=? AND platform=?',(v['id'],platform)) for v in videos]
        urls=[r['url'] for r in sources if r]
        if urls:result += await apify.videos(platform,urls,ttl=0 if fresh else 300)
    return result

async def connect_social_account(uid,platform,text):
    account=await apify.profile(platform,text)
    user=store.user(uid)
    if user['blocked'] or not user['accepted']:raise ValueError('Участие заблокировано или условия не приняты.')
    if user['code'] not in account['bio']:raise ValueError('Код не найден в описании аккаунта. Добавьте код, подождите несколько минут, затем снова нажмите «Подключить аккаунт» и отправьте профиль.')
    existing=store.one('SELECT user_id FROM social_accounts WHERE id=?',(account['id'],))
    if existing and existing['user_id']!=uid:raise ValueError('Этот аккаунт уже подключён другим автором. Обратитесь в поддержку.')
    store.run('INSERT INTO social_accounts VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET username=excluded.username,title=excluded.title,url=excluded.url',(account['id'],uid,platform,account['remote_id'],account['username'],account['title'],account['url']))
    store.audit(uid,'connect_social',platform+':'+account['id'])

async def add_social_video(uid,text,account):
    if account['platform']=='tiktok':text=await asyncio.to_thread(resolve_tiktok_url,text)
    vid,url=publication(account['platform'],text)
    if store.one('SELECT 1 FROM videos WHERE id=?',(vid,)):raise ValueError('Этот ролик уже добавлен.')
    links=store.partner_links(uid)
    if not links:raise ValueError('Сначала получите партнёрскую ссылку и добавьте её в описание ролика.')
    items=await apify.videos(account['platform'],[url])
    remote=next((v for v in items if v['id']==vid),None)
    if not remote:raise SocialUnavailable('Ролик не найден или недоступен. Проверьте публичность и ссылку.')
    if store.user(uid)['blocked']:raise ValueError('Участие заблокировано. Обратитесь в поддержку.')
    if remote['account_id']!=account['id']:raise ValueError('Ролик опубликован в другом аккаунте. Выберите аккаунт, которому он принадлежит.')
    published=datetime.fromisoformat(remote['snippet']['publishedAt'])
    user=store.user(uid)
    if published<datetime.fromisoformat(user['joined']):raise ValueError('Принимаются только новые ролики после принятия условий.')
    if not timedelta(0)<=now()-published<=timedelta(hours=24):raise ValueError('Ссылку нужно подать в течение 24 часов с публикации.')
    matched=next((link for link in links if contains_partner_link(remote['snippet']['description'],link['link'])),None)
    if not matched:raise ValueError('В описании ролика не найдена ваша партнёрская ссылка. Добавьте её и повторите отправку.')
    with store.db:
        store.db.execute('INSERT INTO videos(id,user_id,title,published,deadline) VALUES(?,?,?,?,?)',(vid,uid,remote['snippet']['title'],iso(published),iso(published+timedelta(days=60))))
        store.db.execute('INSERT INTO video_sources VALUES(?,?,?,?)',(vid,account['platform'],remote['url'],account['id']))
        store.db.execute('INSERT INTO video_campaigns VALUES(?,?)',(vid,matched['campaign_id']))
    store.record_link_check(vid,matched['link'],True)
    store.update_views(vid,int(remote['statistics']['viewCount']))
    return '✅ Ролик добавлен. Просмотры и партнёрская ссылка отслеживаются. Начисления предварительные, до проверки менеджером.'

async def refresh(context, force=False, user_id=None):
    if refresh_lock.locked(): return
    async with refresh_lock:
        videos=store.rows("""SELECT v.* FROM videos v WHERE v.status!='rejected' AND
          (v.final=0 OR EXISTS(SELECT 1 FROM ledger l WHERE l.source='views' AND l.amount>0
          AND substr(l.external_id,1,length(v.id)+1)=v.id||':'
          AND NOT EXISTS(SELECT 1 FROM payout_items i JOIN payouts p ON p.id=i.payout_id WHERE i.ledger_id=l.id AND p.status='paid')
          AND NOT EXISTS(SELECT 1 FROM ledger r WHERE r.source='reversal' AND r.external_id=CAST(l.id AS TEXT))))""")
        if user_id is not None:videos=[v for v in videos if v['user_id']==user_id]
        failed=False
        for platform in ('youtube','tiktok','instagram'):
            selected=[]
            for v in videos:
                src=store.one('SELECT * FROM video_sources WHERE video_id=?',(v['id'],))
                if (src['platform'] if src else 'youtube')!=platform:continue
                # Finalise the last sample from within the agreed window, even during an API outage.
                if not v['final'] and now()>=datetime.fromisoformat(v['deadline']):store.update_views(v['id'],v['views'])
                interval=settings.views_interval if platform=='youtube' else settings.social_interval
                if not force and v['checked'] and (now()-datetime.fromisoformat(v['checked'])).total_seconds()<interval:continue
                selected.append(v)
            size=50 if platform=='youtube' else 20
            for offset in range(0,len(selected),size):
                batch=selected[offset:offset+size]
                try:items=await fetch_videos(batch,fresh=force)
                except (ValueError,requests.RequestException) as exc:
                    failed=True
                    for v in batch:mark_unavailable(v)
                    log.warning('Statistics unavailable for %s: %s',platform,type(exc).__name__)
                    continue
                found={v['id']:v for v in items}
                for v in batch:
                    remote=found.get(v['id'])
                    if not remote or remote['status'].get('privacyStatus')!='public':
                        failed=True;mark_unavailable(v);continue
                    src=store.one('SELECT * FROM video_sources WHERE video_id=?',(v['id'],))
                    if src and src['platform']!='youtube' and remote.get('account_id')!=src['account_id']:
                        failed=True;mark_unavailable(v);continue
                    if platform!='youtube' and int(remote['statistics']['viewCount'])<v['views']:
                        failed=True;mark_unavailable(v);continue
                    if not await check_video_link(context,v,remote):continue
                    delta=store.update_views(v['id'],int(remote['statistics']['viewCount']))
                    if v['final']:store.run('UPDATE videos SET checked=? WHERE id=?',(iso(),v['id']))
                    if delta:
                        try:await context.bot.send_message(v['user_id'],f'Новый порог просмотров! Предварительно начислено {money(delta)} за ролик {stored_url(store,v)}. Выплата после проверки менеджером.')
                        except Exception:log.warning('Could not deliver views notification')
        await asyncio.to_thread(sheets.sync,store_snapshot())
        if force and failed:raise ValueError('Часть роликов не удалось проверить. Выплата заблокирована до успешной проверки статистики.')

def mark_unavailable(video):
    # A transient provider failure cannot prove deletion or reset earned money.
    store.run("UPDATE videos SET status='pending',reason=? WHERE id=?",('Статистика недоступна: требуется повторная проверка',video['id']))
    pending=store.rows("SELECT DISTINCT p.id FROM payouts p JOIN payout_items i ON i.payout_id=p.id JOIN ledger l ON l.id=i.ledger_id WHERE p.status='review' AND l.source='views' AND substr(l.external_id,1,length(?)+1)=?||':'",(video['id'],video['id']))
    for payout in pending:store.cancel_payout(payout['id'],0)


async def check_video_link(context, video, remote):
    source=store.one('SELECT * FROM video_sources WHERE video_id=?',(video['id'],))
    if source and source['platform']!='youtube' and remote.get('account_id')!=source['account_id']:
        raise ValueError('Не совпадает аккаунт публикации. Проверьте ролик вручную.')
    previous = store.one('SELECT * FROM video_link_checks WHERE video_id=?', (video['id'],))
    links = store.partner_links(video['user_id'])
    matched = next((link['link'] for link in links if contains_partner_link(remote['snippet'].get('description',''),link['link'])), '')
    expected = (previous['expected_link'] if previous else None) or matched or (links[0]['link'] if links else '')
    valid = contains_partner_link(remote['snippet'].get('description', ''), expected)
    changed = store.record_link_check(video['id'], expected, valid)
    if changed and (not valid or (previous and not previous['valid'])):
        url = stored_url(store,video)
        if valid:
            message = '✅ Партнёрская ссылка снова найдена в описании видео. Ролик ожидает повторной проверки менеджером.\n' + url
        else:
            message = '⚠️ В описании видео не найдена ваша партнёрская ссылка. Одобрение и новые начисления за ролик приостановлены до проверки менеджером.\n' + url
        store.audit(0, 'video_link_restored' if valid else 'video_link_missing', video['id'])
        recipients = {video['user_id']} | {m['id'] for m in store.rows("SELECT id FROM users WHERE role IN ('owner','manager') AND blocked=0")}
        for recipient in recipients:
            try:
                await context.bot.send_message(recipient, message + (f'\nАвтор: {video["user_id"]}' if recipient != video['user_id'] else ''))
            except Exception:
                log.warning('Could not deliver link check notification to user %s', recipient)
    return valid

def store_snapshot():
    # Sheets runs in a worker thread and must use its own SQLite connection.
    return ThreadStore()

class ThreadStore:
    def rows(self, sql, args=()):
        with sqlite3.connect(settings.database_path) as db:
            db.row_factory = sqlite3.Row
            return db.execute(sql, args).fetchall()
    def balance(self, uid):
        earned = self.rows('SELECT COALESCE(SUM(amount),0) n FROM ledger WHERE user_id=?', (uid,))[0]['n']
        paid = self.rows("SELECT COALESCE(SUM(amount),0) n FROM payouts WHERE user_id=? AND status='paid'", (uid,))[0]['n']
        return earned-paid

async def errors(update, context):
    error = context.error
    log.warning('Operation failed: %s', type(error).__name__)
    text = str(error) if isinstance(error, ValueError) else 'Не удалось выполнить действие. Попробуйте позже или напишите менеджеру.'
    if update and update.effective_message:
        await update.effective_message.reply_text(text)

def storage_status():
    if os.environ.get('RAILWAY_VOLUME_MOUNT_PATH'):
        return 'Railway Volume, ' + str(settings.database_path)
    if os.environ.get('RAILWAY_SERVICE_ID') or os.environ.get('RAILWAY_DEPLOYMENT_ID'):
        return '⚠️ Railway Volume не обнаружен. База может пропасть при деплое.'
    return 'локальная SQLite'


def diagnostic_status():
    commit=os.environ.get('RAILWAY_GIT_COMMIT_SHA','')[:12] or 'не передана Railway'
    source='CONFIG_TOML' if os.environ.get('CONFIG_TOML') is not None else 'config.toml'
    token_source='APIFY_API_TOKEN' if os.environ.get('APIFY_API_TOKEN') else 'APIFY_TOKEN' if os.environ.get('APIFY_TOKEN') else '[apify] в '+source
    return ('Диагностика apify-config-v3-background\n'
            'Ревизия: '+commit+'\n'
            'Хранилище: '+storage_status()+'\n'
            'Копия согласий: '+consents.status+'\n'
            'Конфигурация: '+source+'\n'
            'Apify включён: '+('да' if settings.apify_enabled else 'нет')+'\n'
            'Токен Apify загружен: '+('да' if bool(settings.apify_token) else 'нет')+'\n'
            'Источник токена: '+token_source+'\n'
            'TikTok/Reels доступны в меню: '+('да' if apify.enabled else 'нет'))

async def diagnostics(update,context):
    uid=update.effective_user.id
    store.user(uid,update.effective_user.full_name,update.effective_user.username or '')
    if not staff(uid):
        await update.effective_message.reply_text('Диагностика доступна администратору.');return
    await update.effective_message.reply_text(diagnostic_status())

async def sync_consents(context):
    await consents.sync(store)


async def initialized(app):
    log.info('Storage: %s', storage_status())
    await sync_consents(None)
    app.job_queue.run_repeating(sync_consents, interval=60, first=60, job_kwargs={'max_instances': 1})
    await app.bot.set_my_commands([('start','Главное меню'),('id','Мой Telegram ID'),('support','Связаться с поддержкой'),('terms','Условия пользования'),('cancel','Отменить действие'),('admin','Панель менеджера')])
    app.job_queue.run_repeating(refresh, interval=settings.views_interval, first=15, job_kwargs={'max_instances': 1})
    app.job_queue.run_repeating(sync_partner, interval=settings.partner_interval, first=3, job_kwargs={'max_instances': 1})
    log.info('apify-config-v3-background: enabled=%s token_present=%s',settings.apify_enabled,bool(settings.apify_token))
    log.info('Local bot started; views interval %s seconds', settings.views_interval)
    log.info('User database directory: %s', settings.data_dir)

def main():
    # Single process lock prevents competing Telegram polling and payouts.
    import fcntl
    lock = (settings.data_dir / 'process.lock').open('w')
    try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: raise SystemExit('Бот уже запущен.')
    app = Application.builder().token(settings.telegram_token).post_init(initialized).build()
    for cmd, fn in [('start',start),('id',identify),('terms',show_rules),('admin',admin),('authors',authors),('review',review),('cancel',cancel),('support',support),('diagnostics',diagnostics)]:
        app.add_handler(CommandHandler(cmd, fn))
    for cmd in ['manager','unmanager','block','unblock','reply','prepare','paid','payouts','cancelpay','sync','bindaffiliate']:
        app.add_handler(CommandHandler(cmd, staff_command))
    app.add_handler(CallbackQueryHandler(callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text))
    app.add_error_handler(errors)
    app.run_polling(drop_pending_updates=False)

from manager_ui import ManagerPanel
import sys
manager_panel = ManagerPanel(sys.modules[__name__])

if __name__ == '__main__': main()
