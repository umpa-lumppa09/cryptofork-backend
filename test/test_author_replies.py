import tempfile,os,unittest,threading,uuid,io
from unittest.mock import patch
from server import Store
from community import CommunityWorker
class Client:
 token='fake'
 def __init__(self):self.calls=[]
 def call(self,method,payload,file=None):
  self.calls.append((method,payload));return {'ok':True,'result':{'message_id':800,'file_path':'photos/test.jpg'}}
class AuthorTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.s=Store(os.path.join(self.tmp.name,'db'));self.c=Client();self.w=CommunityWorker(self.s,self.c,'-123',threading.Event());self.cid=str(uuid.uuid4())
  self.s.community({'operation':'create','thread':'article-token2049-novex','id':self.cid,'actorKey':str(uuid.uuid4()),'text':'Question'},'ip')
  self.s.db.execute('UPDATE comment_jobs SET message_id=700,chat=?,done=1',('-123',));self.s.db.commit()
 def tearDown(self):self.s.db.close();self.tmp.cleanup()
 def click(self,user=42):self.w.callback({'id':'click','data':self.w.reply_data(self.cid),'from':{'id':user},'message':{'message_id':700,'chat':{'id':-123}}})
 def message(self,**values):return {'chat':{'id':-123},'from':{'id':42},'reply_to_message':{'message_id':800},**values}
 def test_text_reply_identity_and_duplicate_protection(self):
  self.click();self.assertIn('Ожидается ответ',str(self.w.markup(self.cid)));self.w.author_message(self.message(text='Answer'))
  rows=self.s.list_comments('article-token2049-novex')['comments'];reply=next(r for r in rows if r['parent']==self.cid);self.assertEqual(reply['text'],'Answer');self.assertEqual(reply['author'],'Тимур Морданов');self.assertEqual(reply['avatar'],'timur-mordanov');self.assertTrue(reply['isAuthor']);self.assertIn('Ответ отправлен',str(self.w.markup(self.cid)))
  self.w.author_message(self.message(text='Duplicate'));self.click();self.assertEqual(len(self.s.list_comments('article-token2049-novex')['comments']),2)
 def test_wrong_sender_and_caption_with_photo(self):
  self.click();self.w.author_message({'chat':{'id':-123},'from':{'id':999},'text':'Other sender'});self.assertEqual(len(self.s.list_comments('article-token2049-novex')['comments']),1)
  with patch('urllib.request.urlopen',return_value=io.BytesIO(b'\xff\xd8\xfffake-jpeg')):self.w.author_message(self.message(caption='Photo caption',photo=[{'file_id':'photo','file_size':20}]))
  row=next(r for r in self.s.list_comments('article-token2049-novex')['comments'] if r['parent']);self.assertEqual(row['text'],'Photo caption');self.assertEqual(row['media']['type'],'image/jpeg')
 def test_webhook_queues_only_pending_sender_and_cancel(self):
  self.s.accept_callback({'update_id':1,'message':self.message(text='Ignore')});self.assertEqual(self.s.db.execute('SELECT count(*) FROM author_inbox').fetchone()[0],0)
  self.click();self.s.accept_callback({'update_id':2,'message':self.message(text='/cancel')});self.w.author_inbox_once();self.assertIn('Ответ от автора',str(self.w.markup(self.cid)));self.assertEqual(self.s.db.execute('SELECT payload FROM author_inbox').fetchone()[0],'{}')
