import unittest,tempfile,os
from server import Store,ARTICLES,page_label,CONSENT_VERSION
from publication_catalog import PUBLICATION_TITLES
class PublicationTests(unittest.TestCase):
 def test_catalog_events_and_empty_comments(self):
  import uuid
  with tempfile.TemporaryDirectory() as d:
   s=Store(os.path.join(d,'db'))
   self.assertEqual(len(PUBLICATION_TITLES),20)
   for slug,title in PUBLICATION_TITLES.items():
    self.assertEqual(ARTICLES[slug],title);self.assertIn(title,page_label('article',slug))
    self.assertEqual(s.community({'thread':'article-'+slug,'operation':'list'},'ip')['comments'],[])
    result=s.visit({'visitorKey':str(uuid.uuid4()),'sessionKey':str(uuid.uuid4()),'consent':CONSENT_VERSION,'page':'article','article':slug},'203.0.113.2')
    self.assertEqual(s.verify(result['token'])['article'],slug)
   s.db.close()
