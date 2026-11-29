import re

MODES = {'1': 'Вариант 1', '2': 'Вариант 2', 'ab': 'A/B 50/50'}
COMMAND = re.compile(r'/(?:setlanding|setinfo)(?:@([a-zA-Z0-9_]+))?(?:\s+([\s\S]+?))?\s*', re.I)

LANDING_KEYBOARD = {'inline_keyboard': [
            [{'text': 'Вариант 1', 'callback_data': 'landing:1'},
             {'text': 'Вариант 2', 'callback_data': 'landing:2'}],
            [{'text': 'A/B 50/50', 'callback_data': 'landing:ab'},
             {'text': 'Статистика', 'callback_data': 'landing:stats'}],
        ]}


class LandingStore:
    def init_landing(self):
        with self.lock, self.db:
            self.db.execute('''CREATE TABLE IF NOT EXISTS landing_events (
                variant INTEGER NOT NULL, event TEXT NOT NULL, bucket TEXT NOT NULL,
                total INTEGER NOT NULL, PRIMARY KEY (variant, event, bucket))''')

    def landing_mode(self):
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key='landing_mode'").fetchone()
        return row['value'] if row and row['value'] in MODES else '1'

    def set_landing_mode(self, mode):
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('landing_mode', ?)", (mode,))

    def record_landing_event(self, data):
        variant, event, bucket = (data.get(key) for key in ('variant', 'event', 'bucket'))
        if type(variant) is not int or variant not in (1, 2) or event not in ('view', 'click') or bucket not in ('fixed', 'ab'):
            raise ValueError('invalid landing event')
        with self.lock, self.db:
            self.db.execute('''INSERT INTO landing_events VALUES (?, ?, ?, 1)
                ON CONFLICT (variant, event, bucket) DO UPDATE SET total=total+1''', (variant, event, bucket))

    def landing_stats(self):
        with self.lock:
            rows = self.db.execute('SELECT variant, event, bucket, total FROM landing_events').fetchall()
        totals = {(row['variant'], row['event'], row['bucket']): row['total'] for row in rows}
        lines = []
        for bucket, label in [('fixed', 'Ручной показ'), ('ab', 'A/B 50/50')]:
            lines.append(label)
            for variant in (1, 2):
                views = totals.get((variant, 'view', bucket), 0)
                clicks = totals.get((variant, 'click', bucket), 0)
                rate = f'{clicks / views:.1%}' if views else '—'
                lines.append(f'{variant}. Просмотры: {views} · Клики: {clicks} · CTR: {rate}')
        return '\n'.join(lines)


class LandingCommands:
    def landing_allowed(self, chat, sender):
        allowed_chats = {str(value) for value in (self.chat, self.marketing) if value}
        if not sender or str(chat) not in allowed_chats:
            return False
        if str(chat) == str(sender):
            return True
        response = self.client.call('getChatAdministrators', {'chat_id': chat})
        return response.get('ok') and any(
            admin.get('user', {}).get('id') == sender
            for admin in response.get('result', [])
        )

    def landing_command(self, message):
        if message.get("text", "").split()[0].split("@")[0].lower() == "/setinfo":
            return self.owner_info_command(message)
        match = COMMAND.fullmatch(message.get('text', ''))
        chat = message.get('chat', {}).get('id')
        sender = message.get('from', {}).get('id')
        if not match or not self.landing_allowed(chat, sender):
            return
        address, argument = match.groups()
        if address:
            me = self.client.call('getMe', {})
            if me.get('result', {}).get('username', '').lower() != address.lower():
                return
        argument = (argument or '').lower()
        if argument in MODES:
            self.store.set_landing_mode(argument)
        text = 'Сейчас на главной: ' + MODES[self.store.landing_mode()]
        if argument == 'stats':
            text += '\n\n' + self.store.landing_stats()
        elif argument not in MODES:
            text += '\nВыберите режим показа или откройте статистику.'
        payload = {'chat_id': chat, 'text': text, 'reply_markup': LANDING_KEYBOARD}
        if message.get('is_topic_message') and message.get('message_thread_id'):
            payload['message_thread_id'] = message['message_thread_id']
        self.client.call('sendMessage', payload)

    def landing_button(self, query):
        message = query.get('message', {})
        chat = message.get('chat', {}).get('id')
        sender = query.get('from', {}).get('id')
        answer = {'callback_query_id': query['id']}
        if not self.landing_allowed(chat, sender):
            self.client.call('answerCallbackQuery', {**answer, 'text': 'Доступ для администраторов'})
            return
        action = query['data'].split(':', 1)[1]
        if action in MODES:
            self.store.set_landing_mode(action)
        text = 'Сейчас на главной: ' + MODES[self.store.landing_mode()]
        self.client.call('answerCallbackQuery', {**answer, 'text': text})
        if action == 'stats':
            text += '\n\n' + self.store.landing_stats()
        self.client.call('editMessageText', {
            'chat_id': chat, 'message_id': message['message_id'], 'text': text,
            'reply_markup': LANDING_KEYBOARD,
        })


    def owner_info_command(self, message):
        import json
        text = message.get('text', '')
        chat = message.get('chat', {}).get('id')
        sender = message.get('from', {}).get('id')
        if not self.landing_allowed(chat, sender):
            return
        command, _, argument = text.partition(' ')
        if '@' in command:
            me = self.client.call('getMe', {})
            if me.get('result', {}).get('username', '').lower() != command.split('@', 1)[1].lower():
                return
        argument = argument.strip()
        with self.store.lock:
            row = self.store.db.execute("SELECT value FROM settings WHERE key='owner_info'").fetchone()
        current = json.loads(row['value']) if row else {'name': 'Анненков Михаил Владимирович', 'inn': '434501171692'}
        if argument:
            parts = argument.split('|')
            if len(parts) != 2 or not 2 <= len(parts[0].strip()) <= 160 or not re.fullmatch(r'[0-9]{10}|[0-9]{12}', parts[1].strip()) or any(ord(c) < 32 for c in parts[0].strip()):
                reply = 'Формат: /setinfo Иванов Иван Иванович | 123456789012\nИНН: 10 или 12 цифр.'
            else:
                current = {'name': parts[0].strip(), 'inn': parts[1].strip()}
                with self.store.lock, self.store.db:
                    self.store.db.execute("INSERT OR REPLACE INTO settings VALUES ('owner_info', ?)", (json.dumps(current, ensure_ascii=False),))
                reply = 'Сохранено. Обновите страницы сайта.\n' + current['name'] + ' · ИНН ' + current['inn']
        else:
            reply = 'Сейчас: ' + current['name'] + ' · ИНН ' + current['inn'] + '\nИзменить: /setinfo Иванов Иван Иванович | 123456789012'
        payload = {'chat_id': chat, 'text': reply}
        if message.get('is_topic_message') and message.get('message_thread_id'):
            payload['message_thread_id'] = message['message_thread_id']
        self.client.call('sendMessage', payload)
