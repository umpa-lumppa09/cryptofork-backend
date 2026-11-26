import tempfile,unittest,os
from urllib.parse import urlsplit,parse_qs
from http.cookies import SimpleCookie
from server import Store
from auth import AuthService,AuthError,SESSION_COOKIE,OAUTH_COOKIE,digest

def token(cookies,name=SESSION_COOKIE):
 c=SimpleCookie();c.load(cookies[0]);return c[name].value
class AuthTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.store=Store(os.path.join(self.tmp.name,'db'));self.auth=AuthService(self.store,{'VK_CLIENT_ID':'123'})
 def tearDown(self):self.store.db.close();self.tmp.cleanup()
 def register(self):return self.auth.register({'email':' Test@example.test ','password':'test-password-123'},'test-ip')
 def test_register_login_logout(self):
  result,cookies=self.register();raw=token(cookies);self.assertEqual(result['user']['email'],'test@example.test');self.assertEqual(self.auth.current(raw),result['user']);self.assertIn('HttpOnly',cookies[0]);self.assertIn('Secure',cookies[0]);self.assertNotIn('test-password-123',str(list(map(tuple,self.store.db.execute('SELECT * FROM users')))))
  with self.assertRaises(AuthError):self.auth.login({'email':'test@example.test','password':'wrong'},'test-ip')
  logged,c=self.auth.login({'email':'test@example.test','password':'test-password-123','remember':True},'test-ip');self.assertEqual(logged['user']['id'],result['user']['id']);self.assertIn('Max-Age=2592000',c[0]);self.auth.logout(raw);self.assertIsNone(self.auth.current(raw))
 def test_duplicate_and_change(self):
  result,cookies=self.register();raw=token(cookies)
  with self.assertRaises(AuthError):self.register()
  with self.assertRaises(AuthError):self.auth.change_password({'currentPassword':'test-password-123','newPassword':'another-password'},raw,'ip')
  self.auth.change_password({'csrf':result['csrf'],'currentPassword':'test-password-123','newPassword':'another-password'},raw,'ip');self.assertIsNone(self.auth.current(raw))
  self.auth.login({'email':'test@example.test','password':'another-password'},'ip')
 def test_oauth_pkce_browser_binding_and_no_email_autolink(self):
  local,_=self.register();start,cookies=self.auth.oauth_start({'provider':'mailru'},'','ip');q={k:v[0] for k,v in parse_qs(urlsplit(start['url']).query).items()};self.assertEqual(q['provider'],'mail_ru');self.assertIn('code_challenge',q)
  query={'state':q['state'],'code':'test','device_id':'device'}
  with self.assertRaises(AuthError):self.auth.oauth_callback(query,'wrong','')
  calls=[]
  def fetch(url,data):
   calls.append(data)
   return {'access_token':'private','state':q['state'],'user_id':42} if url.endswith('/auth') else {'user':{'user_id':42,'email':'test@example.test','first_name':'Tester'}}
  self.auth.fetch_form=fetch;result,_=self.auth.oauth_callback(query,token(cookies,OAUTH_COOKIE),'');self.assertNotEqual(result['user']['id'],local['user']['id']);self.assertIn('code_verifier',calls[0]);self.assertNotIn('private',str(list(map(tuple,self.store.db.execute('SELECT * FROM users')))))
  with self.assertRaises(AuthError):self.auth.oauth_callback(query,token(cookies,OAUTH_COOKIE),'')
 def test_missing_provider_and_reset(self):
  self.auth.config={}
  with self.assertRaises(AuthError):self.auth.oauth_start({'provider':'vk'},'','ip')
  result,cookies=self.register();raw=token(cookies);self.auth.config={'SMTP_HOST':'test','SMTP_FROM':'test@example.test'};links=[];self.auth.send_reset_email=lambda email,url:links.append(url);self.auth.forgot({'email':'test@example.test'},'ip');reset=parse_qs(urlsplit(links[0]).query)['token'][0];self.auth.reset({'token':reset,'password':'new-password-123'},'ip');self.assertIsNone(self.auth.current(raw))
  with self.assertRaises(AuthError):self.auth.reset({'token':reset,'password':'new-password-123'},'ip')
 def test_profile_persistence_and_validation(self):
  import base64
  result,cookies=self.register();raw=token(cookies)
  with self.assertRaises(AuthError):self.auth.profile({'displayName':'New nickname'},raw,'ip')
  with self.assertRaises(AuthError):self.auth.profile({'displayName':'x','csrf':result['csrf']},raw,'ip')
  with self.assertRaises(AuthError):self.auth.profile({'avatar':'data:image/svg+xml;base64,AAAA','csrf':result['csrf']},raw,'ip')
  avatar='data:image/webp;base64,'+base64.b64encode(b'RIFF'+b'\x00'*4+b'WEBPtest').decode()
  self.auth.profile({'displayName':'My.nickname','avatar':avatar,'csrf':result['csrf']},raw,'ip')
  self.assertEqual(self.auth.current(raw)['displayName'],'My.nickname');self.assertEqual(self.auth.current(raw)['avatar'],avatar)
  self.store.db.close();self.store=Store(os.path.join(self.tmp.name,'db'));self.auth=AuthService(self.store,{})
  self.assertEqual(self.auth.current(raw)['displayName'],'My.nickname');self.assertEqual(self.auth.current(raw)['avatar'],avatar)
 def test_comments_follow_current_profile_including_old_replies(self):
  import uuid
  result,cookies=self.register();raw=token(cookies);cid=str(uuid.uuid4());thread='article-ai-nodes'
  self.store.community({'operation':'create','thread':thread,'id':cid,'text':'Published before avatar upload'},'ip',result['user'])
  self.auth.profile({'displayName':'Updated nickname','avatar':'data:image/webp;base64,UklGRgAAAABXRUJQdGVzdA==','csrf':result['csrf']},raw,'ip')
  row=next(r for r in self.store.list_comments(thread)['comments'] if r['id']==cid)
  self.assertEqual(row['author'],'Updated nickname');self.assertEqual(row['avatar'],self.auth.current(raw)['avatar'])
  seeds=[r for r in self.store.list_comments(thread)['comments'] if r['id']!=cid];self.assertEqual(seeds[0]['avatar'],'purple')
 def test_comment_without_profile_photo_returns_initial_fallback(self):
  import uuid
  result,cookies=self.register();cid=str(uuid.uuid4());thread='article-token2049-novex'
  self.store.community({'operation':'create','thread':thread,'id':cid,'text':'No photo'},'ip',result['user'])
  row=next(r for r in self.store.list_comments(thread)['comments'] if r['id']==cid)
  self.assertEqual(row['avatar'],'');self.assertEqual(row['author'],result['user']['displayName'])

