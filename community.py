from runtime_config import public_backend_url
from landing import COMMAND, LandingCommands
"""Public comments, Telegram moderation, first-party presence; no cross-site tracking."""
import base64, hashlib, hmac, html, json, logging, os, re, secrets, threading, time, urllib.request, urllib.error, uuid
from urllib.parse import quote
from author_replies import AuthorReplyMixin
from publication_catalog import PUBLICATION_TITLES

THREADS={'forum-topic'}|{'article-'+s for s in ('ai-nodes','platforms','first-node','earnings','novex','future','token2049-novex')}
SEEDS=[('manuzleek','Manuzleek','purple','Отличный гайд, спасибо! А какие проекты сейчас самые стабильные для старта? Интересует минимальный порог входа и реальная доходность.',17,None),('dmitry','DmitryVolkov','man','@NodeMaster Сейчас чаще всего рекомендуют ThreeAI, OpenCompute и AetherNet. Для старта проще всего ThreeAI — требования ниже (от 16 ГБ RAM), доходность ~8–12% в месяц.',12,'manuzleek'),('alex','CryptoAlex','anime','Подскажите, можно ли запускать ноду на домашнем ПК? Или лучше сразу арендовать сервер?',9,None)]
ARTICLE_TITLES={'ai-nodes':'Что такое AI-ноды?','platforms':'Топ-площадки для запуска нод','first-node':'Как запустить свою первую ноду?','earnings':'Сколько можно заработать на нодах?','novex':'Обзор сети NOVEX','token2049-novex':'TOKEN2049: от бесплатной ноды к серверной инфраструктуре','future':'Будущее AI и Web3'}
THREADS.update("article-"+slug for slug in PUBLICATION_TITLES)
ARTICLE_TITLES.update(PUBLICATION_TITLES)
MAX_MEDIA=2*1024*1024

def valid_uuid(value):
    try:return str(uuid.UUID(str(value)))==value
    except (ValueError,TypeError,AttributeError):return False

def file_data(media):
    if media is None:return None
    if not isinstance(media,dict):raise ValueError('media_invalid')
    mime=media.get('type','');data=base64.b64decode(media.get('data',''),validate=True)
    signatures={'image/png':lambda b:b.startswith(b'\x89PNG\r\n\x1a\n'),'image/jpeg':lambda b:b.startswith(b'\xff\xd8\xff'),'image/gif':lambda b:b.startswith((b'GIF87a',b'GIF89a')),'image/webp':lambda b:b.startswith(b'RIFF') and b[8:12]==b'WEBP','video/mp4':lambda b:b[4:8]==b'ftyp','video/webm':lambda b:b.startswith(b'\x1aE\xdf\xa3'),'audio/mpeg':lambda b:b.startswith(b'ID3') or b.startswith(b'\xff'),'audio/ogg':lambda b:b.startswith(b'OggS'),'audio/wav':lambda b:b.startswith(b'RIFF') and b[8:12]==b'WAVE'}
    if not data or len(data)>MAX_MEDIA or mime not in signatures or not signatures[mime](data):raise ValueError('media_invalid_or_too_large')
    return mime,data

