#!/usr/bin/env python3
"""Paphos Property Desk: loopback-only dashboard and durable daily observations."""
import argparse
import csv
import io
import json
import math
import os
import secrets
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import collectors

ROOT = Path(__file__).resolve().parent
DEFAULT_DATA = Path.home() / 'Library/Application Support/Paphos Property Desk'
SOURCES = json.loads((ROOT / 'sources.json').read_text())
CYPRUS = ZoneInfo('Asia/Nicosia')


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class Desk:
    def __init__(self, path):
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        self.db_path = self.path / 'desk.sqlite3'
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.token = secrets.token_urlsafe(32)
        self.init()

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    def init(self):
        with self.db() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY,kind TEXT NOT NULL,data TEXT NOT NULL,first_seen TEXT NOT NULL,last_seen TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS observations(id INTEGER PRIMARY KEY,item_id TEXT NOT NULL REFERENCES items(id),observed_at TEXT NOT NULL,price REAL NOT NULL,origin TEXT NOT NULL,source_url TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS observations_item ON observations(item_id,observed_at,id);
                CREATE TABLE IF NOT EXISTS metrics(id TEXT PRIMARY KEY,data TEXT NOT NULL,checked_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS source_runs(id INTEGER PRIMARY KEY,source_id TEXT NOT NULL,checked_at TEXT NOT NULL,status TEXT NOT NULL,message TEXT NOT NULL,count INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            ''')
        # References are evidence links, not a claim that automated collection works.
        for item in [
            {'id': 'apollo-reference', 'name': 'Apollo Gardens at Neapolis', 'area': 'Neapolis', 'developer': 'Leptos',
             'stage': 'Developer announced · permits and delivery unverified', 'units': 700,
             'units_basis': 'approximately 700 residences across the wider masterplan, not all flats or available units',
             'price': None, 'price_basis': 'No automated unit quote', 'delivery': None,
             'source_id': 'leptos-apollo', 'url': 'https://www.leptosestates.com/project/apollo-gardens-at-neapolis/',
             'evidence_url': 'https://www.leptosestates.com/press-releases/leptos-group-launches-apollo-gardens-at-neapolis-a-new-legacy-takes-root-in-paphos/',
             'evidence': 'Developer publication; manual research reference. Automated access blocked during setup.'},
            {'id': 'belair-reference', 'name': 'Bel Air Gardens', 'area': 'Geroskipou', 'developer': 'Leptos',
             'stage': 'Developer announced · permits and delivery unverified', 'units': 112,
             'units_basis': 'developer-announced total residences, not remaining inventory',
             'price': None, 'price_basis': 'No automated unit quote', 'delivery': None,
             'source_id': 'leptos-belair', 'url': 'https://www.leptosestates.com/project/bel-air-gardens/',
             'evidence_url': 'https://www.leptosestates.com/press-releases/leptos-estates-launches-bel-air-gardens-a-new-garden-inspired-residential-community-in-yeroskipou/',
             'evidence': 'Developer launch publication dated 15 July 2026; manual research reference. No current price asserted.'}
        ]:
            with self.db() as db:
                db.execute('INSERT OR IGNORE INTO items VALUES(?,?,?,?,?)', (item['id'], 'project', json.dumps(item), now(), now()))

    def setting(self, key):
        with self.db() as db:
            row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
            return row['value'] if row else None

    def set_setting(self, key, value):
        with self.db() as db:
            db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (key, value))

    def save_item(self, item, kind, timestamp, origin='automatic'):
        item = {**item, 'monitoring_state': 'observed'}
        with self.db() as db:
            old = db.execute('SELECT first_seen FROM items WHERE id=?', (item['id'],)).fetchone()
            db.execute('INSERT OR REPLACE INTO items VALUES(?,?,?,?,?)',
                       (item['id'], kind, json.dumps(item), old['first_seen'] if old else timestamp, timestamp))
            if item.get('price') is not None:
                db.execute('INSERT INTO observations(item_id,observed_at,price,origin,source_url) VALUES(?,?,?,?,?)',
                           (item['id'], timestamp, item['price'], origin, item.get('url', '')))

    def mark_missing(self, source_id, observed_ids):
        """Only a successful parse can mark a previously seen item as absent."""
        with self.db() as db:
            for row in db.execute('SELECT id,data FROM items'):
                data = json.loads(row['data'])
                if data.get('source_id') == source_id and row['id'] not in observed_ids:
                    data['monitoring_state'] = 'not_seen_this_check'
                    db.execute('UPDATE items SET data=? WHERE id=?', (json.dumps(data), row['id']))

    def run(self):
        if not self.lock.acquire(blocking=False):
            return False
        try:
            self.set_setting('last_started', now())
            for source in SOURCES:
                if self.stop.is_set():
                    break
                if source['kind'] == 'reference':
                    continue
                count, timestamp = 0, now()
                try:
                    kind = source['kind']
                    if kind == 'index':
                        payload = collectors.cbc()
                    elif kind == 'permits':
                        payload = collectors.permits(source['url'])
                    else:
                        html = collectors.fetch(source['url']).decode('utf-8', 'replace')
                        if kind == 'development_units':
                            project, units = collectors.parse_domenica(html, source)
                            self.save_item(project, 'project', timestamp)
                            for unit in units:
                                self.save_item(unit, 'unit', timestamp)
                            self.mark_missing(source['id'], {project['id'], *[u['id'] for u in units]})
                            count, payload = 1+len(units), None
                        elif kind == 'unit':
                            unit = collectors.parse_unit(html, source)
                            self.save_item(unit, 'unit', timestamp)
                            self.mark_missing(source['id'], {unit['id']})
                            count, payload = 1, None
                        elif kind == 'catalogue':
                            projects = collectors.parse_catalogue(html, source)
                            for project in projects:
                                self.save_item(project, 'project', timestamp)
                            self.mark_missing(source['id'], {project['id'] for project in projects})
                            count, payload = len(projects), None
                        elif kind == 'project':
                            self.save_item(collectors.parse_project(html, source), 'project', timestamp)
                            count, payload = 1, None
                        else:
                            payload = collectors.releases(html, source['url'])
                    if payload is not None:
                        with self.db() as db:
                            db.execute('INSERT OR REPLACE INTO metrics VALUES(?,?,?)', (source['id'], json.dumps(payload), timestamp))
                        count = len(payload.get('series', payload.get('releases', [])))
                    status, message = 'ok', 'Source checked successfully'
                except Exception as exc:
                    status, message = 'error', '%s: %s' % (type(exc).__name__, str(exc)[:280])
                with self.db() as db:
                    db.execute('INSERT INTO source_runs(source_id,checked_at,status,message,count) VALUES(?,?,?,?,?)',
                               (source['id'], timestamp, status, message, count))
                self.stop.wait(0.7)
            self.set_setting('last_finished', now())
            return True
        finally:
            self.lock.release()

    def next_due(self, at=None):
        current = at or datetime.now(CYPRUS)
        due = current.replace(hour=8, minute=0, second=0, microsecond=0)
        last = self.setting('last_started')
        if last and datetime.fromisoformat(last).astimezone(CYPRUS).date() >= current.date():
            due += timedelta(days=1)
        return due

    def scheduler(self):
        while not self.stop.is_set():
            current = datetime.now(CYPRUS)
            if not self.setting('last_started') or current >= self.next_due(current):
                self.run()
            self.stop.wait(30)

    def snapshot(self):
        with self.db() as db:
            items = []
            for row in db.execute('SELECT * FROM items ORDER BY kind,id'):
                item = json.loads(row['data'])
                item.update(kind=row['kind'], first_seen=row['first_seen'], last_seen=row['last_seen'])
                item['history'] = [dict(x) for x in db.execute('SELECT * FROM observations WHERE item_id=? ORDER BY observed_at,id', (row['id'],))]
                items.append(item)
            metrics = {row['id']: {**json.loads(row['data']), 'checked_at': row['checked_at']} for row in db.execute('SELECT * FROM metrics')}
            sources = []
            for source in SOURCES:
                last = db.execute('SELECT * FROM source_runs WHERE source_id=? ORDER BY id DESC LIMIT 1', (source['id'],)).fetchone()
                success = db.execute("SELECT checked_at FROM source_runs WHERE source_id=? AND status='ok' ORDER BY id DESC LIMIT 1", (source['id'],)).fetchone()
                sources.append({**source, 'latest': dict(last) if last else None, 'last_success': success['checked_at'] if success else None})
        return {'items': items, 'metrics': metrics, 'sources': sources, 'running': self.lock.locked(),
                'next_check': self.next_due().isoformat(), 'last_finished': self.setting('last_finished'),
                'timezone': 'Asia/Nicosia', 'csrf': self.token, 'storage': str(self.db_path)}

    def manual_item(self, data):
        name, area = str(data.get('name', '')).strip(), str(data.get('area', '')).strip()
        if not name or len(name) > 160 or not area or len(area) > 100:
            raise ValueError('Enter a name and a Paphos area')
        def number(key, low, high):
            value = float(data.get(key, 0))
            if not math.isfinite(value) or not low <= value <= high:
                raise ValueError('Invalid ' + key)
            return value
        price, size, beds = number('price', 10000, 1e8), number('size', 10, 1000), number('bedrooms', 0, 10)
        if not beds.is_integer():
            raise ValueError('Bedrooms must be a whole number')
        url = str(data.get('url', '')).strip()
        if url and (len(url) > 1000 or urlsplit(url).scheme not in ('http', 'https') or not urlsplit(url).hostname or urlsplit(url).username):
            raise ValueError('Use an ordinary http(s) reference link')
        item = {'id': 'manual:' + str(uuid.uuid4()), 'name': name, 'area': area, 'price': price, 'size': size,
                'bedrooms': int(beds), 'vat': data.get('vat') if data.get('vat') in ('plus VAT', 'included/no VAT') else 'unknown',
                'area_basis': data.get('area_basis') if data.get('area_basis') in ('internal', 'covered', 'developer property size') else 'unknown',
                'condition': 'User supplied', 'source_id': 'manual', 'url': url, 'project': '', 'advert_status': 'User supplied',
                'is_subject': bool(data.get('is_subject'))}
        self.save_item(item, 'unit', now(), 'manual')
        return item

    def manual_observation(self, data):
        price = float(data.get('price', 0))
        if not math.isfinite(price) or not 10000 <= price <= 1e8:
            raise ValueError('Price must be between €10,000 and €100 million')
        date = datetime.strptime(str(data.get('date', '')), '%Y-%m-%d').date()
        if date > datetime.now(CYPRUS).date():
            raise ValueError('An observation cannot be in the future')
        stamp = datetime.combine(date, datetime.min.time(), CYPRUS).astimezone(timezone.utc).isoformat()
        with self.db() as db:
            row = db.execute("SELECT * FROM items WHERE id=? AND kind='unit'", (data.get('id'),)).fetchone()
            if not row:
                raise ValueError('Listing not found')
            item = json.loads(row['data'])
            # A correction for the same date replaces only a manual entry, never an automatic observation.
            existing = db.execute("SELECT id FROM observations WHERE item_id=? AND observed_at=? AND origin='manual'", (item['id'], stamp)).fetchone()
            if existing:
                db.execute('UPDATE observations SET price=? WHERE id=?', (price, existing['id']))
            else:
                db.execute('INSERT INTO observations(item_id,observed_at,price,origin,source_url) VALUES(?,?,?,?,?)', (item['id'], stamp, price, 'manual', item.get('url', '')))
            latest = db.execute('SELECT * FROM observations WHERE item_id=? ORDER BY observed_at DESC,id DESC LIMIT 1', (item['id'],)).fetchone()
            item['price'] = latest['price']
            db.execute('UPDATE items SET data=? WHERE id=?', (json.dumps(item), item['id']))


class Handler(BaseHTTPRequestHandler):
    server_version = 'PaphosPropertyDesk/1.0'

    def log_message(self, fmt, *args):
        # Request bodies and external URLs are never logged.
        print('%s %s' % (now(), fmt % args), flush=True)

    def host_ok(self):
        port = self.server.server_address[1]
        return self.headers.get('Host') in ('127.0.0.1:%s' % port, 'localhost:%s' % port)

    def respond(self, status, data, content_type='application/json; charset=utf-8'):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self.host_ok():
            return self.respond(403, {'error': 'Local host only'})
        path = urlsplit(self.path).path
        if path == '/api/state':
            return self.respond(200, self.server.desk.snapshot())
        if path == '/api/export.csv':
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(['item_id', 'kind', 'name', 'observed_at', 'price_eur', 'origin', 'source_url'])
            for item in self.server.desk.snapshot()['items']:
                for o in item['history']:
                    name = item['name']
                    if name.startswith(('=', '+', '-', '@', '\t', '\r')):
                        name = "'" + name
                    writer.writerow([item['id'], item['kind'], name, o['observed_at'], o['price'], o['origin'], o['source_url']])
            return self.respond(200, output.getvalue().encode(), 'text/csv; charset=utf-8')
        assets = {'/': ('index.html', 'text/html'), '/app.js': ('app.js', 'text/javascript'), '/domain.js': ('domain.js', 'text/javascript'), '/config.js': ('config.js', 'text/javascript'),
                  '/style.css': ('style.css', 'text/css'), '/demo.css': ('demo.css', 'text/css'), '/coastline.json': ('coastline.json', 'application/json')}
        if path not in assets:
            return self.respond(404, {'error': 'Not found'})
        name, mime = assets[path]
        return self.respond(200, (ROOT / 'static' / name).read_bytes(), mime + '; charset=utf-8')

    def do_POST(self):
        if not self.host_ok() or self.headers.get('X-Desk-Token') != self.server.desk.token:
            return self.respond(403, {'error': 'Reload the desk and try again'})
        origin = self.headers.get('Origin')
        if origin and origin != 'http://' + self.headers.get('Host', ''):
            return self.respond(403, {'error': 'Same-origin requests only'})
        try:
            length = int(self.headers.get('Content-Length', 0))
            if not 0 <= length <= 32000 or self.headers.get_content_type() != 'application/json':
                return self.respond(400, {'error': 'Expected a small JSON request'})
            data = json.loads(self.rfile.read(length) or b'{}')
            if not isinstance(data, dict):
                raise ValueError('Expected an object')
            if self.path == '/api/refresh':
                if self.server.desk.lock.locked():
                    return self.respond(409, {'error': 'Checks are already running'})
                threading.Thread(target=self.server.desk.run, daemon=True).start()
            elif self.path == '/api/listings':
                self.server.desk.manual_item(data)
            elif self.path == '/api/observations':
                self.server.desk.manual_observation(data)
            else:
                return self.respond(404, {'error': 'Not found'})
            self.respond(200, {'ok': True})
        except (ValueError, KeyError, TypeError, OverflowError) as exc:
            self.respond(400, {'error': str(exc)[:200]})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=5188)
    parser.add_argument('--data-dir', default=os.environ.get('PAPHOS_DESK_DATA', str(DEFAULT_DATA)))
    parser.add_argument('--refresh', action='store_true', help='Run one collection cycle and exit')
    parser.add_argument('--no-scheduler', action='store_true', help='Serve without background daily checks')
    args = parser.parse_args()
    desk = Desk(args.data_dir)
    if args.refresh:
        desk.run()
        return
    server = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
    server.desk = desk
    if not args.no_scheduler:
        threading.Thread(target=desk.scheduler, daemon=True).start()
    print('Paphos Property Desk: http://127.0.0.1:%s · data: %s' % (args.port, desk.db_path), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        desk.stop.set()
        server.server_close()


if __name__ == '__main__':
    main()
