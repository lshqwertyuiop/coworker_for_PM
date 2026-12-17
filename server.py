"""Local-only Coworker server. Python 3.10+ standard library."""
import argparse
import json
import sqlite3
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from urllib.parse import unquote, urlsplit
import ai
from scheduler import Scheduler, connect

ROOT = Path(__file__).resolve().parent
LEDGER = 'coworker.ledger.v1'
CHAT = 'coworker.inventory.chat.v1'
LIMIT = 16 * 1024 * 1024


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def validate(key, items):
    if key not in (LEDGER, CHAT) or not isinstance(items, list):
        raise ValueError
    if key == LEDGER:
        ids = set()
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get('id'), str) or item['id'] in ids:
                raise ValueError
            ids.add(item['id'])
            if not isinstance(item.get('messages'), list) or not isinstance(item.get('title'), str):
                raise ValueError
    elif any(t is not None and (not isinstance(t, dict) or not isinstance(t.get('msg'), list)) for t in items):
        raise ValueError
    data = encode(items)
    if len(data.encode()) > LIMIT - 512:
        raise ValueError
    return data


def initialize(path, source=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS snapshots (name TEXT PRIMARY KEY, rev INTEGER, body TEXT)')
        if source:
            data = json.loads(source.read_text(encoding='utf-8-sig'))
            if not isinstance(data, dict) or set(data) != {CHAT, LEDGER} or not data[LEDGER]:
                raise ValueError('请使用单文件版导出的台账备份')
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM snapshots').fetchone():
                raise ValueError('已有数据，请用 --db 指定新的数据库文件')
            for key, items in data.items():
                db.execute('INSERT INTO snapshots VALUES (?,1,?)', (key, validate(key, items)))


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, value, html=False):
        body = (value if html else encode(value)).encode()
        self.send_response(status)
        self.send_header('Content-Type', ('text/html' if html is True else html or 'application/json') + '; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Frame-Options', 'DENY')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get('Host') != self.server.address:
            return self.respond(403, {})
        path = unquote(urlsplit(self.path).path)
        if path.startswith('/static/'):
            root = ROOT / 'static'
            sub = Path(path[8:])
            if '..' in sub.parts or sub.anchor or ':' in str(sub) or chr(0) in path:
                return self.respond(403, {})
            try:
                file = (root / sub).resolve()
                types = {'.js':'text/javascript','.css':'text/css','.html':'text/html'}
                if not file.is_relative_to(root) or not file.is_file() or file.suffix not in types:
                    return self.respond(404, {})
                return self.respond(200, file.read_text('utf8'), types[file.suffix])
            except (OSError,ValueError):
                return self.respond(404, {})
        try:
            if path == '/api/overview':
                return self.respond(200, self.server.scheduler.overview())
            if path == '/api/ai/config':
                return self.respond(200, ai.get_config())
            if path.startswith('/api/runs/'):
                return self.respond(200, self.server.scheduler.get_run(path[10:]))
        except ValueError as e:
            return self.respond(404, {'error':str(e)})
        if path not in ('/', '/Coworker-v02.html'):
            return self.respond(404, {})
        with closing(connect(self.server.db)) as db:
            state = {k: [r, json.loads(b)] for k,r,b in db.execute('SELECT name,rev,body FROM snapshots')}
        page = (ROOT / 'Coworker-v02.html').read_text(encoding='utf-8')
        payload = encode(state).replace('<', r'\u003c')
        self.respond(200, page.replace('/*COW_DATA*/null', payload, 1), True)

    def do_POST(self):
        if (self.headers.get('Host') != self.server.address or
                self.headers.get('Origin') != 'http://' + self.server.address or
                self.headers.get_content_type() != 'application/json'):
            return self.respond(403, {})
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= LIMIT:
                return self.respond(413, {})
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError('需要 JSON 对象')
            scheduler = self.server.scheduler
            if self.path == '/api/ai/config':
                return self.respond(200, ai.save_config(data))
            if self.path == '/api/ai/test':
                return self.respond(200, ai.test_connection(data))
            if self.path == '/api/runs':
                rid = scheduler.create_run(**data)
                return self.respond(201, scheduler.get_run(rid))
            if self.path.startswith('/api/runs/'):
                parts = self.path[10:].split('/')
                rid = parts[0]
                if len(parts)==3 and parts[1]=='decisions':
                    scheduler.resolve_decision(rid, parts[2], data)
                elif len(parts)==2 and parts[1] in ('control','change','evidence'):
                    fn = {'control': scheduler.control, 'change': scheduler.submit_change,
                          'evidence': scheduler.record_evidence}[parts[1]]
                    fn(rid, **data)
                else:
                    return self.respond(404, {})
                return self.respond(200, scheduler.get_run(rid))
            if self.path == '/api/ai':
                return self.respond(200, ai.reply(data))
            if self.path != '/api/save':
                return self.respond(404, {})
            key, rev = data['key'], data['rev']
            body = validate(key, data['items'])
            with closing(connect(self.server.db)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                current = db.execute('SELECT rev,body FROM snapshots WHERE name=?', (key,)).fetchone()
                version, previous = current or (0, None)
                if body != previous:
                    if rev != version:
                        return self.respond(409, {'rev': version})
                    version += 1
                    db.execute('INSERT OR REPLACE INTO snapshots VALUES (?,?,?)', (key, version, body))
            self.respond(200, {'rev': version})
        except ValueError as e:
            self.respond(400, {'error':str(e) or '无效参数'})
        except (KeyError, TypeError, AttributeError, OverflowError, RecursionError):
            self.respond(400, {})
        except sqlite3.Error:
            self.respond(503, {})


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', type=Path, default=ROOT / 'data/coworker.db')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--import-file', type=Path)
    parser.add_argument('--open', action='store_true')
    args = parser.parse_args()
    with ThreadingHTTPServer(('127.0.0.1', args.port), Handler) as server:
        initialize(args.db, args.import_file)
        server.db = args.db
        server.scheduler = Scheduler(args.db)
        server.scheduler.start()
        server.address = f'127.0.0.1:{server.server_port}'
        url = 'http://' + server.address + '/'
        print(url, args.db.resolve(), flush=True)
        if args.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.scheduler.stop()