class CommunityStore:
    def init_community(self):
        with self.lock,self.db:
            self.db.executescript('''
            CREATE TABLE IF NOT EXISTS article_readers(thread TEXT NOT NULL,reader TEXT NOT NULL,created REAL NOT NULL,PRIMARY KEY(thread,reader));
            CREATE TABLE IF NOT EXISTS comments(id TEXT PRIMARY KEY,thread TEXT NOT NULL,seed TEXT,author TEXT NOT NULL,avatar TEXT NOT NULL,text TEXT NOT NULL,parent TEXT,actor TEXT NOT NULL,visit_id TEXT,created REAL NOT NULL,deleted REAL,initial_likes INTEGER NOT NULL DEFAULT 0,UNIQUE(thread,seed));
            CREATE TABLE IF NOT EXISTS media(comment_id TEXT PRIMARY KEY,mime TEXT NOT NULL,data BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS reactions(comment_id TEXT NOT NULL,actor TEXT NOT NULL,PRIMARY KEY(comment_id,actor));
            CREATE TABLE IF NOT EXISTS comment_jobs(comment_id TEXT PRIMARY KEY,message_id INTEGER,chat TEXT,media_sent INTEGER DEFAULT 0,done INTEGER DEFAULT 0,attempts INTEGER DEFAULT 0,next_try REAL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS presence(visit_id TEXT PRIMARY KEY,last_seen REAL NOT NULL,page TEXT NOT NULL,article TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'visible',reported INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS marketing(event_id TEXT PRIMARY KEY,text TEXT NOT NULL,sent INTEGER,next_try REAL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS callback_jobs(id TEXT PRIMARY KEY,payload TEXT NOT NULL,done INTEGER NOT NULL DEFAULT 0);
            ''')
            self.db.execute("CREATE TABLE IF NOT EXISTS author_replies(comment_id TEXT PRIMARY KEY,chat TEXT,sender TEXT,state TEXT,created REAL,prompt_id INTEGER,reply_id TEXT)")
            self.db.execute("CREATE TABLE IF NOT EXISTS author_inbox(id TEXT PRIMARY KEY,payload TEXT,done INTEGER DEFAULT 0,next_try REAL DEFAULT 0)")
            columns={r[1] for r in self.db.execute('PRAGMA table_info(comment_jobs)')}
            if 'author_markup' not in columns:self.db.execute('ALTER TABLE comment_jobs ADD COLUMN author_markup INTEGER NOT NULL DEFAULT 0')
            if 'markup_done' not in columns:self.db.execute('ALTER TABLE comment_jobs ADD COLUMN markup_done INTEGER NOT NULL DEFAULT 0')
    def accept_callback(self,update):
        query=update.get('callback_query') if isinstance(update,dict) else None
        if not query:
            msg=update.get('message') if isinstance(update,dict) else None
            if msg and COMMAND.fullmatch(msg.get('text', '')):
                update_id = update.get('update_id')
                if type(update_id) is int:
                    with self.lock, self.db:
                        self.db.execute('INSERT OR IGNORE INTO callback_jobs(id,payload) VALUES (?,?)',
                                        ('landing:' + str(update_id), json.dumps({'landing_message': msg})))
                return
            if msg and msg.get('from',{}).get('id') and len(json.dumps(msg))<200000:
                with self.lock:
                    pending=self.db.execute("SELECT 1 FROM author_replies WHERE chat=? AND sender=? AND state='waiting'",(str(msg.get('chat',{}).get('id')),str(msg['from']['id']))).fetchone()
                if not pending:return
                with self.lock,self.db:self.db.execute('INSERT OR IGNORE INTO author_inbox(id,payload) VALUES(?,?)',(str(update.get('update_id')),json.dumps(msg)))
            return
        message=query.get('message',{});chat=message.get('chat',{})
        if not isinstance(query.get('id'),str) or len(query['id'])>256:return
        data=query.get('data','')
        if not isinstance(data,str) or len(data)>128:return
        reduced={'id':query['id'],'data':data,'from':{'id':query.get('from',{}).get('id')},'message':{'message_id':message.get('message_id'),'chat':{'id':chat.get('id')}}}
        with self.lock,self.db:self.db.execute('INSERT OR IGNORE INTO callback_jobs(id,payload) VALUES(?,?)',(query['id'],json.dumps(reduced)))
    def seed_thread(self,thread):
        if thread not in THREADS:raise ValueError('invalid_thread')
        if thread=='article-token2049-novex' or thread.removeprefix('article-') in PUBLICATION_TITLES:return
        with self.lock,self.db:
            for i,(seed,author,avatar,text,likes,parent_seed) in enumerate(SEEDS):
                parent=None
                if parent_seed:parent=self.db.execute('SELECT id FROM comments WHERE thread=? AND seed=?',(thread,parent_seed)).fetchone()['id']
                self.db.execute('INSERT OR IGNORE INTO comments(id,thread,seed,author,avatar,text,parent,actor,created,initial_likes) VALUES(?,?,?,?,?,?,?,?,?,?)',(str(uuid.uuid4()),thread,seed,author,avatar,text,parent,'seed',1700000000+i,likes))
    def optional_visit(self,token):
        if not token:return None
        try:return self.verify(token)
        except (ValueError,TypeError):return None
    def community(self,data,ip,user=None):
        thread=data.get('thread');self.seed_thread(thread)
        op=data.get('operation')
        if op=='list':return self.list_comments(thread)
        if op in ('read_stats','read_complete'):
            if thread!='article-token2049-novex':raise ValueError('invalid_thread')
            with self.lock,self.db:
                added=False
                if op=='read_complete':
                    reader=data.get('readerKey')
                    if not valid_uuid(reader):raise ValueError('invalid_actor')
                    result=self.db.execute('INSERT OR IGNORE INTO article_readers(thread,reader,created) VALUES(?,?,?)',(thread,self.hash_key('article-reader:'+reader),time.time()))
                    added=result.rowcount==1
                count=self.db.execute('SELECT COUNT(*) FROM article_readers WHERE thread=?',(thread,)).fetchone()[0]
            return {'views':11493+count,'added':added}

        key=data.get('actorKey')
        if not user and not valid_uuid(key):raise ValueError('invalid_actor')
        actor=self.hash_key('account:'+user['id']) if user else self.hash_key('comment:'+key);visit=self.optional_visit(data.get('token'));now=time.time()
        if op=='create':
            cid=data.get('id');text=data.get('text','');parent=data.get('parent') or None
            if not valid_uuid(cid) or not isinstance(text,str) or len(text)>2000:raise ValueError('invalid_comment')
            text=text.strip();media=file_data(data.get('media'))
            if not text and not media:raise ValueError('empty_comment')
            with self.lock,self.db:
                existing=self.db.execute('SELECT actor FROM comments WHERE id=?',(cid,)).fetchone()
                if existing:
                    if existing['actor']!=actor:raise ValueError('invalid_comment')
                    return {'id':cid}
                if self.db.execute('SELECT count(*) FROM comments WHERE thread=?',(thread,)).fetchone()[0]>=1000:raise ValueError('comment_rate_limit')
                if self.db.execute('SELECT count(*) FROM comments WHERE actor=? AND created>?',(actor,now-60)).fetchone()[0]>=6:raise ValueError('comment_rate_limit')
                if parent and not self.db.execute('SELECT id FROM comments WHERE id=? AND thread=? AND deleted IS NULL',(parent,thread)).fetchone():raise ValueError('parent_unavailable')
                if media and self.db.execute('SELECT COALESCE(SUM(length(data)),0) FROM media').fetchone()[0]+len(media[1])>256*1024*1024:raise ValueError('media_storage_full')
                self.db.execute('INSERT INTO comments(id,thread,author,avatar,text,parent,actor,visit_id,created) VALUES(?,?,?,?,?,?,?,?,?)',(cid,thread,user['displayName'] if user else 'Гость','man',text,parent,actor,visit['id'] if visit else None,now))
                if media:self.db.execute('INSERT INTO media VALUES(?,?,?)',(cid,media[0],media[1]))
                self.db.execute('INSERT INTO comment_jobs(comment_id) VALUES(?)',(cid,))
            return {'id':cid}
        if op=='react':
            cid=data.get('id');liked=data.get('liked')
            if type(liked) is not bool:raise ValueError('invalid_reaction')
            with self.lock,self.db:
                comment=self.db.execute('SELECT * FROM comments WHERE id=? AND thread=? AND deleted IS NULL',(cid,thread)).fetchone()
                if not comment:raise ValueError('comment_unavailable')
                previous=bool(self.db.execute('SELECT 1 FROM reactions WHERE comment_id=? AND actor=?',(cid,actor)).fetchone())
                if liked:self.db.execute('INSERT OR IGNORE INTO reactions VALUES(?,?)',(cid,actor))
                else:self.db.execute('DELETE FROM reactions WHERE comment_id=? AND actor=?',(cid,actor))
                if previous!=liked and visit:
                    verb='поставил лайк' if liked else 'снял лайк'
                    action=f'{verb} на комментарий {comment["author"]} (#{cid[:8]}): «{comment["text"][:350]}»'
                    self.db.execute('INSERT INTO events(id,visit_id,type,action,page,article,created) VALUES(?,?,?,?,?,?,?)',(str(uuid.uuid4()),visit['id'],'reaction',action,'topic' if thread=='forum-topic' else 'article',thread.removeprefix('article-') if thread!='forum-topic' else '',now))
                count=comment['initial_likes']+self.db.execute('SELECT count(*) FROM reactions WHERE comment_id=?',(cid,)).fetchone()[0]
            return {'likes':count,'liked':liked}
        raise ValueError('invalid_operation')
    def list_comments(self,thread):
        with self.lock:
            rows=self.db.execute('''SELECT c.*,m.mime,(SELECT count(*) FROM reactions r WHERE r.comment_id=c.id)+c.initial_likes AS likes FROM comments c LEFT JOIN media m ON m.comment_id=c.id WHERE c.thread=? ORDER BY c.created,c.rowid LIMIT 1000''',(thread,)).fetchall()
            profiles={}
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone():
                profiles={self.hash_key('account:'+u['id']):u for u in self.db.execute('SELECT id,display_name,avatar FROM users')}
        return {'comments':[{'id':r['id'],'author':profiles[r['actor']]['display_name'] if r['actor'] in profiles else r['author'],'avatar':(profiles[r['actor']]['avatar'] or '') if r['actor'] in profiles else r['avatar'],'text':r['text'] if not r['deleted'] else '', 'parent':r['parent'],'created':r['created'],'deleted':bool(r['deleted']),'likes':r['likes'],'isAuthor':r['actor']=='editor:timur-mordanov','media':{'url':'/api/analytics/media?id='+r['id'],'type':r['mime']} if r['mime'] and not r['deleted'] else None} for r in rows]}
    def media_file(self,cid):
        with self.lock:return self.db.execute('SELECT m.* FROM media m JOIN comments c ON c.id=m.comment_id WHERE m.comment_id=? AND c.deleted IS NULL',(cid,)).fetchone()
    def deletion_data(self,cid):
        signature=hmac.new(self.secret,('delete:'+cid).encode(),hashlib.sha256).hexdigest()[:16]
        return 'del:'+cid+':'+signature
    def delete_comment(self,cid):
        with self.lock,self.db:
            if not self.db.execute('SELECT id FROM comments WHERE id=?',(cid,)).fetchone():return False
            self.db.execute('UPDATE comments SET deleted=?,text=? WHERE id=?',(time.time(),'',cid))
            self.db.execute('DELETE FROM media WHERE comment_id=?',(cid,));self.db.execute('DELETE FROM reactions WHERE comment_id=?',(cid,));return True
    def presence_update(self,data):
        visit=self.verify(data.get('token'));page=data.get('page');article=data.get('article','')
        if page not in ('index','forum','topic','menu','news','articles','article','article-full','login','register','forgot-password'):raise ValueError('invalid_page')
        if article not in ARTICLE_TITLES:article=''
        state=data.get('state')
        if state not in ('visible','hidden','external','navigating'):raise ValueError('invalid_presence')
        with self.lock,self.db:self.db.execute('INSERT INTO presence(visit_id,last_seen,page,article,state) VALUES(?,?,?,?,?) ON CONFLICT(visit_id) DO UPDATE SET last_seen=excluded.last_seen,page=excluded.page,article=excluded.article,state=excluded.state,reported=0',(visit['id'],time.time(),page,article,state))
        return {'ok':True}
    def inactive_visits(self,now=None):
        now=now or time.time()
        with self.lock,self.db:
            rows=self.db.execute("SELECT p.* FROM presence p JOIN visits v ON v.id=p.visit_id WHERE p.reported=0 AND p.state!='external' AND p.last_seen<?",(now-90,)).fetchall()
            for row in rows:
                self.db.execute('INSERT INTO events(id,visit_id,type,action,page,article,created) VALUES(?,?,?,?,?,?,?)',(str(uuid.uuid4()),row['visit_id'],'inactive','посетитель перестал быть активным: 90 секунд без сигнала. Возможны закрытие страницы или уход в фон.',row['page'],row['article'],now))
                self.db.execute('UPDATE presence SET reported=1 WHERE visit_id=?',(row['visit_id'],))
        return len(rows)