class OneTapCompletionTests(AuthTests):
 def test_onetap_complete_creates_session_and_rejects_replay(self):
  import io,json
  from types import SimpleNamespace
  start,cookies=self.auth.oauth_start({'provider':'vk'},'','ip')
  q=parse_qs(urlsplit(start['url']).query)
  self.auth.fetch_form=lambda url,data: {'access_token':'not-exposed','state':q['state'][0],'user_id':88} if url.endswith('/auth') else {'user':{'user_id':88,'first_name':'Mail','last_name':'User'}}
  payload={'state':q['state'][0],'code':'test-code','device_id':'test-device'}
  def call(cookie):
   body=json.dumps(payload).encode();headers=[]
   h=SimpleNamespace(command='POST',headers={'Cookie':cookie,'Content-Length':str(len(body))},rfile=io.BytesIO(body),wfile=io.BytesIO(),connection=SimpleNamespace(settimeout=lambda n:None),send_header=lambda k,v:headers.append((k,v)),end_headers=lambda:None)
   h.send_response=lambda n:setattr(h,'status',n)
   self.auth.handle(h,'complete',{},'ip')
   return h.status,json.loads(h.wfile.getvalue()),headers
  status,result,headers=call(OAUTH_COOKIE+'='+token(cookies,OAUTH_COOKIE))
  self.assertEqual(status,200);self.assertEqual(result['user']['displayName'],'Mail User')
  self.assertNotIn('not-exposed',str(result));self.assertTrue(any(k=='Set-Cookie' and SESSION_COOKIE+'=' in v for k,v in headers))
  self.assertEqual(call(OAUTH_COOKIE+'='+token(cookies,OAUTH_COOKIE))[0],400)
