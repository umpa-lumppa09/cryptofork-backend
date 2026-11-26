"""Durable, moderator-bound author replies through the existing Telegram chat."""
import base64,hashlib,hmac,json,time,urllib.request,uuid,re

class AuthorReplyMixin:
    def reply_data(self,cid):
        signature=hmac.new(self.store.secret,('author-reply:'+cid).encode(),hashlib.sha256).hexdigest()[:16]
        return 'author:'+cid+':'+signature
    def author_callback(self,query):
        data=query.get('data','');msg=query.get('message',{});chat=msg.get('chat',{}).get('id');sender=query.get('from',{}).get('id');qid=query.get('id')
        if str(chat)!=str(self.chat):return
        if data.startswith(('waiting:','answered:')):
            self.client.call('answerCallbackQuery',{'callback_query_id':qid,'text':'Ответ уже отправлен' if data.startswith('answered:') else 'Отправьте ответ на сообщение бота'});return
        parts=data.split(':')
        if len(parts)!=3 or not sender or not hmac.compare_digest(data,self.reply_data(parts[1])):return
        cid=parts[1];s=self.store
        with s.lock:
            job=s.db.execute('SELECT j.*,c.deleted FROM comment_jobs j JOIN comments c ON c.id=j.comment_id WHERE j.comment_id=?',(cid,)).fetchone()
            existing=s.db.execute('SELECT * FROM author_replies WHERE comment_id=?',(cid,)).fetchone()
            waiting=s.db.execute("SELECT * FROM author_replies WHERE chat=? AND sender=? AND state='waiting'",(str(chat),str(sender))).fetchone()
        if not job or job['deleted'] or str(job['chat'])!=str(chat) or job['message_id']!=msg.get('message_id'):return
        if existing or waiting:
            self.client.call('answerCallbackQuery',{'callback_query_id':qid,'text':'Сначала отправьте ожидаемый ответ' if waiting else 'Ответ уже отправлен'});return
        with s.lock,s.db:s.db.execute("INSERT INTO author_replies(comment_id,chat,sender,state,created) VALUES(?,?,?,'waiting',?)",(cid,str(chat),str(sender),time.time()))
        self.client.call('editMessageReplyMarkup',{'chat_id':chat,'message_id':msg['message_id'],'reply_markup':self.markup(cid)})
        self.client.call('answerCallbackQuery',{'callback_query_id':qid,'text':'Ожидается ответ: текст или фото с подписью'})
        self.author_prompt(cid,chat,sender,msg['message_id'])
    def author_prompt(self,cid,chat,sender,message):
        result=self.client.call('sendMessage',{'chat_id':chat,'text':'Ответ автора на комментарий #'+cid[:8]+'. Отправьте текст или фото с подписью ответом на это сообщение. Для отмены — /cancel.','reply_parameters':{'message_id':message,'allow_sending_without_reply':True},'reply_markup':{'force_reply':True,'input_field_placeholder':'Текст ответа автора'}})
        if result.get('ok'):
            with self.store.lock,self.store.db:self.store.db.execute('UPDATE author_replies SET prompt_id=? WHERE comment_id=?',(result['result']['message_id'],cid))
    def author_message(self,msg):
        s=self.store;chat=str(msg.get('chat',{}).get('id'));sender=str(msg.get('from',{}).get('id'))
        if chat!=str(self.chat) or msg.get('from',{}).get('is_bot'):return
        with s.lock:pending=s.db.execute("SELECT r.*,j.message_id,c.thread,c.deleted FROM author_replies r JOIN comment_jobs j ON j.comment_id=r.comment_id JOIN comments c ON c.id=r.comment_id WHERE r.chat=? AND r.sender=? AND r.state='waiting' ORDER BY r.created LIMIT 1",(chat,sender)).fetchone()
        if not pending:return
        reply=msg.get('reply_to_message',{}).get('message_id')
        if reply and reply not in (pending['prompt_id'],pending['message_id']):return
        cid=pending['comment_id'];text=msg.get('text') or msg.get('caption') or ''
        if text.strip()=='/cancel' or pending['deleted']:
            with s.lock,s.db:s.db.execute('DELETE FROM author_replies WHERE comment_id=?',(cid,))
            self.client.call('editMessageReplyMarkup',{'chat_id':chat,'message_id':pending['message_id'],'reply_markup':self.markup(cid,bool(pending['deleted']))});return
        media=None
        if msg.get('photo'):
            photos=[p for p in msg['photo'] if p.get('file_size',0)<=2*1024*1024]
            if not photos:return self.author_error(chat,'Изображение должно быть не больше 2 МБ.')
            result=self.client.call('getFile',{'file_id':photos[-1]['file_id']})
            if not result.get('ok'):raise RuntimeError('photo download deferred')
            path=result.get('result',{}).get('file_path','')
            if not re.fullmatch(r'[A-Za-z0-9_./-]+',path) or '..' in path:raise ValueError('invalid file path')
            with urllib.request.urlopen('https://api.telegram.org/file/bot'+self.client.token+'/'+path,timeout=20) as response:content=response.read(2*1024*1024+1)
            from community import file_data
            media=file_data({'type':'image/jpeg','data':base64.b64encode(content).decode()})
        if not text.strip() and not media:return self.author_error(chat,'Отправьте текст или фотографию с подписью.')
        if len(text)>2000:return self.author_error(chat,'Ответ должен содержать не больше 2000 символов.')
        rid=str(uuid.uuid5(uuid.NAMESPACE_URL,'cryptofork-author-reply:'+cid));now=time.time()
        with s.lock,s.db:
            current=s.db.execute('SELECT state FROM author_replies WHERE comment_id=?',(cid,)).fetchone()
            if not current or current['state']!='waiting':return
            s.db.execute('INSERT OR IGNORE INTO comments(id,thread,author,avatar,text,parent,actor,created) VALUES(?,?,?,?,?,?,?,?)',(rid,pending['thread'],'Тимур Морданов','timur-mordanov',text.strip(),cid,'editor:timur-mordanov',now))
            if media:s.db.execute('INSERT OR IGNORE INTO media VALUES(?,?,?)',(rid,media[0],media[1]))
            s.db.execute("UPDATE author_replies SET state='sent',reply_id=? WHERE comment_id=?",(rid,cid))
            s.db.execute('UPDATE comment_jobs SET author_markup=0 WHERE comment_id=?',(cid,))
        self.sync_author_buttons()
    def author_error(self,chat,text):return self.client.call('sendMessage',{'chat_id':chat,'text':text})
    def author_inbox_once(self):
        with self.store.lock:job=self.store.db.execute('SELECT * FROM author_inbox WHERE done=0 AND next_try<=? ORDER BY rowid LIMIT 1',(time.time(),)).fetchone()
        if not job:return
        try:self.author_message(json.loads(job['payload']))
        except Exception:
            with self.store.lock,self.store.db:self.store.db.execute('UPDATE author_inbox SET next_try=? WHERE id=?',(time.time()+30,job['id']))
            return
        with self.store.lock,self.store.db:self.store.db.execute('UPDATE author_inbox SET done=1,payload=? WHERE id=?',('{}',job['id']))
    def sync_author_buttons(self):
        with self.store.lock:job=self.store.db.execute('SELECT j.*,c.deleted FROM comment_jobs j JOIN comments c ON c.id=j.comment_id WHERE j.message_id IS NOT NULL AND j.author_markup=0 AND j.next_try<=? LIMIT 1',(time.time(),)).fetchone()
        if not job:return
        result=self.client.call('editMessageReplyMarkup',{'chat_id':job['chat'],'message_id':job['message_id'],'reply_markup':self.markup(job['comment_id'],bool(job['deleted']))})
        description=str(result.get('description','')).lower()
        done=result.get('ok') or 'message is not modified' in description or 'message to edit not found' in description
        with self.store.lock,self.store.db:
            if done:self.store.db.execute('UPDATE comment_jobs SET author_markup=1 WHERE comment_id=?',(job['comment_id'],))
            else:self.store.db.execute('UPDATE comment_jobs SET next_try=? WHERE comment_id=?',(time.time()+30,job['comment_id']))
