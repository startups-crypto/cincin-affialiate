"""Recover only verified terms receipts. The report is never a source of permissions."""
import asyncio
import base64
from datetime import datetime
import hmac
import logging

from cryptography.fernet import Fernet, InvalidToken

from core import now
from services import checked

log = logging.getLogger("cincin.consent")


class ConsentSheet:
    """One private, authenticated receipt per cell, separate from report ranges."""

    def __init__(self, sheets, config):
        self.sheets = sheets
        bot_id = config.telegram_token.split(':', 1)[0]
        self.title = '_cincin_consent_v1_' + bot_id
        scope = f'cincin/consent/v1/{bot_id}/{config.google_spreadsheet_id}'
        key = hmac.digest(config.google_service_account['private_key'].encode(), scope.encode(), 'sha256')
        self.cipher = Fernet(base64.urlsafe_b64encode(key))
        self.values_url = f"{sheets.url}/values/'{self.title}'!A:A"

    def read(self):
        with self.sheets.lock:
            session = self.sheets.session
            metadata = checked(session.get(self.sheets.url, params={'fields': 'sheets(properties(title))'}, timeout=8))
            if not any(s['properties']['title'] == self.title for s in metadata['sheets']):
                props = {'title': self.title, 'hidden': True, 'gridProperties': {'columnCount': 1}}
                checked(session.post(self.sheets.url + ':batchUpdate',
                                     json={'requests': [{'addSheet': {'properties': props}}]}, timeout=8))
                return {}
            rows = checked(session.get(self.values_url, timeout=8)).get('values', [])
        receipts = {}
        invalid = 0
        for row in rows:
            if not row:
                continue
            try:
                raw = self.cipher.decrypt(str(row[0]).encode()).decode()
                user, timestamp = raw.split('/', 1)
                uid, at = int(user), datetime.fromisoformat(timestamp)
                if uid <= 0 or at.tzinfo is None or at > now():
                    raise ValueError
            except (InvalidToken, ValueError):
                invalid += 1
                continue
            receipts[uid] = min(receipts.get(uid, at), at)
        if invalid:
            log.warning('Ignored %d unverifiable consent receipts', invalid)
        return receipts

    def append(self, pending):
        rows = [[self.cipher.encrypt(f'{uid}/{at.isoformat()}'.encode()).decode()]
                for uid, at in pending.items()]
        with self.sheets.lock:
            result = checked(self.sheets.session.post(
                self.values_url + ':append', params={'valueInputOption': 'RAW'},
                json={'values': rows}, timeout=8))
            if result.get('updates', {}).get('updatedRows') != len(rows):
                raise RuntimeError('Incomplete receipt backup')


class ConsentBackup:
    """SQLite stays authoritative. Network I/O runs in a worker, SQLite on the bot thread."""

    def __init__(self, sheet):
        self.sheet = sheet
        self.receipts = {}
        self.loaded = False
        self.read_failed = False
        self.pending = {}
        self.lock = asyncio.Lock()

    @property
    def status(self):
        if self.read_failed:
            return 'ошибка чтения Google Sheets, повтор через минуту'
        if not self.loaded:
            return 'ожидается синхронизация с Google Sheets'
        if self.pending:
            return f'ожидают записи в Google Sheets: {len(self.pending)}'
        return 'синхронизирована'

    def restore(self, store, user):
        if user['accepted']:
            return user
        at = self.receipts.get(user['id'])
        if at is None:
            return user
        store.restore_consent(user['id'], at)
        return store.one('SELECT * FROM users WHERE id=?', (user['id'],))

    def queue(self, user):
        if user['accepted'] and user['accepted_at']:
            self.pending[user['id']] = datetime.fromisoformat(user['accepted_at'])

    async def sync(self, store):
        async with self.lock:
            try:
                if not self.loaded:
                    try:
                        self.receipts = await asyncio.to_thread(self.sheet.read)
                    except Exception:
                        self.read_failed = True
                        raise
                    self.read_failed = False
                    for user in store.rows('SELECT id, accepted, accepted_at FROM users WHERE accepted=1'):
                        self.queue(user)
                    self.loaded = True
                batch = {uid: at for uid, at in self.pending.items() if uid not in self.receipts}
                if batch:
                    await asyncio.to_thread(self.sheet.append, batch)
                    self.receipts.update(batch)
                for uid in self.receipts.keys() & self.pending.keys():
                    del self.pending[uid]
            except Exception as exc:
                # An append can have succeeded despite a timeout. Re-read before retrying.
                self.loaded = False
                log.warning('Consent backup delayed: %s', type(exc).__name__)
