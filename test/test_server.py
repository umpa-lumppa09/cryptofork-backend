import concurrent.futures,json,os,tempfile,threading,unittest,urllib.request,urllib.error,uuid
from server import Store, TelegramWorker, CollectorServer, CONSENT_VERSION, client_ip

def uid():return str(uuid.uuid4())
class Tests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.path=os.path.join(self.tmp.name,'db.sqlite3');self.store=Store(self.path)
  self.data=dict(visitorKey=uid(),sessionKey=uid(),consent=CONSENT_VERSION,page='article',article='ai-nodes')
 def tearDown(self):self.store.db.close();self.tmp.cleanup()
 def visit(self):return self.store.visit(self.data,'203.0.113.42')
 def batch(self,token,kind='expand'):return dict(token=token,events=[dict(id=uid(),type=kind,page='article',article='ai-nodes')])
 def test_consent(self):
  for choice in [None,False,'yes','old']:
   with self.assertRaises(ValueError):self.store.visit(dict(self.data,consent=choice),'203.0.113.42')
  self.assertEqual(self.store.db.execute('SELECT count(*) FROM leads').fetchone()[0],0)
 def test_repeat_browser_and_separate_visit(self):
  first=self.visit();self.assertEqual(first['token'],self.visit()['token'])
  second=self.store.visit(dict(self.data,sessionKey=uid()),'203.0.113.43');self.assertEqual(first['lead'],second['lead']);self.assertNotEqual(first['token'],second['token'])
  third=self.store.visit(dict(self.data,visitorKey=uid(),sessionKey=uid()),'203.0.113.43');self.assertNotEqual(first['lead'],third['lead'])
 def test_restart(self):
  first=self.visit();self.store.events(self.batch(first['token']));self.store.db.close();self.store=Store(self.path)
  self.assertEqual(first['lead'],self.visit()['lead']);self.assertEqual(self.store.verify(first['token'])['lead_id'],first['lead'])
  self.assertEqual(self.store.db.execute('SELECT count(*) FROM events').fetchone()[0],2)
 def test_concurrent_visits(self):
  with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:results=list(pool.map(lambda _:self.visit(),range(16)))
  self.assertEqual(len({r['token'] for r in results}),1);self.assertEqual(self.store.db.execute('SELECT count(*) FROM leads').fetchone()[0],1)
  self.assertEqual(self.store.db.execute('SELECT count(*) FROM events').fetchone()[0],1)
 def test_dedup_and_no_field_contents(self):
  batch=self.batch(self.visit()['token']);batch['events'][0].update(password='NEVER_STORE',text='NEVER_STORE')
  self.store.events(batch);self.store.events(batch)
  self.assertEqual(self.store.db.execute('SELECT count(*) FROM events').fetchone()[0],2)
  self.assertNotIn('NEVER_STORE',str(list(map(tuple,self.store.db.execute('SELECT * FROM events')))))
 def test_reject_forgery_and_unknown_event(self):
  token=self.visit()['token']
  with self.assertRaises(ValueError):self.store.events(self.batch(token+'a'))
  with self.assertRaises(ValueError):self.store.events(self.batch(token,'keystrokes'))
 def test_root_then_reply(self):
  self.store.events(self.batch(self.visit()['token']));messages=[]
  def sender(payload):messages.append(payload);return dict(ok=True,result=dict(message_id=len(messages)+100))
  worker=TelegramWorker(self.store,'fake','-123',sender=sender)
  self.assertTrue(worker.once());self.assertNotIn('reply_parameters',messages[0]);self.assertIn('НОВЫЙ ПОСЕТИТЕЛЬ',messages[0]['text']);self.assertIn('203.0.113.42',messages[0]['text'])
  self.assertTrue(worker.once());self.assertEqual(messages[1]['reply_parameters']['message_id'],101);self.assertFalse(messages[1]['reply_parameters']['allow_sending_without_reply']);self.assertFalse(worker.once())
 def test_retry_and_blocked_reply(self):
  self.store.events(self.batch(self.visit()['token']));worker=TelegramWorker(self.store,'fake','-123',sender=lambda _:dict(ok=False,error_code=429,parameters=dict(retry_after=9)))
  worker.once();self.assertIsNone(self.store.next_event());row=self.store.db.execute("SELECT attempts,last_error FROM events WHERE type='visit'").fetchone();self.assertEqual(tuple(row),(1,'429'))
 def test_revoke(self):
  token=self.visit()['token'];self.store.events(self.batch(token));self.store.revoke(token)
  self.assertEqual(self.store.db.execute('SELECT count(*) FROM events').fetchone()[0],0)
  self.assertEqual(self.store.db.execute('SELECT count(*) FROM leads').fetchone()[0],0)
  with self.assertRaises(ValueError):self.store.verify(token)
 def test_ip_trust(self):
  self.assertEqual(client_ip({'X-Real-IP':'8.8.8.8'},'127.0.0.1'),'127.0.0.1')
  self.assertEqual(client_ip({'X-Real-IP':'203.0.113.1','X-Forwarded-For':'192.0.2.1'},'127.0.0.1',True),'203.0.113.1')
  self.assertEqual(client_ip({'X-Real-IP':'invalid'},'127.0.0.1',True),'недоступен')

 def test_authenticated_proxy_ip(self):
  headers={'X-Real-IP':'198.51.100.7','X-CF-Visitor-IP':'203.0.113.8','X-CF-Proxy-Key':'correct-key'}
  self.assertEqual(client_ip(headers,'127.0.0.1',True,'correct-key'),'203.0.113.8')
  self.assertEqual(client_ip(headers,'127.0.0.1',True,'different-key'),'198.51.100.7')
  self.assertEqual(client_ip(headers,'127.0.0.1',True),'198.51.100.7')
 def test_missing_parent_recreates_root_then_replies(self):
  token=self.visit()['token'];self.store.events(self.batch(token))
  calls=[]
  def sender(payload):
   calls.append(payload)
   if len(calls)==2:return dict(ok=False,error_code=400,description='Bad Request: message to be replied not found')
   return dict(ok=True,result=dict(message_id=100+len(calls)))
  worker=TelegramWorker(self.store,'fake','-123',sender=sender)
  worker.once();worker.once()
  pending=self.store.next_event();self.assertEqual(pending['type'],'visit')
  worker.once();worker.once()
  self.assertNotIn('reply_parameters',calls[2]);self.assertEqual(calls[3]['reply_parameters']['message_id'],103)
  self.assertIsNone(self.store.next_event());self.assertEqual(self.store.verify(token)['lead_id'],1)
 def test_chat_change_recreates_root_in_new_chat(self):
  token=self.visit()['token'];self.store.events(self.batch(token))
  calls=[]
  def sender(payload):calls.append(payload);return dict(ok=True,result=dict(message_id=100+len(calls)))
  worker=TelegramWorker(self.store,'fake','-123',sender=sender);worker.once();worker.chat='-456'
  worker.once();self.assertEqual(len(calls),1)
  worker.once();worker.once();self.assertEqual(calls[1]['chat_id'],'-456');self.assertEqual(calls[2]['chat_id'],'-456');self.assertEqual(calls[2]['reply_parameters']['message_id'],102)
 def test_repair_does_not_hide_other_telegram_errors(self):
  token=self.visit()['token'];self.store.events(self.batch(token));messages=[]
  def sender(payload):
   messages.append(payload)
   return dict(ok=True,result=dict(message_id=100)) if len(messages)==1 else dict(ok=False,error_code=400,description='Bad Request: chat not found')
  worker=TelegramWorker(self.store,'fake','-123',sender=sender);worker.once();worker.once()
  self.assertIsNotNone(self.store.verify(token)['root_message']);self.assertIsNone(self.store.next_event())
 def test_repair_throttles_repeated_parent_deletion(self):
  token=self.visit()['token'];visit=self.store.verify(token)
  self.assertTrue(self.store.repair_thread(visit['id']));self.assertFalse(self.store.repair_thread(visit['id']))
 def test_http(self):
  server=CollectorServer(('127.0.0.1',0),self.store,['https://cryptofork.vercel.app']);threading.Thread(target=server.serve_forever,daemon=True).start();base='http://127.0.0.1:'+str(server.server_port)
  def request(path,data,origin='https://cryptofork.vercel.app'):
   req=urllib.request.Request(base+path,data=json.dumps(data).encode(),headers={'Origin':origin,'Content-Type':'application/json'},method='POST')
   try:
    with urllib.request.urlopen(req) as r:return r.status,json.load(r),dict(r.headers)
   except urllib.error.HTTPError as e:return e.code,json.load(e),dict(e.headers)
  try:
   with urllib.request.urlopen(base+'/health') as r:self.assertEqual(json.load(r),dict(ok=True,telegramConfigured=False))
   code,body,headers=request('/api/visit',self.data);self.assertEqual(code,200);self.assertEqual(headers['Access-Control-Allow-Origin'],'https://cryptofork.vercel.app')
   self.assertEqual(request('/api/visit',self.data,'https://evil.example')[0],403)
   self.assertEqual(request('/api/visit',dict(self.data,consent=False))[0],400)
   self.assertEqual(request('/api/events',self.batch(body['token']))[0],200)
   self.assertEqual(request('/api/revoke',dict(token=body['token']))[0],200)
  finally:server.shutdown();server.server_close()
 def test_new_article_and_legacy_unknown_event_do_not_stop_delivery(self):
  from server import page_label
  first=self.store.visit(dict(self.data,article='token2049-novex'),'203.0.113.42');messages=[]
  worker=TelegramWorker(self.store,'fake','-123',sender=lambda payload:(messages.append(payload) or {'ok':True,'result':{'message_id':123}}))
  self.assertTrue(worker.once());self.assertIn('TOKEN2049',messages[0]['text'])
  self.store.events(self.batch(first['token']))
  self.store.db.execute("UPDATE events SET article='future-article',page='future-page' WHERE type='expand'");self.store.db.commit()
  self.assertTrue(worker.once());self.assertIn('future-article',messages[-1]['text']);self.assertFalse(worker.once())
  self.assertIn('future-page',page_label('future-page',''))
 def test_worker_recovers_from_unexpected_iteration_failure(self):
  class Stop:
   def __init__(self):self.done=False
   def is_set(self):return self.done
   def wait(self,seconds):
    if seconds!=5:self.done=True
  stop=Stop();worker=TelegramWorker(self.store,'fake','chat',stop=stop);calls=[]
  def once():
   calls.append(1)
   if len(calls)==1:raise KeyError('example')
   return False
  worker.once=once;worker.run();self.assertEqual(len(calls),2)

if __name__=='__main__':unittest.main()
