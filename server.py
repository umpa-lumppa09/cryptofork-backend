from runtime_config import allowed_origins, public_backend_url
"""Consent-based first-party event collector with durable Telegram outbox."""
import html
from urllib.parse import urlsplit
from community import CommunityStore, CommunityWorker, TelegramClient
from auth import AuthService, cookie_value, SESSION_COOKIE
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from publication_catalog import PUBLICATION_TITLES

ARTICLES = {
    'ai-nodes': 'Что такое AI-ноды?', 'platforms': 'Топ-площадки для запуска нод',
    'first-node': 'Как запустить свою первую ноду?', 'earnings': 'Сколько можно заработать на нодах?',
    'novex': 'Обзор сети NOVEX', 'future': 'Будущее AI и Web3',
    'token2049-novex': 'Посетил TOKEN2049 Singapore. Узнал про хостинг блокчейн-нод. Начал без вложений. Вышел на $560+ в день',
}
ARTICLES.update(PUBLICATION_TITLES)
PAGES = {'index': 'Форум', 'forum': 'Форум', 'topic': 'Обсуждение', 'menu': 'Форум',
         'news': 'Новости', 'articles': 'Статьи', 'article': 'Статья', 'article-full': 'Статья',
         'login': 'Вход', 'register': 'Регистрация', 'account':'Личный кабинет', 'forgot-password': 'Восстановление пароля'}
CONTROLS = {
    'menu_open': 'открыл боковое меню', 'menu_close': 'закрыл боковое меню',
    'expand': 'клик по кнопке (Показать полностью)', 'collapse': 'клик по кнопке (Свернуть)',
    'article_read': 'просмотрел всю область развёрнутой статьи',
    'comments_read': 'читает комментарии (видно не менее 5 разных комментариев)',
    'comment_typing': 'пишет комментарий', 'comment_submit': 'отправил комментарий',
    'comment_reply': 'клик по кнопке (Ответить)', 'attach': 'клик по кнопке (Прикрепить файл)',
    'like': 'клик по кнопке (Нравится)', 'share': 'клик по кнопке (Поделиться)',
    'create_open': 'открыл создание обсуждения', 'create_submit': 'создал обсуждение в браузере',
    'add_section': 'добавил раздел в редакторе обсуждения', 'add_link': 'добавил кнопку в редакторе обсуждения',
    'remove_block': 'удалил блок в редакторе обсуждения', 'add_media': 'выбрал медиафайлы',
    'rubrics': 'открыл или закрыл список рубрик', 'search': 'выполнил поиск (без текста запроса)',
    'filter': 'изменил фильтр', 'pagination': 'переключил страницу списка',
    'sort': 'переключил сортировку', 'open_material': 'открыл материал',
    'login_click': 'клик по кнопке (Войти)', 'register_click': 'клик по кнопке (Создать аккаунт)',
    'login_submit': 'отправил форму входа', 'register_submit': 'отправил форму регистрации',
    'recover_submit': 'отправил форму восстановления пароля',
    'provider_vk': 'клик по кнопке входа через VK ID', 'provider_mail': 'клик по кнопке входа через Mail.ru',
    'related': 'перешёл по рекомендованному материалу или ресурсу',
    'custom_link': 'клик по кнопке со ссылкой в обсуждении',
}
UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$', re.I)
CONSENT_VERSION = '2026-11-17-v2'


def context(data):
    page = data.get('page')
    if page not in PAGES:
        raise ValueError('invalid_page')
    article = data.get('article', '')
    if article not in ARTICLES:
        article = ''
    return page, article


def page_label(page, article):
    return ('Статья: ' + ARTICLES.get(article, str(article)[:180])) if article else ('Раздел: ' + PAGES.get(page, str(page)[:100]))


def action_label(data):
    kind = data.get('type')
    page, article = context(data)
    if kind == 'page_view':
        return 'открыл статью' if article else 'зашёл в раздел ' + PAGES[page].lower()
    if kind == 'banner_click':
        placement = data.get('placement')
        if placement not in {'header', 'sidebar', 'article'}:
            raise ValueError('invalid_placement')
        brand = 'CryptoFork' if data.get('brand') == 'community' else 'NOVEX'
        where = {'header': 'из хэдера', 'sidebar': 'из бокового меню', 'article': 'в статье'}[placement]
        return f'клик по баннеру {brand} {where} на странице «{ARTICLES.get(article, PAGES[page])}»'
    if kind not in CONTROLS:
        raise ValueError('invalid_event')
    return CONTROLS[kind]


