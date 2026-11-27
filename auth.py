"""First-party accounts and VK ID/Mail.ru OAuth with PKCE and browser-bound state."""
import logging
import base64,hashlib,hmac,json,os,re,secrets,sqlite3,threading,time,urllib.request,urllib.error,uuid
from http.cookies import SimpleCookie
from urllib.parse import urlencode,urlsplit,parse_qs

from runtime_config import site_origin
ORIGIN=site_origin(required=False)
CALLBACK=ORIGIN+'/api/auth/callback'
SESSION_COOKIE='__Host-cf_session'
OAUTH_COOKIE='__Host-cf_oauth'
CRYPTO_GUARD=threading.BoundedSemaphore(4)

def digest(value):return hashlib.sha256(value.encode()).hexdigest()
def cookie_value(headers,name):
    try:
        c=SimpleCookie();c.load(headers.get('Cookie',''));return c[name].value if name in c else ''
    except Exception:return ''
def set_cookie(name,value,max_age=None):
    result=f'{name}={value}; Path=/; Secure; HttpOnly; SameSite=Lax'
    return result+(f'; Max-Age={int(max_age)}' if max_age is not None else '')
def email_value(value):
    if not isinstance(value,str):raise AuthError(400,'invalid_email')
    value=value.strip().lower()
    if len(value)>254 or not re.fullmatch(r'[^\s@\x00-\x1f]+@[^\s@\x00-\x1f]+\.[^\s@\x00-\x1f]+',value):raise AuthError(400,'invalid_email')
    return value

def password_hash(password):
    if not isinstance(password,str) or not 8<=len(password)<=128:raise AuthError(400,'password_length')
    salt=secrets.token_bytes(16)
    with CRYPTO_GUARD:key=hashlib.scrypt(password.encode(),salt=salt,n=32768,r=8,p=1,maxmem=128*1024*1024)
    return 'scrypt$'+salt.hex()+'$'+key.hex()
def password_valid(password,encoded):
    if not isinstance(password,str) or len(password)>128:return False
    try:
        _,salt,key=encoded.split('$')
        with CRYPTO_GUARD:actual=hashlib.scrypt(password.encode(),salt=bytes.fromhex(salt),n=32768,r=8,p=1,maxmem=128*1024*1024)
        return hmac.compare_digest(actual,bytes.fromhex(key))
    except (ValueError,TypeError):return False

class AuthError(Exception):
    def __init__(self,status,code):self.status,self.code=status,code;super().__init__(code)

