"""Read-only export. A load ID identifies one document, never a unique person."""
import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import sys

EVENTS = ('view', 'active', 'cta', 'expand', 'novex', 'load_ready', 'load_problem', 'load_unknown', 'page_exit')
COUNTS = ('page_loads', 'active_20s', 'webinar_clicks', 'article_expands', 'novex_clicks', 'load_ready', 'load_problem', 'load_unknown', 'page_exits')
DIMS = ('domain', 'variant', 'country', 'region', 'city', 'source', 'campaign', 'ad')
DIAGNOSTICS = ('client_time', 'started_at', 'webdriver', 'language', 'visibility', 'elapsed_ms', 'visible_ms', 'interactions', 'max_scroll', 'js_errors', 'resource_errors', 'ttfb_ms', 'dom_ms', 'load_ms')
HEALTH = ('text', 'css', 'image', 'comments', 'elapsed')

def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')

def dimensions(data):
    c, g = data.get('campaign', {}), data.get('geo', {})
    return (data.get('host', ''), data.get('variant', ''), g.get('country', ''), g.get('region', ''), g.get('city', ''), c.get('utm_source') or data.get('referrer', ''), c.get('utm_campaign', ''), c.get('utm_content', ''))

def safe(value):
    # Prevent spreadsheet formula interpretation of untrusted labels and User-Agent.
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'" + value
    return value

def flags(data):
    result=[]
    if data.get('diagnostics', {}).get('webdriver') is True:result.append('webdriver_reported')
    if re.search(r'bot\b|crawler|spider|headless|slurp', data.get('user_agent', ''), re.I):result.append('automation_ua_token')
    return ';'.join(result)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', nargs='?', default='/data/analytics.sqlite3')
    parser.add_argument('--mode', choices=('aggregate', 'visits', 'events'), default='aggregate')
    parser.add_argument('--since', help='Inclusive server UTC timestamp, e.g. 2026-12-05T00:00:00Z')
    parser.add_argument('--until', help='Exclusive server UTC timestamp')
    args=parser.parse_args()
    def boundary(value):
        d=datetime.fromisoformat(value.replace('Z','+00:00'))
        if d.tzinfo is None:parser.error('Time boundaries require a timezone, e.g. Z')
        return d.timestamp()
    clauses=[];params=[]
    for value,op in ((args.since,'>='),(args.until,'<')):
        if value:clauses.append('created'+op+'?');params.append(boundary(value))
    db=sqlite3.connect(Path(args.database).resolve().as_uri()+'?mode=ro', uri=True)
    sql='SELECT payload,created FROM traffic_notices'+(' WHERE '+' AND '.join(clauses) if clauses else '')+' ORDER BY created,id'
    rows=[(json.loads(payload),created) for payload,created in db.execute(sql,params)]
    writer=csv.writer(sys.stdout)
    def write(values):writer.writerow([safe(v) for v in values])
    if args.mode=='events':
        write(('server_time_utc','load_id','event',*DIMS,'path','user_agent','automation_signals',*DIAGNOSTICS,*('health_'+k for k in HEALTH)))
        for d,t in rows:
            info=d.get('diagnostics',{});health=d.get('health',{})
            write((iso(t),d['load'],d['event'],*dimensions(d),d.get('path',''),d.get('user_agent',''),flags(d),*(info.get(k,'') for k in DIAGNOSTICS),*(health.get(k,'') for k in HEALTH)))
    elif args.mode=='visits':
        visits={}
        for d,t in rows:visits.setdefault((d.get('host',''),d['load']),[]).append((d,t))
        write(('load_id','first_event_utc','last_event_utc','view_received',*DIMS,'path','user_agent','automation_signals','events','health_result',*('health_'+k for k in HEALTH),*DIAGNOSTICS))
        for (_,load),items in visits.items():
            d=items[0][0];info={};health={};status='not_received';signals=set()
            for item,_ in items:
                info.update(item.get('diagnostics',{}));signals.update(filter(None,flags(item).split(';')))
                if item.get('health'):health=item['health'];status=item['event']
            names=[item['event'] for item,_ in items]
            ua=next((item.get('user_agent') for item,_ in items if item.get('user_agent')),'')
            write((load,iso(items[0][1]),iso(items[-1][1]),'view' in names,*dimensions(d),d.get('path',''),ua,';'.join(sorted(signals)),';'.join(names),status,*(health.get(k,'') for k in HEALTH),*(info.get(k,'') for k in DIAGNOSTICS)))
    else:
        groups={}
        for d,t in rows:groups.setdefault(dimensions(d),{}).setdefault(d['event'],set()).add(d['load'])
        write((*DIMS,*COUNTS))
        for key,events in sorted(groups.items()):write((*key,*(len(events.get(e,set())) for e in EVENTS)))
    db.close()

if __name__=='__main__':main()
