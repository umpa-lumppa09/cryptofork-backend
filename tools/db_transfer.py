"""Manual database backup/restore. Never executes on application startup."""
import argparse, os, sqlite3
from pathlib import Path
from datetime import datetime

def connect_readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)

def check(db):
    result=db.execute('PRAGMA integrity_check').fetchone()[0]
    if result!='ok': raise RuntimeError('Database integrity check failed')

def summary(db):
    check(db)
    print('Integrity: ok')
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'comments' in tables:
        print('Comments by thread:')
        for row in db.execute('SELECT thread,COUNT(*) FROM comments GROUP BY thread'): print(*row)
    for table in ('users','article_readers'):
        if table in tables: print(table, db.execute('SELECT COUNT(*) FROM '+table).fetchone()[0])

parser=argparse.ArgumentParser()
parser.add_argument('operation',choices=['backup','restore','check'])
parser.add_argument('file',nargs='?')
parser.add_argument('--confirm-replace',action='store_true')
args=parser.parse_args()
live=Path(os.getenv('DATA_DIR','/data'))/'analytics.sqlite3'
if args.operation=='check':
    with connect_readonly(args.file or live) as db: summary(db)
elif args.operation=='backup':
    if not args.file: parser.error('Specify a new backup file path')
    target=Path(args.file)
    if target.exists(): raise SystemExit('Backup target already exists: choose another filename')
    with connect_readonly(live) as src, sqlite3.connect(target) as dst:
        src.backup(dst);summary(dst)
    print('Backup created:',target)
else:
    if not args.file or not args.confirm_replace: parser.error('Use restore FILE --confirm-replace; this replaces the target database')
    source=Path(args.file)
    if source.resolve()==live.resolve(): raise SystemExit('Source and target must differ')
    with connect_readonly(source) as src:
        check(src)
        if not src.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='comments'").fetchone(): raise SystemExit('Not a CryptoFork database')
        if live.exists():
            saved=live.with_name('before-transfer-'+datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.sqlite3')
            with connect_readonly(live) as current, sqlite3.connect(saved) as backup: current.backup(backup)
            print('Previous database saved:',saved)
        with sqlite3.connect(live,timeout=30) as dst: src.backup(dst);summary(dst)
    print('Restored. Restart the backend now.')