class AuthService:
    def __init__(self,store,config=None,fetch_form=None):
        self.store=store;self.config=dict(os.environ if config is None else config);self.fetch_form=fetch_form or self.remote_form
        self.dummy=password_hash(secrets.token_urlsafe(32))
        with store.lock,store.db:
            store.db.executescript('''
            CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,email TEXT COLLATE NOCASE UNIQUE,contact_email TEXT,password_hash TEXT,display_name TEXT NOT NULL,created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS auth_sessions(token_hash TEXT PRIMARY KEY,user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,created REAL NOT NULL,expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS oauth_identities(provider TEXT NOT NULL,subject TEXT NOT NULL,user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,PRIMARY KEY(provider,subject));
            CREATE TABLE IF NOT EXISTS oauth_states(state_hash TEXT PRIMARY KEY,binding_hash TEXT NOT NULL,verifier TEXT NOT NULL,provider TEXT NOT NULL,expires REAL NOT NULL,link_user TEXT);
            CREATE TABLE IF NOT EXISTS auth_attempts(ip_key TEXT NOT NULL,email_key TEXT NOT NULL,created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS password_resets(token_hash TEXT PRIMARY KEY,user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,expires REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS auth_attempt_time ON auth_attempts(created);
            ''')
        with store.lock,store.db:
            if "avatar" not in [r[1] for r in store.db.execute("PRAGMA table_info(users)")]:store.db.execute("ALTER TABLE users ADD COLUMN avatar TEXT")
    def providers(self):
        ready=bool(re.fullmatch(r'[0-9]+',self.config.get('VK_CLIENT_ID','').strip()))
        return {'vk':ready,'mailru':ready,'email':True,'recovery':bool(self.config.get('SMTP_HOST') and self.config.get('SMTP_FROM'))}
    def rate_limit(self,ip,email=''):
        now=time.time();ip_key=self.store.hash_key('auth-ip:'+ip);email_key=self.store.hash_key('auth-email:'+email) if email else ''
        with self.store.lock,self.store.db:
            self.store.db.execute('DELETE FROM auth_attempts WHERE created<?',(now-600,))
            n=self.store.db.execute('SELECT count(*) FROM auth_attempts WHERE ip_key=? OR (email_key=? AND email_key!=?)',(ip_key,email_key,'')).fetchone()[0]
            if n>=20:raise AuthError(429,'too_many_attempts')
            self.store.db.execute('INSERT INTO auth_attempts VALUES(?,?,?)',(ip_key,email_key,now))
    def user(self,uid):
        with self.store.lock:
            row=self.store.db.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
            if not row:return None
            providers=[r[0] for r in self.store.db.execute('SELECT provider FROM oauth_identities WHERE user_id=?',(uid,))]
        return {'id':row['id'],'email':row['email'] or row['contact_email'],'displayName':row['display_name'],'passwordEnabled':bool(row['password_hash']),'providers':providers,'emailVerified':False,'avatar':row['avatar'] or ''}
    def session(self,raw):
        if not isinstance(raw,str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}',raw):return None
        with self.store.lock:
            row=self.store.db.execute('SELECT * FROM auth_sessions WHERE token_hash=? AND expires>?',(digest(raw),time.time())).fetchone()
        return row
    def new_session(self,uid,remember=False):
        raw=secrets.token_urlsafe(32);ttl=30*86400 if remember else 86400;now=time.time()
        with self.store.lock,self.store.db:
            self.store.db.execute('DELETE FROM auth_sessions WHERE expires<?',(now,))
            self.store.db.execute('INSERT INTO auth_sessions VALUES(?,?,?,?)',(digest(raw),uid,now,now+ttl))
        return raw,set_cookie(SESSION_COOKIE,raw,ttl if remember else None)
    def current(self,raw):
        session=self.session(raw)
        return self.user(session['user_id']) if session else None
    def csrf(self,raw):return self.store.hash_key('account-csrf:'+digest(raw))
    def register(self,data,ip):
        email=email_value(data.get('email'));self.rate_limit(ip,email)
        encoded=password_hash(data.get('password'))
        uid=str(uuid.uuid4());name=email.split('@')[0][:40]
        try:
            with self.store.lock,self.store.db:self.store.db.execute('INSERT INTO users(id,email,password_hash,display_name,created) VALUES(?,?,?,?,?)',(uid,email,encoded,name,time.time()))
        except sqlite3.IntegrityError:raise AuthError(409,'email_in_use')
        raw,cookie=self.new_session(uid,bool(data.get('remember')))
        return {'user':self.user(uid),'csrf':self.csrf(raw)},[cookie]
    def login(self,data,ip):
        email=email_value(data.get('email'));self.rate_limit(ip,email)
        with self.store.lock:row=self.store.db.execute('SELECT * FROM users WHERE email=?',(email,)).fetchone()
        valid=password_valid(data.get('password'),row['password_hash'] if row and row['password_hash'] else self.dummy)
        if not row or not valid:raise AuthError(401,'invalid_credentials')
        raw,cookie=self.new_session(row['id'],bool(data.get('remember')))
        return {'user':self.user(row['id']),'csrf':self.csrf(raw)},[cookie]
    def logout(self,raw):
        with self.store.lock,self.store.db:self.store.db.execute('DELETE FROM auth_sessions WHERE token_hash=?',(digest(raw),))
        return {'ok':True},[set_cookie(SESSION_COOKIE,'',0)]
    def change_password(self,data,raw,ip):
        self.rate_limit(ip);session=self.session(raw)
        if not session:raise AuthError(401,'login_required')
        if not hmac.compare_digest(str(data.get('csrf','')),self.csrf(raw)):raise AuthError(403,'csrf_failed')
        with self.store.lock:row=self.store.db.execute('SELECT * FROM users WHERE id=?',(session['user_id'],)).fetchone()
        if not row['password_hash'] or not password_valid(data.get('currentPassword'),row['password_hash']):raise AuthError(401,'invalid_credentials')
        encoded=password_hash(data.get('newPassword'))
        with self.store.lock,self.store.db:
            self.store.db.execute('UPDATE users SET password_hash=? WHERE id=?',(encoded,row['id']))
            self.store.db.execute('DELETE FROM auth_sessions WHERE user_id=?',(row['id'],))
        new_raw,cookie=self.new_session(row['id'],True)
        return {'ok':True,'csrf':self.csrf(new_raw)},[cookie]
    def profile(self,data,raw,ip):
        self.rate_limit(ip);session=self.session(raw)
        if not session:raise AuthError(401,'login_required')
        if not hmac.compare_digest(str(data.get('csrf','')),self.csrf(raw)):raise AuthError(403,'csrf_failed')
        name=data.get('displayName');avatar=data.get('avatar')
        if name is not None:
            if not isinstance(name,str) or not 2<=len(name.strip())<=32 or any(ord(c)<32 or ord(c)==127 for c in name):raise AuthError(400,'invalid_nickname')
            name=name.strip()
        if avatar is not None:
            if not isinstance(avatar,str) or len(avatar)>180000:raise AuthError(400,'invalid_avatar')
            if avatar:
                match=re.fullmatch(r'data:image/(webp|png|jpeg);base64,([A-Za-z0-9+/=]+)',avatar)
                if not match:raise AuthError(400,'invalid_avatar')
                try:binary=base64.b64decode(match[2],validate=True)
                except Exception:raise AuthError(400,'invalid_avatar')
                kind=match[1]
                valid=(kind=='webp' and binary[:4]==b'RIFF' and binary[8:12]==b'WEBP') or (kind=='png' and binary[:8]==b'\x89PNG\r\n\x1a\n') or (kind=='jpeg' and binary[:3]==b'\xff\xd8\xff')
                if not valid:raise AuthError(400,'invalid_avatar')
        with self.store.lock,self.store.db:
            if name is not None:self.store.db.execute('UPDATE users SET display_name=? WHERE id=?',(name,session['user_id']))
            if avatar is not None:self.store.db.execute('UPDATE users SET avatar=? WHERE id=?',(avatar,session['user_id']))
        return {'user':self.user(session['user_id'])},[]
    def oauth_start(self,data,raw,ip):
        self.rate_limit(ip);provider=data.get('provider')
        if provider not in ('vk','mailru'):raise AuthError(400,'invalid_provider')
        if not self.providers()[provider]:raise AuthError(503,'provider_not_configured')
        link_user=None
        if data.get('link'):
            session=self.session(raw)
            if not session:raise AuthError(401,'login_required')
            if not hmac.compare_digest(str(data.get('csrf','')),self.csrf(raw)):raise AuthError(403,'csrf_failed')
            link_user=session['user_id']
        state=secrets.token_urlsafe(32);binding=secrets.token_urlsafe(32);verifier=secrets.token_urlsafe(48)
        challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        with self.store.lock,self.store.db:
            self.store.db.execute('DELETE FROM oauth_states WHERE expires<?',(time.time(),))
            self.store.db.execute('INSERT INTO oauth_states VALUES(?,?,?,?,?,?)',(digest(state),digest(binding),verifier,provider,time.time()+600,link_user))
        params={'client_id':self.config['VK_CLIENT_ID'].strip(),'redirect_uri':CALLBACK,'response_type':'code','scope':'email','state':state,'code_challenge':challenge,'code_challenge_method':'s256','provider':'mail_ru' if provider=='mailru' else 'vkid','prompt':'login','scheme':'dark'}
        return {'url':'https://id.vk.ru/authorize?'+urlencode(params)},[set_cookie(OAUTH_COOKIE,binding,600)]
    def remote_form(self,url,payload):
        req=urllib.request.Request(url,data=urlencode(payload).encode(),headers={'Content-Type':'application/x-www-form-urlencoded','Accept':'application/json'})
        try:
            with urllib.request.urlopen(req,timeout=8) as response:result=json.load(response)
        except urllib.error.HTTPError as error:
            # Never log request values, tokens, provider descriptions or response bodies.
            logging.warning('OAuth HTTP failure: endpoint=%s status=%s',urlsplit(url).path,error.code)
            raise AuthError(502,'provider_unavailable')
        except Exception as error:
            logging.warning('OAuth transport failure: endpoint=%s kind=%s',urlsplit(url).path,type(error).__name__)
            raise AuthError(502,'provider_unavailable')
        if not isinstance(result,dict) or result.get('error'):
            logging.warning('OAuth rejected: endpoint=%s',urlsplit(url).path)
            raise AuthError(401,'provider_rejected')
        return result
    def oauth_callback(self,query,binding,raw):
        state=query.get('state','')
        if not isinstance(state,str) or not 20<=len(state)<=256:raise AuthError(400,'oauth_state_invalid')
        with self.store.lock,self.store.db:
            row=self.store.db.execute('SELECT * FROM oauth_states WHERE state_hash=?',(digest(state),)).fetchone()
            if not row or row['expires']<time.time() or not binding or not hmac.compare_digest(row['binding_hash'],digest(binding)):raise AuthError(400,'oauth_state_invalid')
            self.store.db.execute('DELETE FROM oauth_states WHERE state_hash=?',(digest(state),))
        if query.get('error'):raise AuthError(400,'oauth_cancelled')
        code=query.get('code','');device=query.get('device_id','')
        if not isinstance(code,str) or not code or len(code)>4096 or not isinstance(device,str) or not device or len(device)>512:raise AuthError(400,'oauth_code_invalid')
        payload={'grant_type':'authorization_code','client_id':self.config.get('VK_CLIENT_ID','').strip(),'redirect_uri':CALLBACK,'code_verifier':row['verifier'],'code':code,'device_id':device,'state':state}
        tokens=self.fetch_form('https://id.vk.ru/oauth2/auth',payload)
        if not isinstance(tokens.get('access_token'),str) or not hmac.compare_digest(str(tokens.get('state','')),state):raise AuthError(401,'provider_rejected')
        info=self.fetch_form('https://id.vk.ru/oauth2/user_info',{'client_id':payload['client_id'],'access_token':tokens['access_token']}).get('user',{})
        subject=str(info.get('user_id',''))
        if not re.fullmatch(r'[0-9]{1,30}',subject):raise AuthError(401,'provider_rejected')
        token_subject=str(tokens.get('user_id',''))
        if token_subject and token_subject!=subject:raise AuthError(401,'provider_rejected')
        contact=None
        if info.get('email'):
            try:contact=email_value(info['email'])
            except AuthError:pass
        name=(' '.join(str(info.get(k,'')) for k in ('first_name','last_name'))).strip()[:80] or 'Пользователь CryptoFork'
        current=self.session(raw)
        if row['link_user'] and (not current or current['user_id']!=row['link_user']):raise AuthError(401,'login_required')
        with self.store.lock,self.store.db:
            identity=self.store.db.execute("SELECT user_id FROM oauth_identities WHERE provider='vkid' AND subject=?",(subject,)).fetchone()
            if row['link_user']:
                uid=row['link_user']
                if identity and identity['user_id']!=uid:raise AuthError(409,'provider_already_linked')
            elif identity:uid=identity['user_id']
            else:
                uid=str(uuid.uuid4());self.store.db.execute('INSERT INTO users(id,contact_email,display_name,created) VALUES(?,?,?,?)',(uid,contact,name,time.time()))
            self.store.db.execute("INSERT OR IGNORE INTO oauth_identities VALUES('vkid',?,?)",(subject,uid))
        new_raw,cookie=self.new_session(uid,True)
        # Provider access/refresh tokens are deliberately not retained or exposed.
        return {'user':self.user(uid),'csrf':self.csrf(new_raw)},[cookie,set_cookie(OAUTH_COOKIE,'',0)]
    def forgot(self,data,ip):
        email=email_value(data.get('email'));self.rate_limit(ip,email)
        if not self.providers()['recovery']:raise AuthError(503,'email_delivery_not_configured')
        with self.store.lock:row=self.store.db.execute('SELECT id,password_hash FROM users WHERE email=?',(email,)).fetchone()
        if row and row['password_hash']:
            token=secrets.token_urlsafe(32)
            with self.store.lock,self.store.db:
                self.store.db.execute('DELETE FROM password_resets WHERE user_id=?',(row['id'],))
                self.store.db.execute('INSERT INTO password_resets VALUES(?,?,?)',(digest(token),row['id'],time.time()+1800))
            self.send_reset_email(email,ORIGIN+'/forgot-password.html?token='+token)
        return {'ok':True,'message':'Если аккаунт существует, письмо с инструкцией отправлено.'},[]
    def send_reset_email(self,email,url):
        import smtplib,ssl
        from email.message import EmailMessage
        msg=EmailMessage();msg['Subject']='Восстановление пароля CryptoFork';msg['From']=self.config['SMTP_FROM'];msg['To']=email
        msg.set_content('Для смены пароля откройте ссылку в течение 30 минут:\n'+url+'\nЕсли запрос сделали не вы, проигнорируйте письмо.')
        try:
            host=self.config['SMTP_HOST'];port=int(self.config.get('SMTP_PORT','465'))
            if port==465:connection=smtplib.SMTP_SSL(host,port,timeout=10,context=ssl.create_default_context())
            else:
                connection=smtplib.SMTP(host,port,timeout=10);connection.starttls(context=ssl.create_default_context())
            with connection:
                if self.config.get('SMTP_USER'):connection.login(self.config['SMTP_USER'],self.config.get('SMTP_PASSWORD',''))
                connection.send_message(msg)
        except Exception:raise AuthError(503,'email_delivery_failed')
    def reset(self,data,ip):
        self.rate_limit(ip);token=data.get('token','')
        if not isinstance(token,str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}',token):raise AuthError(400,'reset_invalid')
        encoded=password_hash(data.get('password'))
        with self.store.lock,self.store.db:
            row=self.store.db.execute('SELECT * FROM password_resets WHERE token_hash=? AND expires>?',(digest(token),time.time())).fetchone()
            if not row:raise AuthError(400,'reset_invalid')
            self.store.db.execute('UPDATE users SET password_hash=? WHERE id=?',(encoded,row['user_id']))
            self.store.db.execute('DELETE FROM password_resets WHERE user_id=?',(row['user_id'],))
            self.store.db.execute('DELETE FROM auth_sessions WHERE user_id=?',(row['user_id'],))
        return {'ok':True},[set_cookie(SESSION_COOKIE,'',0)]
    def handle(self,handler,action,query,ip):
        raw=cookie_value(handler.headers,SESSION_COOKIE)
        def respond(status,value,cookies=None,location=None):
            data=json.dumps(value,ensure_ascii=False).encode();handler.send_response(status)
            handler.send_header('Content-Type','application/json; charset=utf-8');handler.send_header('Cache-Control','no-store');handler.send_header('Referrer-Policy','no-referrer');handler.send_header('X-Content-Type-Options','nosniff');handler.send_header('Content-Length',str(len(data)))
            for cookie in cookies or []:handler.send_header('Set-Cookie',cookie)
            if location:handler.send_header('Location',location)
            handler.end_headers();handler.wfile.write(data)
        try:
            if handler.command=='GET':
                if action=='providers':return respond(200,self.providers())
                if action=='me':
                    user=self.current(raw);return respond(200,{'user':user,'csrf':self.csrf(raw) if user else ''})
                if action=='callback':
                    result,cookies=self.oauth_callback(query,cookie_value(handler.headers,OAUTH_COOKIE),raw)
                    return respond(303,{'ok':True},cookies,'/account.html')
                raise AuthError(404,'not_found')
            if handler.command!='POST':raise AuthError(405,'method_not_allowed')
            size=int(handler.headers.get('Content-Length','0'))
            if not 0<size<=200000:raise AuthError(413,'body_limit')
            handler.connection.settimeout(10);data=json.loads(handler.rfile.read(size))
            if not isinstance(data,dict):raise AuthError(400,'invalid_request')
            operations={'profile':lambda:self.profile(data,raw,ip),'register':lambda:self.register(data,ip),'login':lambda:self.login(data,ip),'logout':lambda:self.logout(raw),'start':lambda:self.oauth_start(data,raw,ip),'complete':lambda:self.oauth_callback(data,cookie_value(handler.headers,OAUTH_COOKIE),raw),'change-password':lambda:self.change_password(data,raw,ip),'forgot':lambda:self.forgot(data,ip),'reset':lambda:self.reset(data,ip)}
            if action not in operations:raise AuthError(404,'not_found')
            result,cookies=operations[action]();respond(200,result,cookies)
        except AuthError as error:
            if action=='callback':return respond(303,{'ok':False},[set_cookie(OAUTH_COOKIE,'',0)],'/login.html?auth_error='+error.code)
            respond(error.status,{'error':error.code})
        except (ValueError,TypeError,KeyError):respond(400,{'error':'invalid_request'})
        except Exception:respond(503,{'error':'auth_unavailable'})