def client_ip(headers, peer, trust_proxy=False, proxy_secret=''):
    # Only Railway's ingress header, never a user-provided payload or arbitrary XFF chain.
    candidate = headers.get('X-Real-IP', '') if trust_proxy else peer
    supplied = headers.get('X-CF-Proxy-Key', '')
    if proxy_secret and hmac.compare_digest(str(supplied), proxy_secret):
        candidate = headers.get('X-CF-Visitor-IP', '')
    try:
        return str(ipaddress.ip_address(candidate.strip()))
    except ValueError:
        return 'недоступен'


from landing import LandingStore


class Store(CommunityStore, LandingStore):
    def __init__(self, path):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.execute('PRAGMA busy_timeout=5000')
        self.db.execute('CREATE TABLE IF NOT EXISTS traffic_notices(id TEXT PRIMARY KEY, payload TEXT NOT NULL, created REAL NOT NULL, sent INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL DEFAULT 0)')
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS leads(id INTEGER PRIMARY KEY AUTOINCREMENT, key_hash TEXT NOT NULL UNIQUE, created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS visits(id TEXT PRIMARY KEY, lead_id INTEGER NOT NULL REFERENCES leads(id), session_key TEXT NOT NULL,
            page TEXT NOT NULL, article TEXT NOT NULL, ip TEXT NOT NULL, created REAL NOT NULL, consent TEXT NOT NULL,
            root_message INTEGER, root_chat TEXT, UNIQUE(lead_id,session_key));
        CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, visit_id TEXT NOT NULL REFERENCES visits(id) ON DELETE CASCADE,
            type TEXT NOT NULL, action TEXT NOT NULL, page TEXT NOT NULL, article TEXT NOT NULL, created REAL NOT NULL,
            sent_message INTEGER, attempts INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL DEFAULT 0, last_error TEXT);
        CREATE INDEX IF NOT EXISTS pending_events ON events(sent_message,next_try,created);
        ''')
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(visits)')}
        if 'thread_repaired_at' not in columns:
            self.db.execute('ALTER TABLE visits ADD COLUMN thread_repaired_at REAL NOT NULL DEFAULT 0')
            self.db.commit()
        with self.db:
            # Retry old 400 failures once after this repair-capable worker starts.
            self.db.execute("UPDATE events SET next_try=0 WHERE sent_message IS NULL AND last_error='400'")
            self.db.execute('INSERT OR IGNORE INTO settings VALUES (?,?)', ('secret', secrets.token_hex(32)))
        self.secret = self.db.execute("SELECT value FROM settings WHERE key='secret'").fetchone()[0].encode()
        self.init_community()
        self.init_landing()

    def hash_key(self, key):
        return hmac.new(self.secret, key.encode(), hashlib.sha256).hexdigest()

    def token(self, visit_id):
        sig = hmac.new(self.secret, visit_id.encode(), hashlib.sha256).hexdigest()
        return visit_id + '.' + sig

    def verify(self, token):
        if not isinstance(token, str) or len(token) != 101:
            raise ValueError('invalid_token')
        visit_id, signature = token.split('.', 1)
        if not UUID_RE.fullmatch(visit_id) or not hmac.compare_digest(self.token(visit_id), token):
            raise ValueError('invalid_token')
        with self.lock:
            row = self.db.execute('SELECT * FROM visits WHERE id=?', (visit_id,)).fetchone()
        if not row or row['created'] < time.time() - 86400:
            raise ValueError('expired_visit')
        return row

    def visit(self, data, ip):
        if data.get('consent') != CONSENT_VERSION:
            raise ValueError('consent_required')
        key, session = data.get('visitorKey', ''), data.get('sessionKey', '')
        if not isinstance(key, str) or not UUID_RE.fullmatch(key) or not isinstance(session, str) or not UUID_RE.fullmatch(session):
            raise ValueError('invalid_identity')
        page, article = context(data)
        now = time.time()
        with self.lock, self.db:
            self.db.execute('INSERT OR IGNORE INTO leads(key_hash,created) VALUES(?,?)', (self.hash_key(key), now))
            lead = self.db.execute('SELECT id FROM leads WHERE key_hash=?', (self.hash_key(key),)).fetchone()['id']
            found = self.db.execute('SELECT id FROM visits WHERE lead_id=? AND session_key=?', (lead, session)).fetchone()
            if found:
                return {'token': self.token(found['id']), 'lead': lead, 'newVisit': False}
            visit_id = str(uuid.uuid4())
            self.db.execute('INSERT INTO visits(id,lead_id,session_key,page,article,ip,created,consent) VALUES(?,?,?,?,?,?,?,?)',
                            (visit_id, lead, session, page, article, ip, now, CONSENT_VERSION))
            self.db.execute('INSERT INTO events(id,visit_id,type,action,page,article,created) VALUES(?,?,?,?,?,?,?)',
                            (str(uuid.uuid4()), visit_id, 'visit', '', page, article, now))
        return {'token': self.token(visit_id), 'lead': lead, 'newVisit': True}

    def events(self, data):
        visit = self.verify(data.get('token'))
        events = data.get('events')
        if not isinstance(events, list) or not 1 <= len(events) <= 20:
            raise ValueError('invalid_batch')
        parsed = []
        for event in events:
            if not isinstance(event, dict) or not UUID_RE.fullmatch(str(event.get('id', ''))):
                raise ValueError('invalid_event_id')
            action = action_label(event)
            if event.get('type')=='comment_reply' and event.get('commentId'):
                with self.lock:
                    target=self.db.execute('SELECT id,author,text FROM comments WHERE id=? AND deleted IS NULL',(str(event['commentId']),)).fetchone()
                if target:action+=' на комментарий '+target['author']+' (#'+target['id'][:8]+'): «'+target['text'][:350]+'»'
            page, article = context(event)
            parsed.append((event['id'], visit['id'], event['type'], action, page, article, time.time()))
        with self.lock, self.db:
            count = self.db.execute('SELECT COUNT(*) FROM events WHERE visit_id=?', (visit['id'],)).fetchone()[0]
            if count > 1000:
                raise ValueError('session_limit')
            self.db.executemany('INSERT OR IGNORE INTO events(id,visit_id,type,action,page,article,created) VALUES(?,?,?,?,?,?,?)', parsed)
        return len(parsed)

    def revoke(self, token):
        visit = self.verify(token)
        with self.lock, self.db:
            lead = visit['lead_id']
            self.db.execute('DELETE FROM marketing WHERE event_id IN (SELECT e.id FROM events e JOIN visits v ON v.id=e.visit_id WHERE v.lead_id=?)',(lead,))
            self.db.execute('DELETE FROM presence WHERE visit_id IN (SELECT id FROM visits WHERE lead_id=?)',(lead,))
            self.db.execute('DELETE FROM visits WHERE lead_id=?', (lead,))
            self.db.execute('DELETE FROM leads WHERE id=?', (lead,))

    def next_event(self, now=None):
        with self.lock:
            return self.db.execute('''SELECT e.*,v.lead_id,v.ip,v.root_message,v.root_chat,v.created AS visit_created
                FROM events e JOIN visits v ON v.id=e.visit_id WHERE e.sent_message IS NULL AND e.next_try<=?
                AND (e.type='visit' OR v.root_message IS NOT NULL)
                ORDER BY e.created,e.rowid LIMIT 1''', (now or time.time(),)).fetchone()

    def sent(self, event, message_id, chat):
        with self.lock, self.db:
            self.db.execute('UPDATE events SET sent_message=?,last_error=NULL WHERE id=?', (message_id, event['id']))
            if event['type'] == 'visit':
                self.db.execute('UPDATE visits SET root_message=?,root_chat=? WHERE id=?', (message_id, chat, event['visit_id']))
            marketing_text='CryptoFork · Лид №'+str(event['lead_id'])+'\n'+('Новый визит' if event['type']=='visit' else 'Действие: '+event['action'].split('«')[0])+'\n'+page_label(event['page'],event['article'])
            self.db.execute('INSERT OR IGNORE INTO marketing(event_id,text) VALUES(?,?)',(event['id'],marketing_text))

    def repair_thread(self, visit_id):
        now = time.time()
        with self.lock, self.db:
            visit = self.db.execute('SELECT thread_repaired_at FROM visits WHERE id=?', (visit_id,)).fetchone()
            if not visit or now - visit['thread_repaired_at'] < 30:
                return False
            # A durable root event already exists. Requeue it before the older actions;
            # actions remain blocked by next_event until the new root is acknowledged.
            self.db.execute('UPDATE visits SET root_message=NULL,root_chat=NULL,thread_repaired_at=? WHERE id=?', (now, visit_id))
            self.db.execute("UPDATE events SET sent_message=NULL,attempts=0,next_try=0,last_error=NULL WHERE visit_id=? AND type='visit'", (visit_id,))
            self.db.execute('UPDATE events SET next_try=0,last_error=NULL WHERE visit_id=? AND sent_message IS NULL', (visit_id,))
        return True

    def failed(self, event, code, delay):
        with self.lock, self.db:
            self.db.execute('UPDATE events SET attempts=attempts+1,next_try=?,last_error=? WHERE id=?',
                            (time.time() + delay, str(code)[:80], event['id']))

    def prune(self):
        with self.lock, self.db:
            self.db.execute('DELETE FROM marketing WHERE event_id IN (SELECT e.id FROM events e JOIN visits v ON v.id=e.visit_id WHERE v.created<?)',(time.time()-30*86400,))
            self.db.execute('DELETE FROM presence WHERE visit_id NOT IN (SELECT id FROM visits)')
            self.db.execute('DELETE FROM visits WHERE created<?', (time.time()-30*86400,))
            self.db.execute('DELETE FROM leads WHERE created<? AND id NOT IN (SELECT lead_id FROM visits)', (time.time()-365*86400,))


def message_text(event):
    lead=html.escape(str(event['lead_id']))
    page=html.escape(page_label(event['page'],event['article']))
    if event['type']=='visit':
        ip=html.escape(event['ip'])
        link=('<a href="https://ipinfo.io/'+ip+'">'+ip+'</a>') if event['ip']!='недоступен' else ip
        return ('👋 <b>Новый посетитель</b>\n'
                + 'Лид <code>№'+lead+'</code>\n\n'
                + '📄 '+page+'\n'
                + '🌐 <b>IP:</b> '+link+'\n\n'
                + '<i>Подробная аналитика · после согласия</i>')
    action=event['action']
    if '90 секунд без сигнала' in action:
        heading='💤 <b>Нет сигнала 90 секунд</b>'
        description='Вкладка могла быть закрыта или свёрнута.'
    else:
        heading='⚡ <b>Действие посетителя</b>'
        description=action
    return (heading+'\nЛид <code>№'+lead+'</code>\n\n'
            +html.escape(description)+'\n\n📄 '+page)


def traffic_notice_text(data):
    def esc(value):return html.escape(str(value),quote=True)
    titles={'view':'👋 Страница открыта · скрипт запущен','active':'⏱ Вкладка видима 20 секунд','cta':'🎯 Клик по кнопке вебинара','expand':'📖 Открыта полная статья','novex':'🔗 Клик по баннеру NOVEX','load_ready':'✅ Основной контент отображён','load_problem':'⚠️ Проблема загрузки страницы','load_unknown':'⏳ Загрузка не подтверждена за 20 секунд'}
    campaign=data.get('campaign',{});geo=data.get('geo',{})
    country={'RU':'Россия','BY':'Беларусь','KZ':'Казахстан','UA':'Украина','PL':'Польша'}.get(geo.get('country'),geo.get('country',''))
    cities={'Saint Petersburg':'Санкт-Петербург','St Petersburg':'Санкт-Петербург','Moscow':'Москва'}
    city=cities.get(geo.get('city'),geo.get('city',''))
    regions={('RU','SPE'):'Санкт-Петербург',('RU','MOW'):'Москва',('RU','MOS'):'Московская область',('RU','LEN'):'Ленинградская область'}
    region=regions.get((geo.get('country'),geo.get('region')),geo.get('region',''))
    place=[]
    for value in (country,region,city):
        if value and value not in place:place.append(value)
    location=' · '.join(place) or 'не определён'
    variant={'1':'1 — вебинар','2':'2 — статья','portal':'портал'}.get(data.get('variant'),data.get('variant') or 'не определён')
    source=campaign.get('utm_source') or data.get('referrer') or 'не определён'
    lines=['<b>'+esc(titles[data['event']])+'</b>',
           'Загрузка <code>'+esc(data['load'][:8])+'</code>',
           '',
           '🌐 <b>Сайт:</b> <a href="https://'+esc(data['host']+data['path'])+'">'+esc(data['host']+data['path'])+'</a>',
           '📄 <b>Вариант:</b> '+esc(variant),
           '📍 <b>Регион IP ≈:</b> '+esc(location),
           '',
           '📣 <b>Реклама</b>',
           'Источник: <code>'+esc(source)+'</code>']
    if campaign.get('utm_medium'):lines.append('Канал: <code>'+esc(campaign['utm_medium'])+'</code>')
    lines.append('Кампания: <code>'+esc(campaign.get('utm_campaign') or 'нет метки')+'</code>')
    lines.append('Объявление: <code>'+esc(campaign.get('utm_content') or 'нет метки')+'</code>')
    if campaign.get('utm_term'):lines.append('Аудитория: <code>'+esc(campaign['utm_term'])+'</code>')
    health=data.get('health')
    if health:
        states={'ok':'✅ готово','error':'❌ ошибка','pending':'⏳ не подтверждено','na':'— не требуется'}
        lines+=['','<b>Проверка загрузки</b>']
        for key,label in [('text','Заголовок отображается'),('css','Стили подключены'),('image','Главное изображение'),('comments','API комментариев')]:
            lines.append(label+': '+states[health[key]])
        lines.append('Время проверки: <b>'+esc(f"{health['elapsed']/1000:.1f}")+' сек.</b>')
        if data['event']=='load_ready':lines.append('<i>Проверен основной контент. Это не гарантия загрузки всех элементов и не подтверждение человека.</i>')
        elif data['event']=='load_unknown':lines.append('<i>Подтверждение не получено вовремя. Возможны медленная сеть или фоновая вкладка.</i>')
    if data.get('diagnostics',{}).get('webdriver') is True:lines+=['','🤖 <b>Браузер сообщает об автоматизации</b> — это признак, не доказательство бота.']
    lines+=['','<i>Без cookies · номер загрузки, не уникального человека</i>']
    return '\n'.join(lines)


class TelegramWorker:
    def __init__(self, store, token, chat, stop=None, sender=None):
        self.store, self.token, self.chat = store, token, chat
        self.stop = stop or threading.Event()
        self.client = TelegramClient(token)
        self.sender = sender or self.send

    def send(self, payload):
        return self.client.call('sendMessage', payload)

    def once(self):
        with self.store.lock:
            notice = self.store.db.execute('SELECT * FROM traffic_notices WHERE sent=0 AND next_try<=? ORDER BY created LIMIT 1', (time.time(),)).fetchone()
        if notice:
            data = json.loads(notice['payload'])
            text=traffic_notice_text(data)
            result = self.sender({'chat_id':self.chat,'text':text,'parse_mode':'HTML','link_preview_options':{'is_disabled':True}})
            with self.store.lock, self.store.db:
                if result.get('ok'):
                    self.store.db.execute('UPDATE traffic_notices SET sent=1 WHERE id=?',(notice['id'],))
                else:
                    delay = max(30, int(result.get('parameters',{}).get('retry_after',0)))
                    self.store.db.execute('UPDATE traffic_notices SET attempts=attempts+1,next_try=? WHERE id=?',(time.time()+delay,notice['id']))
                self.store.db.execute('DELETE FROM traffic_notices WHERE created<?',(time.time()-7*86400,))
            return True
        event = self.store.next_event()
        if not event:
            return False
        if event['type'] != 'visit' and str(event['root_chat']) != str(self.chat):
            if self.store.repair_thread(event['visit_id']):
                logging.info('Telegram thread recovery scheduled: configured chat changed')
            else:
                self.store.failed(event, 'thread_repair_throttled', 30)
            return True
        try:
            payload = {'chat_id': self.chat, 'text': message_text(event), 'parse_mode':'HTML', 'link_preview_options': {'is_disabled': True}}
            if event['type'] != 'visit':
                payload['chat_id'] = event['root_chat']
                payload['reply_parameters'] = {'message_id': event['root_message'], 'allow_sending_without_reply': False}
            result = self.sender(payload)
            if result.get('ok'):
                self.store.sent(event, int(result['result']['message_id']), str(payload['chat_id']))
                logging.info('Telegram delivered: event=%s message_id=%s', event['type'], int(result['result']['message_id']))
            else:
                code = int(result.get('error_code', 500))
                description = str(result.get('description', '')).lower()
                missing_parent = code == 400 and event['type'] != 'visit' and any(phrase in description for phrase in (
                    'message to be replied not found', 'replied message not found', 'reply message not found', 'message_id_invalid'))
                if missing_parent:
                    if self.store.repair_thread(event['visit_id']):
                        logging.info('Telegram thread recovery scheduled: parent message no longer available')
                    else:
                        self.store.failed(event, 'thread_repair_throttled', 30)
                    return True
                logging.error('Telegram delivery rejected: code=%s event=%s', code, event['type'])
                retry = max(2, min(3600, int(result.get('parameters', {}).get('retry_after', 2 ** min(event['attempts']+1, 10)))))
                self.store.failed(event, code, max(retry, 300) if code in (400,401,403) else retry)
        except Exception:
            # Never log request URLs or exception text: bot token lives in URL.
            self.store.failed(event, 'network_error', 30)
            logging.error('Telegram delivery network error; retry scheduled')
        return True

    def run(self):
        last_prune = 0
        while not self.stop.is_set():
            try:
                if time.time()-last_prune > 3600:
                    self.store.prune()
                    last_prune = time.time()
                worked = self.once() if self.token and self.chat else False
            except Exception as error:
                # Keep the queue worker alive; do not log sensitive event data.
                logging.error('Telegram worker recovered: kind=%s', type(error).__name__)
                self.stop.wait(5)
                continue
            # Respect Telegram's per-chat delivery limits, including group chats.
            self.stop.wait(3.1 if worked else 1)


class CollectorServer(ThreadingHTTPServer):
    daemon_threads = True
    def __init__(self, addr, store, allowed_origins, configured=False, trust_proxy=False, proxy_secret=''):
        super().__init__(addr, Handler)
        self.store, self.origins, self.configured, self.trust_proxy = store, set(allowed_origins), configured, trust_proxy
        self.proxy_secret = proxy_secret
        self.webhook_secret = store.hash_key('telegram-webhook')
        self.auth=AuthService(store)
        self.rates, self.rate_lock = OrderedDict(), threading.Lock()

    def rate_ok(self, ip):
        now = time.time()
        with self.rate_lock:
            while len(self.rates) > 10000:
                self.rates.popitem(last=False)
            count, start = self.rates.get(ip, (0, now))
            if now-start > 60:
                count, start = 0, now
            self.rates[ip] = (count+1, start)
            return count < 180


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    def log_message(self, *args):
        pass  # Do not retain IPs, page paths or payloads in request logs.

    def reply(self, code, body):
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        origin = self.headers.get('Origin', '')
        if origin in self.server.origins:
            self.send_header('Access-Control-Allow-Origin', origin)
        self.send_header('Vary', 'Origin')
        self.send_header('Access-Control-Allow-Methods', 'POST, OPTIONS, GET')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Access-Control-Max-Age', '600')
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def auth_request(self):
        if not urlsplit(self.path).path.startswith('/auth/'):return False
        if not self.server.proxy_secret or not hmac.compare_digest(self.headers.get('X-CF-Proxy-Key',''),self.server.proxy_secret):
            self.reply(403,{'error':'denied'});return True
        action=urlsplit(self.path).path.removeprefix('/auth/')
        query={k:v[0] for k,v in __import__('urllib.parse',fromlist=['parse_qs']).parse_qs(urlsplit(self.path).query).items()}
        ip=client_ip(self.headers,self.client_address[0],self.server.trust_proxy,self.server.proxy_secret)
        self.server.auth.handle(self,action,query,ip);return True
    def landing_request(self):
        if not self.server.proxy_secret or not hmac.compare_digest(
            self.headers.get('X-CF-Proxy-Key', ''), self.server.proxy_secret
        ):
            return self.reply(403, {'error': 'denied'})
        if self.command == 'GET':
            return self.reply(200, {'mode': self.server.store.landing_mode()})
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 512:
                return self.reply(400, {'error': 'invalid_request'})
            self.connection.settimeout(5)
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError('invalid request')
            self.server.store.record_landing_event(data)
            return self.reply(200, {'ok': True})
        except (ValueError, TypeError, OSError):
            return self.reply(400, {'error': 'invalid_request'})
        except sqlite3.Error:
            return self.reply(503, {'error': 'temporarily_unavailable'})

    def do_GET(self):
        if self.path == '/api/info':
            if not self.server.proxy_secret or not hmac.compare_digest(self.headers.get('X-CF-Proxy-Key', ''), self.server.proxy_secret):
                return self.reply(403, {'error': 'denied'})
            with self.server.store.lock:
                row = self.server.store.db.execute("SELECT value FROM settings WHERE key='owner_info'").fetchone()
            data = json.loads(row['value']) if row else {'name': 'Анненков Михаил Владимирович', 'inn': '434501171692'}
            return self.reply(200, data)
        if self.path == '/api/landing':
            return self.landing_request()
        if self.auth_request():return
        if self.path.startswith('/media/'):
            cid=urlsplit(self.path).path.removeprefix('/media/')
            media=self.server.store.media_file(cid)
            if not media:return self.reply(404,{'error':'not_found'})
            self.send_response(200);self.send_header('Content-Type',media['mime']);self.send_header('Content-Length',str(len(media['data'])));self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.end_headers();self.wfile.write(media['data']);return
        if self.path == '/health':
            self.reply(200, {'ok':True, 'telegramConfigured':self.server.configured})
        else:
            self.reply(404, {'error':'not_found'})

    def do_OPTIONS(self):
        self.reply(204 if self.headers.get('Origin') in self.server.origins else 403, {})

    def do_POST(self):
        self.close_connection = True
        if self.path == '/api/traffic':
            if not self.server.proxy_secret or not hmac.compare_digest(self.headers.get('X-CF-Proxy-Key',''),self.server.proxy_secret):
                return self.reply(403, {'error':'denied'})
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=4096: return self.reply(400,{'error':'invalid_size'})
                self.connection.settimeout(5)
                data=json.loads(self.rfile.read(size))
                if not isinstance(data,dict): raise ValueError()
                if data.get('event') not in ('view','active','cta','expand','novex','load_ready','load_problem','load_unknown','page_exit','engaged','scroll','server_request'): raise ValueError()
                import uuid
                uuid.UUID(data.get('id',''));uuid.UUID(data.get('load',''))
                origin=urlsplit(data.get('origin',''))
                if origin.scheme!='https' or origin.path not in ('','/') or origin.query or origin.fragment or origin.username: raise ValueError()
                if origin.hostname not in ('cryptofork.net','www.cryptofork.net','cryptofork.club','www.cryptofork.club'): raise ValueError()
                path=data.get('path','')
                if not isinstance(path,str) or not path.startswith('/') or len(path)>180 or any(c in path for c in ('?','#','\\','\n','\r')): raise ValueError()
                clean={k:data[k] for k in ('id','load','event','path')};clean['host']=origin.hostname
                def text(value):
                    if not isinstance(value,str):return ''
                    return ''.join(c for c in value if ord(c)>=32 and ord(c)!=127)[:160]
                campaign=data.get('campaign',{})
                if not isinstance(campaign,dict):raise ValueError()
                clean['campaign']={k:text(campaign.get(k,'')) for k in ('utm_source','utm_medium','utm_campaign','utm_content','utm_term','utm_placement')}
                geo=data.get('geo',{})
                if not isinstance(geo,dict):raise ValueError()
                clean['geo']={k:text(geo.get(k,'')) for k in ('country','region','city')}
                clean['variant']=text(data.get('variant',''))
                referrer=text(data.get('referrer',''))
                if referrer and (not re.fullmatch(r'[a-zA-Z0-9.-]{1,160}',referrer)):referrer=''
                clean['referrer']=referrer
                clean['user_agent']=''.join(c for c in str(data.get('user_agent','')) if 32<=ord(c)!=127)[:512]
                diagnostic=data.get('diagnostics',{})
                if not isinstance(diagnostic,dict):raise ValueError()
                details={}
                for name,limit in [('elapsed_ms',86400000),('visible_ms',86400000),('interactions',10000),('max_scroll',100),('js_errors',1000),('resource_errors',1000),('ttfb_ms',3600000),('dom_ms',3600000),('load_ms',3600000)]:
                    value=diagnostic.get(name)
                    if type(value) is int and 0<=value<=limit:details[name]=value
                if type(diagnostic.get('webdriver')) is bool:details['webdriver']=diagnostic['webdriver']
                for name in ('telemetry_version','client_time','started_at','language','visibility'):
                    if isinstance(diagnostic.get(name),str):details[name]=text(diagnostic[name])[:40]
                clean['diagnostics']=details
                clean['proxy_version']=text(data.get('proxy_version',''))
                if data['event']=='server_request':
                    method=data.get('request_method')
                    if method not in ('GET','HEAD'):raise ValueError()
                    clean['request_method']=method
                    clean['response_status']=200
                    clean['sec_fetch_dest']=text(data.get('sec_fetch_dest',''))
                    clean['sec_fetch_mode']=text(data.get('sec_fetch_mode',''))
                if data['event'] in ('load_ready','load_problem','load_unknown'):
                    health=data.get('health')
                    if not isinstance(health,dict):raise ValueError()
                    allowed_states=('ok','error','pending','na')
                    if any(health.get(k) not in allowed_states for k in ('text','css','image','comments')):raise ValueError()
                    elapsed=health.get('elapsed')
                    if type(elapsed) is not int or not 0<=elapsed<=3600000:raise ValueError()
                    clean['health']={k:health[k] for k in ('text','css','image','comments','elapsed')}
                with self.server.store.lock,self.server.store.db:
                    pending=self.server.store.db.execute('SELECT count(*) FROM traffic_notices WHERE sent=0').fetchone()[0]
                    if pending>=1000:return self.reply(429,{'error':'queue_full'})
                    self.server.store.db.execute('INSERT OR IGNORE INTO traffic_notices(id,payload,created) VALUES(?,?,?)',(data['id'],json.dumps(clean),time.time()))
                    if data['event'] in ('page_exit','engaged','scroll','server_request'):self.server.store.db.execute('UPDATE traffic_notices SET sent=1 WHERE id=?',(data['id'],))
                return self.reply(200,{'ok':True})
            except (ValueError,TypeError,KeyError,OSError):
                return self.reply(400,{'error':'invalid_request'})
        if self.path == '/api/landing':
            return self.landing_request()
        if self.auth_request():return
        if self.path=='/telegram/callback':
            if not hmac.compare_digest(self.headers.get('X-Telegram-Bot-Api-Secret-Token',''),self.server.webhook_secret):
                return self.reply(403,{'error':'denied'})
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=65536:return self.reply(413,{'error':'body_limit'})
                self.connection.settimeout(10)
                self.server.store.accept_callback(json.loads(self.rfile.read(size)))
                return self.reply(200,{'ok':True})
            except (ValueError,TypeError,KeyError,OSError):return self.reply(400,{'error':'invalid_request'})
        if self.headers.get('Origin') not in self.server.origins:
            return self.reply(403, {'error':'origin_denied'})
        ip = client_ip(self.headers, self.client_address[0], self.server.trust_proxy, self.server.proxy_secret)
        if not self.server.rate_ok(ip):
            return self.reply(429, {'error':'rate_limited'})
        if self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json':
            return self.reply(415, {'error':'json_required'})
        try:
            size = int(self.headers.get('Content-Length','0'))
            if not 0 < size <= (3*1024*1024 if self.path=='/api/community' else 32768):
                return self.reply(413, {'error':'body_limit'})
            self.connection.settimeout(10)
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError('invalid_body')
            if self.path == '/api/community':
                return self.reply(200,self.server.store.community(data,ip,self.server.auth.current(cookie_value(self.headers,SESSION_COOKIE))))
            if self.path == '/api/presence':
                return self.reply(200,self.server.store.presence_update(data))
            if self.path == '/api/visit':
                result = self.server.store.visit(data, ip)
                return self.reply(200, result)
            if self.path == '/api/events':
                return self.reply(200, {'accepted': self.server.store.events(data)})
            if self.path == '/api/revoke':
                self.server.store.revoke(data.get('token'))
                return self.reply(200, {'ok':True})
            self.reply(404, {'error':'not_found'})
        except (ValueError, TypeError, KeyError) as error:
            permitted={'media_invalid_or_too_large','media_invalid','empty_comment','invalid_comment','comment_rate_limit','parent_unavailable','media_storage_full','comment_unavailable'}
            self.reply(400, {'error':str(error) if str(error) in permitted else 'invalid_request'})
        except (OSError, sqlite3.Error):
            self.reply(503, {'error':'temporarily_unavailable'})


def main():
    logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
    data_dir = os.getenv('DATA_DIR', '/data')
    store = Store(str(Path(data_dir) / 'analytics.sqlite3'))
    # One-time owner-requested moderation cleanup; exact thread and text only.
    migration='moderation-remove-comment-2026-11-19'
    with store.lock,store.db:
        if not store.db.execute('SELECT 1 FROM settings WHERE key=?',(migration,)).fetchone():
            targets=store.db.execute('SELECT id FROM comments WHERE thread=? AND text=? AND deleted IS NULL',('article-token2049-novex','Получил 5$ как их вывести?')).fetchall()
            if len(targets)==1:
                store.delete_comment(targets[0]['id'])
                store.db.execute('INSERT INTO settings VALUES(?,?)',(migration,'done'))
                logging.info('Owner-requested comment removal completed')
            else:logging.info('Owner-requested comment removal: matches=%s',len(targets))
    token = os.getenv('TELEGRAM_BOT_TOKEN','').strip()
    chat = os.getenv('TELEGRAM_CHAT_ID','').strip()
    if token and chat: public_backend_url()  # Fail early if the Telegram webhook origin is missing.
    server = CollectorServer(('0.0.0.0',int(os.getenv('PORT','8080'))), store,
        allowed_origins(),bool(token and chat),
        bool(os.getenv('RAILWAY_ENVIRONMENT_ID')), os.getenv('ANALYTICS_PROXY_SECRET', ''))
    worker = TelegramWorker(store, token, chat)
    thread = threading.Thread(target=worker.run, daemon=True)
    thread.start()
    community_worker=CommunityWorker(store,worker.client,chat,worker.stop,os.getenv('MARKETING_CHAT_ID','').strip())
    threading.Thread(target=community_worker.run,daemon=True).start()
    logging.info('Collector ready. Telegram configured: %s', bool(token and chat))
    with store.lock:
        pending = store.db.execute('SELECT count(*) FROM events WHERE sent_message IS NULL').fetchone()[0]
        sent = store.db.execute('SELECT count(*) FROM events WHERE sent_message IS NOT NULL').fetchone()[0]
        visits = store.db.execute('SELECT count(*) FROM visits').fetchone()[0]
        errors = store.db.execute('SELECT last_error,count(*) FROM events WHERE last_error IS NOT NULL GROUP BY last_error').fetchall()
    logging.info('Delivery status: visits=%s pending=%s delivered=%s errors=%s', visits, pending, sent, [tuple(row) for row in errors])
    try:
        server.serve_forever()
    finally:
        worker.stop.set()
        server.server_close()
        store.db.close()

if __name__ == '__main__':
    main()