class TelegramClient:
    _guard=threading.Lock();_last={}
    def __init__(self,token):self.token=token
    def call(self,method,payload,file=None):
        if method.startswith('send') and payload.get('chat_id'):
            chat=str(payload['chat_id'])
            with self._guard:
                delay=max(0,self._last.get(chat,0)+3.1-time.monotonic())
                if delay:time.sleep(delay)
                self._last[chat]=time.monotonic()
        if file:
            name,mime,content=file;boundary='cf'+secrets.token_hex(12);parts=[]
            for key,value in payload.items():
                value=json.dumps(value) if isinstance(value,(dict,list,bool)) else str(value)
                parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\nContent-Type: {mime}\r\n\r\n'.encode()+content+b'\r\n')
            parts.append(f'--{boundary}--\r\n'.encode());body=b''.join(parts);ctype='multipart/form-data; boundary='+boundary
        else:body=json.dumps(payload).encode();ctype='application/json'
        req=urllib.request.Request('https://api.telegram.org/bot'+self.token+'/'+method,data=body,headers={'Content-Type':ctype})
        try:
            with urllib.request.urlopen(req,timeout=35) as response:return json.load(response)
        except urllib.error.HTTPError as error:
            try:return json.load(error)
            except (ValueError,OSError):return {'ok':False,'error_code':error.code}
        except Exception as error:
            logging.warning('Telegram transport retry: method=%s kind=%s',method,type(error).__name__)
            return {'ok':False,'error_code':503}

