import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from runtime_config import site_origin, allowed_origins, public_backend_url
errors=[]
for name,check in [('SITE_ORIGIN',site_origin),('ALLOWED_ORIGINS',allowed_origins),('PUBLIC_BACKEND_URL',public_backend_url)]:
    try:check();print(name+': OK')
    except Exception:errors.append(name);print(name+': missing or invalid')
if len(os.getenv('ANALYTICS_PROXY_SECRET',''))<32:errors.append('ANALYTICS_PROXY_SECRET');print('ANALYTICS_PROXY_SECRET: set a random value of at least 32 characters')
else:print('ANALYTICS_PROXY_SECRET: present (value hidden)')
for name in ['TELEGRAM_BOT_TOKEN','TELEGRAM_CHAT_ID','VK_CLIENT_ID']:
    print(name+(': present (value hidden)' if os.getenv(name,'').strip() else ': empty / feature disabled'))
print('DATA_DIR: '+os.getenv('DATA_DIR','/data'))
sys.exit(bool(errors))
