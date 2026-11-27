import base64,json,os,tempfile,threading,time,unittest,uuid
from server import Store,CONSENT_VERSION,message_text
from community import CommunityWorker,file_data

def uid():return str(uuid.uuid4())
class FakeClient:
 token='fake'
 def __init__(self):self.calls=[]
 def call(self,method,payload,file=None):self.calls.append((method,payload,file));return {'ok':True,'result':{'message_id':len(self.calls)+100}}
class CommunityTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.store=Store(os.path.join(self.tmp.name,'db'));self.actor=uid();self.thread='article-ai-nodes';self.visit=self.store.visit(dict(visitorKey=uid(),sessionKey=uid(),consent=CONSENT_VERSION,page='article',article='ai-nodes'),'203.0.113.1')
  root=self.store.next_event();self.store.sent(root,42,'-123')
 def tearDown(self):self.store.db.close();self.tmp.cleanup()
 def create(self,**kw):
  data=dict(operation='create',thread=self.thread,actorKey=self.actor,id=uid(),text='Мой публичный комментарий',token=self.visit['token']);data.update(kw);return self.store.community(data,'203.0.113.1')['id']
 def test_shared_comments_and_reply(self):
  parent=self.store.community(dict(operation='list',thread=self.thread),'')['comments'][0]
  cid=self.create(parent=parent['id']);rows=self.store.list_comments(self.thread)['comments'];row=next(r for r in rows if r['id']==cid)
  self.assertEqual(row['text'],'Мой публичный комментарий');self.assertEqual(row['parent'],parent['id']);self.assertNotIn('actor',row)
 def test_creation_retry_idempotent(self):
  cid=uid();self.create(id=cid);self.create(id=cid)
  self.assertEqual(self.store.db.execute('SELECT count(*) FROM comment_jobs WHERE comment_id=?',(cid,)).fetchone()[0],1)
 def test_guest_without_analytics(self):
  cid=self.create(token='');row=self.store.db.execute('SELECT visit_id FROM comments WHERE id=?',(cid,)).fetchone();self.assertIsNone(row['visit_id'])
  fake=FakeClient();worker=CommunityWorker(self.store,fake,'-123',threading.Event());worker.notify_once();self.assertNotIn('reply_parameters',fake.calls[0][1]);self.assertIn('Гость без аналитики',fake.calls[0][1]['text'])
 def test_notification_contains_reply_media_and_delete(self):
  parent=self.store.list_comments(self.thread)['comments'] if False else self.store.community(dict(operation='list',thread=self.thread),'')['comments']
  media={'type':'image/png','data':base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'test').decode()}
  cid=self.create(parent=parent[0]['id'],media=media);fake=FakeClient();worker=CommunityWorker(self.store,fake,'-123',threading.Event());worker.notify_once()
  self.assertEqual(fake.calls[0][0],'sendMessage');self.assertIn('Мой публичный комментарий',fake.calls[0][1]['text']);self.assertIn(parent[0]['text'],fake.calls[0][1]['text']);self.assertEqual(fake.calls[0][1]['reply_parameters']['message_id'],42)
  self.assertEqual(fake.calls[1][0],'sendDocument');self.assertEqual(fake.calls[1][2][2],b'\x89PNG\r\n\x1a\n'+b'test')
  markup=fake.calls[0][1]['reply_markup'];callback=markup['inline_keyboard'][0][0]['callback_data'];self.assertLessEqual(len(callback.encode()),64)
  worker.callback({'id':'q1','data':callback,'message':{'message_id':101,'chat':{'id':-123}}})
  row=next(r for r in self.store.list_comments(self.thread)['comments'] if r['id']==cid);self.assertTrue(row['deleted']);self.assertEqual(row['text'],'');self.assertIsNone(self.store.media_file(cid))
  edit=next(c for c in fake.calls if c[0]=='editMessageReplyMarkup');self.assertEqual(edit[1]['reply_markup']['inline_keyboard'][0][0]['text'],'Комментарий удалён')
 def test_unauthorized_callback_cannot_delete(self):
  cid=self.create();fake=FakeClient();worker=CommunityWorker(self.store,fake,'-123',threading.Event());worker.notify_once()
  worker.callback({'id':'q','data':self.store.deletion_data(cid),'message':{'message_id':101,'chat':{'id':-999}}})
  worker.callback({'id':'q','data':'del:'+cid+':forged','message':{'message_id':101,'chat':{'id':-123}}})
  self.assertFalse(next(r for r in self.store.list_comments(self.thread)['comments'] if r['id']==cid)['deleted'])
 def test_like_is_shared_idempotent_and_contextual(self):
  cid=self.create();data=dict(operation='react',thread=self.thread,actorKey=self.actor,id=cid,liked=True,token=self.visit['token'])
  self.assertEqual(self.store.community(data,'')['likes'],1);self.assertEqual(self.store.community(data,'')['likes'],1)
  actions=[r[0] for r in self.store.db.execute("SELECT action FROM events WHERE type='reaction'")];self.assertEqual(len(actions),1);self.assertIn(cid[:8],actions[0]);self.assertIn('Мой публичный комментарий',actions[0])
 def test_inactivity_is_inferred_once_and_external_exit_is_excluded(self):
  data=dict(token=self.visit['token'],page='article',article='ai-nodes',state='visible');self.store.presence_update(data)
  self.assertEqual(self.store.inactive_visits(time.time()+100),1);self.assertEqual(self.store.inactive_visits(time.time()+100),0)
  self.store.presence_update(dict(data,state='external'));self.assertEqual(self.store.inactive_visits(time.time()+200),0)
 def test_media_restrictions_and_ip_link(self):
  with self.assertRaises(ValueError):file_data({'type':'image/svg+xml','data':base64.b64encode(b'<svg/>').decode()})
  with self.assertRaises(ValueError):file_data({'type':'image/png','data':base64.b64encode(b'<script>bad</script>').decode()})
  text=message_text(self.store.db.execute("SELECT e.*,v.lead_id,v.ip FROM events e JOIN visits v ON v.id=e.visit_id WHERE e.type='visit'").fetchone());self.assertIn('href="https://ipinfo.io/203.0.113.1"',text)
 def test_webhook_queue_is_durable_and_deduplicated(self):
  cid=self.create();fake=FakeClient();worker=CommunityWorker(self.store,fake,'-123',threading.Event());worker.notify_once()
  update={'update_id':10,'callback_query':{'id':'query-unique','data':self.store.deletion_data(cid),'from':{'first_name':'PRIVATE_ADMIN_NAME'},'message':{'message_id':101,'text':'DO_NOT_COPY_WHOLE_TELEGRAM_MESSAGE','chat':{'id':-123}}}}
  self.store.accept_callback(update);self.store.accept_callback(update)
  row=self.store.db.execute('SELECT * FROM callback_jobs').fetchone();self.assertEqual(self.store.db.execute('SELECT count(*) FROM callback_jobs').fetchone()[0],1)
  self.assertNotIn('PRIVATE_ADMIN_NAME',row['payload']);self.assertNotIn('DO_NOT_COPY',row['payload'])
  worker.callback_once();self.assertTrue(next(r for r in self.store.list_comments(self.thread)['comments'] if r['id']==cid)['deleted']);self.assertEqual(self.store.db.execute('SELECT done FROM callback_jobs').fetchone()[0],1)
 def test_marketing_excludes_ip(self):
  text=self.store.db.execute('SELECT text FROM marketing LIMIT 1').fetchone()[0];self.assertIn('CryptoFork',text);self.assertNotIn('203.0.113.1',text)
if __name__=='__main__':unittest.main()