class CommunityWorker(AuthorReplyMixin, LandingCommands):
    def __init__(self,store,client,chat,stop,marketing=''):
        self.store,self.client,self.chat,self.stop,self.marketing=store,client,chat,stop,marketing
    def markup(self,cid,deleted=False):
        with self.store.lock:reply=self.store.db.execute('SELECT state FROM author_replies WHERE comment_id=?',(cid,)).fetchone()
        state=reply['state'] if reply else ''
        keyboard=[[{'text':'Комментарий удалён' if deleted else 'Удалить','callback_data':('gone:'+cid) if deleted else self.store.deletion_data(cid)}]]
        if not deleted:keyboard.append([{'text':'Ответ отправлен' if state=='sent' else 'Ожидается ответ' if state=='waiting' else 'Ответ от автора','callback_data':('answered:'+cid) if state=='sent' else ('waiting:'+cid) if state=='waiting' else self.reply_data(cid)}])
        return {'inline_keyboard':keyboard}
    def notify_once(self):
        s=self.store
        with s.lock:job=s.db.execute('''SELECT j.*,c.text,c.author,c.parent,c.thread,c.visit_id,c.deleted,c.created FROM comment_jobs j JOIN comments c ON c.id=j.comment_id WHERE j.done=0 AND j.next_try<=? ORDER BY c.created LIMIT 1''',(time.time(),)).fetchone()
        if not job:return False
        cid=job['comment_id']
        if job['deleted']:
            with s.lock,s.db:s.db.execute('UPDATE comment_jobs SET done=1 WHERE comment_id=?',(cid,))
            return True
        with s.lock:
            visit=s.db.execute('SELECT * FROM visits WHERE id=?',(job['visit_id'],)).fetchone() if job['visit_id'] else None
            parent=s.db.execute('SELECT * FROM comments WHERE id=?',(job['parent'],)).fetchone() if job['parent'] else None
        if visit and not visit['root_message']:return False
        if not job['message_id']:
            article='Обсуждение AI-нод' if job['thread']=='forum-topic' else ARTICLE_TITLES.get(job['thread'].removeprefix('article-'),job['thread'])
            label='Лид №'+str(visit['lead_id']) if visit else 'Гость без аналитики'
            text=label+'\n\nДействие: отправил комментарий\n\nМатериал: '+article+'\n\nКомментарий #'+cid[:8]+'\n\n'+job['text']
            if parent:text+='\n\nВ ответ на '+parent['author']+' (#'+parent['id'][:8]+'):\n'+('Исходный комментарий удалён' if parent['deleted'] else parent['text'][:1000])
            payload={'chat_id':self.chat,'text':text,'reply_markup':self.markup(cid),'link_preview_options':{'is_disabled':True}}
            if visit and str(visit['root_chat'])==str(self.chat):payload['reply_parameters']={'message_id':visit['root_message'],'allow_sending_without_reply':False}
            result=self.client.call('sendMessage',payload)
            if not result.get('ok'):
                if result.get('error_code')==400 and 'replied' in result.get('description','').lower() and visit:s.repair_thread(visit['id'])
                with s.lock,s.db:s.db.execute('UPDATE comment_jobs SET attempts=attempts+1,next_try=? WHERE comment_id=?',(time.time()+15,cid))
                logging.error('Comment notification deferred: code=%s',result.get('error_code'));return True
            message=result['result']['message_id']
            with s.lock,s.db:s.db.execute('UPDATE comment_jobs SET message_id=?,chat=? WHERE comment_id=?',(message,str(self.chat),cid))
        else:message=job['message_id']
        media=s.media_file(cid)
        if media and not job['media_sent']:
            ext={'image/png':'png','image/jpeg':'jpg','image/gif':'gif','image/webp':'webp','video/mp4':'mp4','video/webm':'webm','audio/mpeg':'mp3','audio/ogg':'ogg','audio/wav':'wav'}[media['mime']]
            result=self.client.call('sendDocument',{'chat_id':self.chat,'reply_parameters':{'message_id':message,'allow_sending_without_reply':True},'caption':'Медиа комментария #'+cid[:8]},('comment.'+ext,media['mime'],media['data']))
            if not result.get('ok'):
                with s.lock,s.db:s.db.execute('UPDATE comment_jobs SET next_try=? WHERE comment_id=?',(time.time()+30,cid))
                return True
        with s.lock,s.db:s.db.execute('UPDATE comment_jobs SET done=1,media_sent=1 WHERE comment_id=?',(cid,))
        logging.info('Comment notification delivered: comment=%s',cid[:8]);return True
    def callback(self,query):
        data=query.get('data','');message=query.get('message',{});chat=message.get('chat',{}).get('id');qid=query.get('id')
        if str(chat)!=str(self.chat):return
        if data.startswith(('author:','waiting:','answered:')):return self.author_callback(query)
        if data.startswith('gone:'):
            self.client.call('answerCallbackQuery',{'callback_query_id':qid,'text':'Комментарий уже удалён'});return
        parts=data.split(':')
        if len(parts)!=3 or parts[0]!='del' or not hmac.compare_digest(data,self.store.deletion_data(parts[1])):return
        cid=parts[1]
        with self.store.lock:job=self.store.db.execute('SELECT * FROM comment_jobs WHERE comment_id=?',(cid,)).fetchone()
        if not job or str(job['chat'])!=str(chat) or job['message_id']!=message.get('message_id'):return
        self.store.delete_comment(cid)
        result=self.client.call('editMessageReplyMarkup',{'chat_id':chat,'message_id':message['message_id'],'reply_markup':self.markup(cid,True)})
        if result.get('ok'):
            with self.store.lock,self.store.db:self.store.db.execute('UPDATE comment_jobs SET markup_done=1 WHERE comment_id=?',(cid,))
        self.client.call('answerCallbackQuery',{'callback_query_id':qid,'text':'Комментарий удалён с сайта' if result.get('ok') else 'Удалено с сайта; обновите Telegram'})
    def retry_deleted_buttons(self):
        with self.store.lock:job=self.store.db.execute('SELECT j.* FROM comment_jobs j JOIN comments c ON c.id=j.comment_id WHERE c.deleted IS NOT NULL AND j.message_id IS NOT NULL AND j.markup_done=0 AND j.next_try<=? LIMIT 1',(time.time(),)).fetchone()
        if not job:return
        result=self.client.call('editMessageReplyMarkup',{'chat_id':job['chat'],'message_id':job['message_id'],'reply_markup':self.markup(job['comment_id'],True)})
        description=str(result.get('description','')).lower()
        completed=result.get('ok') or ('message is not modified' in description) or ('message to edit not found' in description)
        with self.store.lock,self.store.db:
            if completed:self.store.db.execute('UPDATE comment_jobs SET markup_done=1 WHERE comment_id=?',(job['comment_id'],))
            else:self.store.db.execute('UPDATE comment_jobs SET next_try=? WHERE comment_id=?',(time.time()+30,job['comment_id']))
    def poll(self):
        with self.store.lock:row=self.store.db.execute("SELECT value FROM settings WHERE key='telegram_offset'").fetchone()
        offset=int(row['value']) if row else 0
        ready=False
        while not self.stop.is_set():
            result=self.client.call('getUpdates',{'offset':offset,'timeout':5,'allowed_updates':['callback_query','message']})
            if not result.get('ok'):
                logging.error('Telegram moderation polling unavailable: code=%s',result.get('error_code'));self.stop.wait(20);continue
            if not ready:logging.info('Telegram moderation polling ready');ready=True
            for update in result.get('result',[]):
                try:
                    self.store.accept_callback(update)
                except Exception:logging.error('Moderation callback failed; retry on next click')
                offset=update['update_id']+1
                with self.store.lock,self.store.db:self.store.db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',('telegram_offset',str(offset)))
    def marketing_once(self):
        if not self.marketing or str(self.marketing)==str(self.chat):return
        with self.store.lock:row=self.store.db.execute('SELECT * FROM marketing WHERE sent IS NULL AND next_try<=? ORDER BY rowid LIMIT 1',(time.time(),)).fetchone()
        if not row:return
        result=self.client.call('sendMessage',{'chat_id':self.marketing,'text':row['text'],'link_preview_options':{'is_disabled':True}})
        with self.store.lock,self.store.db:
            if result.get('ok'):self.store.db.execute('UPDATE marketing SET sent=? WHERE event_id=?',(result['result']['message_id'],row['event_id']))
            else:self.store.db.execute('UPDATE marketing SET next_try=? WHERE event_id=?',(time.time()+30,row['event_id']))
    def callback_once(self):
        with self.store.lock:job=self.store.db.execute('SELECT * FROM callback_jobs WHERE done=0 ORDER BY rowid LIMIT 1').fetchone()
        if not job:return
        payload = json.loads(job['payload'])
        if 'landing_message' in payload:
            self.landing_command(payload['landing_message'])
        elif payload.get('data', '').startswith('landing:'):
            self.landing_button(payload)
        else:
            self.callback(payload)
        with self.store.lock,self.store.db:self.store.db.execute('UPDATE callback_jobs SET done=1 WHERE id=?',(job['id'],))
    def run(self):
        if self.chat and self.client.token:
            result=self.client.call('setWebhook',{'url':public_backend_url()+'/telegram/callback','secret_token':self.store.hash_key('telegram-webhook'),'allowed_updates':['callback_query','message'],'drop_pending_updates':False})
            if result.get('ok'):logging.info('Telegram moderation webhook ready')
            else:
                logging.error('Telegram webhook unavailable; using polling fallback')
                threading.Thread(target=self.poll,daemon=True).start()
        while not self.stop.is_set():
            try:
                self.store.inactive_visits()
                if self.chat and self.client.token:self.callback_once();self.author_inbox_once();self.sync_author_buttons();self.notify_once();self.retry_deleted_buttons();self.marketing_once()
            except Exception:logging.error('Community worker retry scheduled')
            self.stop.wait(1)
