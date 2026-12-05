"""Export aggregate page-load counts, not unique-person counts. Read-only SQLite."""
import argparse,csv,json,sqlite3,sys
from pathlib import Path
parser=argparse.ArgumentParser();parser.add_argument('database',nargs='?',default='/data/analytics.sqlite3');args=parser.parse_args()
db=sqlite3.connect(Path(args.database).resolve().as_uri()+'?mode=ro',uri=True)
groups={}
for row in db.execute('SELECT payload FROM traffic_notices'):
 data=json.loads(row[0]);c=data.get('campaign',{});g=data.get('geo',{})
 key=(data['host'],data.get('variant',''),g.get('country',''),g.get('region',''),g.get('city',''),c.get('utm_source','') or data.get('referrer',''),c.get('utm_campaign',''),c.get('utm_content',''))
 events=groups.setdefault(key,{})
 events.setdefault(data['event'],set()).add(data['load'])
w=csv.writer(sys.stdout);w.writerow(['domain','variant','country','region','city','source','campaign','ad','page_loads','active_20s','webinar_clicks','article_expands','novex_clicks'])
for key,events in sorted(groups.items()):w.writerow([*key,*[len(events.get(e,set())) for e in ('view','active','cta','expand','novex')]])
