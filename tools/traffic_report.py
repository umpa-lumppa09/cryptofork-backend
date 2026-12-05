"""Read-only export. A load ID identifies one document, never a unique person."""
import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import sys

EVENTS = ('view', 'active', 'cta', 'expand', 'novex', 'load_ready', 'load_problem', 'load_unknown', 'page_exit', 'engaged', 'scroll', 'server_request')
COUNTS = ('page_loads', 'active_20s', 'webinar_clicks', 'article_expands', 'novex_clicks', 'load_ready', 'load_problem', 'load_unknown', 'page_exits', 'engaged_loads', 'scrolled_10pct', 'server_requests')
DIMS = ('domain', 'variant', 'country', 'region', 'city', 'source', 'campaign', 'ad')
DIAGNOSTICS = ('telemetry_version', 'client_time', 'started_at', 'webdriver', 'language', 'visibility', 'elapsed_ms', 'visible_ms', 'interactions', 'max_scroll', 'js_errors', 'resource_errors', 'ttfb_ms', 'dom_ms', 'load_ms')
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
    minute_counts={}
    for d,t in rows:
        if d['event']=='server_request' and d.get('request_method')=='GET':
            key=(d.get('host',''),d.get('user_agent',''),d.get('campaign',{}).get('utm_content',''),int(t//60))
            minute_counts[key]=minute_counts.get(key,0)+1
    writer=csv.writer(sys.stdout)
    def write(values):writer.writerow([safe(v) for v in values])
    if args.mode=='events':
        write(('server_time_utc','load_id','event',*DIMS,'path','user_agent','proxy_version','placement','request_method','response_status','sec_fetch_dest','sec_fetch_mode','automation_signals',*DIAGNOSTICS,*('health_'+k for k in HEALTH)))
        for d,t in rows:
            info=d.get('diagnostics',{});health=d.get('health',{})
            write((iso(t),d['load'],d['event'],*dimensions(d),d.get('path',''),d.get('user_agent',''),d.get('proxy_version',''),d.get('campaign',{}).get('utm_placement',''),d.get('request_method',''),d.get('response_status',''),d.get('sec_fetch_dest',''),d.get('sec_fetch_mode',''),flags(d),*(info.get(k,'') for k in DIAGNOSTICS),*(health.get(k,'') for k in HEALTH)))
    elif args.mode=='visits':
        visits={}
        for d,t in rows:visits.setdefault((d.get('host',''),d['load']),[]).append((d,t))
        write(('load_id','first_event_utc','last_event_utc','view_received',*DIMS,'path','user_agent','proxy_version','placement','request_method','response_status','sec_fetch_dest','sec_fetch_mode','server_received','browser_received','browser_gap','same_ua_ad_requests_in_minute','automation_signals','events','health_result',*('health_'+k for k in HEALTH),*DIAGNOSTICS))
        for (_,load),items in visits.items():
            d=items[0][0];info={};health={};status='not_received';signals=set()
            for item,_ in items:
                info.update(item.get('diagnostics',{}));signals.update(filter(None,flags(item).split(';')))
                if item.get('health'):health=item['health'];status=item['event']
            names=[item['event'] for item,_ in items]
            ua=next((item.get('user_agent') for item,_ in items if item.get('user_agent')),'')
            request_item=next(((item,t) for item,t in items if item['event']=='server_request'),None)
            request=request_item[0] if request_item else {}
            browser=any(name!='server_request' for name in names)
            if request.get('request_method')=='HEAD':gap='head_request'
            elif request_item and not browser:gap='browser_events_not_received'
            elif not request_item:gap='server_record_not_received'
            else:gap='matched'
            burst=''
            if request_item:
                key=(request.get('host',''),request.get('user_agent',''),request.get('campaign',{}).get('utm_content',''),int(request_item[1]//60))
                burst=minute_counts.get(key,0)
            proxy=next((item.get('proxy_version') for item,_ in reversed(items) if item.get('proxy_version')),'')
            write((load,iso(items[0][1]),iso(items[-1][1]),'view' in names,*dimensions(d),d.get('path',''),ua,proxy,d.get('campaign',{}).get('utm_placement',''),request.get('request_method',''),request.get('response_status',''),request.get('sec_fetch_dest',''),request.get('sec_fetch_mode',''),bool(request_item),browser,gap,burst,';'.join(sorted(signals)),';'.join(names),status,*(health.get(k,'') for k in HEALTH),*(info.get(k,'') for k in DIAGNOSTICS)))
    else:
        groups={}
        for d,t in rows:groups.setdefault(dimensions(d),{}).setdefault(d['event'],set()).add(d['load'])
        write((*DIMS,*COUNTS))
        for key,events in sorted(groups.items()):write((*key,*(len(events.get(e,set())) for e in EVENTS)))
    db.close()

if __name__=='__main__':main()
