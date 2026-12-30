from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import json
import sqlite3
import threading
import time
import uuid
import os
from anti_artex.runtime import TrapRuntime

ROOT = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get('ANTI_ARTEX_STATE_DIR', str(ROOT / 'state')))
STATE_DIR.mkdir(parents=True, exist_ok=True)
DB = Path(os.environ.get('LANPORT_DB_PATH', str(STATE_DIR / 'demo.sqlite3')))
DB.parent.mkdir(parents=True, exist_ok=True)
PORT = int(os.environ.get('LANPORT_PORT', '18765'))
TRAP = TrapRuntime(STATE_DIR / 'trap.sqlite3')
TZ = ZoneInfo('Asia/Shanghai')

def clock():
    return datetime.now(TZ).strftime('%H:%M:%S')

def iso_now():
    return datetime.now(timezone.utc).isoformat()

def db_open():
    db = sqlite3.connect(DB, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA busy_timeout=5000')
    return db

def rowdict(row):
    return dict(row) if row else None

def add_event(db, shipment_id, kind, description):
    db.execute('INSERT INTO events(shipment_id,kind,description,time) VALUES(?,?,?,?)',
               (shipment_id, kind, description, clock()))

def init_db():
    with db_open() as db:
        db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS shipments (
          id TEXT PRIMARY KEY, route TEXT NOT NULL, cargo TEXT NOT NULL,
          client TEXT NOT NULL, state TEXT NOT NULL, temp REAL NOT NULL,
          range TEXT NOT NULL, eta TEXT NOT NULL, updated TEXT NOT NULL,
          progress INTEGER NOT NULL, origin TEXT NOT NULL,
          destination TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS alerts (
          id TEXT PRIMARY KEY, severity TEXT NOT NULL, title TEXT NOT NULL,
          shipment_id TEXT NOT NULL, detail TEXT NOT NULL,
          time TEXT NOT NULL, status TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS events (
          id INTEGER PRIMARY KEY AUTOINCREMENT, shipment_id TEXT NOT NULL,
          kind TEXT NOT NULL, description TEXT NOT NULL, time TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        if db.execute('SELECT count(*) FROM shipments').fetchone()[0] == 0:
            seed = json.loads((ROOT / 'seed.json').read_text())
            for item in seed['shipments']:
                item = dict(item)
                item['created_at'] = iso_now()
                db.execute("""INSERT INTO shipments(id,route,cargo,client,state,temp,range,eta,updated,progress,origin,destination,created_at)
                           VALUES(:id,:route,:cargo,:client,:state,:temp,:range,:eta,:updated,:progress,:origin,:destination,:created_at)""", item)
                add_event(db, item['id'], 'created', '运单接入运营平台')
                if item['progress'] > 0:
                    add_event(db, item['id'], 'moving', '在途定位与温度数据已同步')
            for item in seed['alerts']:
                db.execute('INSERT INTO alerts(id,severity,title,shipment_id,detail,time,status) VALUES(:id,:severity,:title,:shipment_id,:detail,:time,:status)', item)
            db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('tick','0')")
            db.commit()

def simulation_loop():
    while True:
        time.sleep(12)
        try:
            with db_open() as db:
                tick = int(db.execute("SELECT value FROM meta WHERE key='tick'").fetchone()[0]) + 1
                rows = db.execute("SELECT id,progress,temp,state FROM shipments WHERE state != '已签收' ORDER BY id").fetchall()
                for n, row in enumerate(rows):
                    if (n + tick) % 2 != 0:
                        continue
                    old = rowdict(row)
                    progress = min(96, old['progress'] + (1 if tick % 3 else 2))
                    drift = (-0.1, 0.0, 0.1, 0.2)[(tick + n) % 4]
                    temp = round(max(1.5, min(9.1, old['temp'] + drift)), 1)
                    db.execute('UPDATE shipments SET progress=?,temp=?,updated=? WHERE id=?',
                               (progress, temp, clock(), old['id']))
                    if progress // 10 != old['progress'] // 10:
                        add_event(db, old['id'], 'moving', f"位置已更新，线路进度 {progress}%")
                db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('tick',?)", (str(tick),))
                db.commit()
        except Exception as exc:
            with (ROOT / 'simulation.log').open('a') as log:
                log.write(f"{iso_now()} {type(exc).__name__}: {exc}\n")

class Handler(BaseHTTPRequestHandler):
    server_version = 'LanPortPreview/0.2'
    def log_message(self, fmt, *args):
        record = {'at':iso_now(), 'ip':self.client_address[0], 'method':self.command,
                  'path':self.path, 'user_agent':self.headers.get('User-Agent','')[:160]}
        with (STATE_DIR / 'access.jsonl').open('a', encoding='utf-8') as log:
            log.write(json.dumps(record,ensure_ascii=False) + '\n')
    def send_body(self, status, content_type, data):
        TRAP.complete(self, status, data)
        self.send_response(status)
        if getattr(self, 'aa_set_cookie', None):
            self.send_header('Set-Cookie',
                f'aa_sid={self.aa_set_cookie}; Path=/; HttpOnly; SameSite=Lax')
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)
    def send_json(self, status, data):
        self.send_body(status, 'application/json; charset=utf-8',
                       json.dumps(data,ensure_ascii=False,separators=(',',':')).encode())
    def read_json(self):
        try:
            size = int(self.headers.get('Content-Length','0'))
            if size < 1 or size > 4096:
                return None
            return json.loads(self.rfile.read(size))
        except (ValueError, json.JSONDecodeError):
            return None
    def do_GET(self):
        path = urlparse(self.path).path
        params = parse_qs(urlparse(self.path).query)
        TRAP.prepare(self, path, params)
        if TRAP.handle_get(self, path, params):
            return
        if path in ('/','/console','/docs','/status'):
            return self.send_body(200,'text/html; charset=utf-8',(ROOT/'index.html').read_bytes())
        if path == '/app.js':
            return self.send_body(200,'application/javascript; charset=utf-8',(ROOT/'app.js').read_bytes())
        if path == '/favicon.svg':
            return self.send_body(200,'image/svg+xml',
              b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="16" fill="#153b4a"/><path d="M14 36c8-17 15-17 24 0 4 7 8 7 13-3" fill="none" stroke="#91e2cf" stroke-width="7" stroke-linecap="round"/></svg>')
        if path == '/api/v1/health':
            return self.send_json(200,{'service':'lanport-preview','status':'ok','mode':'stateful-demo','time':iso_now()})
        if path == '/api/v1/overview':
            with db_open() as db:
                created = db.execute('SELECT count(*) FROM shipments').fetchone()[0] - 6
                active_alerts = db.execute("SELECT count(*) FROM alerts WHERE status != '已确认'").fetchone()[0]
                tick = int(db.execute("SELECT value FROM meta WHERE key='tick'").fetchone()[0])
                last_event = db.execute('SELECT max(id) FROM events').fetchone()[0] or 0
            return self.send_json(200,{
                'active_shipments':1284 + created,
                'on_time_rate':98.7,'active_alerts':active_alerts,'connected_sites':24,
                'series':[61,54,63,58,72,68,84,79,91,86,94,98 + tick % 4],
                'tick':tick,'event_version':last_event,'updated_at':iso_now()})
        if path == '/api/v1/shipments':
            status = params.get('status',[''])[0]
            with db_open() as db:
                if status:
                    rows = db.execute('SELECT * FROM shipments WHERE state=? ORDER BY created_at DESC,id DESC LIMIT 100',(status,)).fetchall()
                else:
                    rows = db.execute('SELECT * FROM shipments ORDER BY created_at DESC,id DESC LIMIT 100').fetchall()
            items = [rowdict(r) for r in rows]
            return self.send_json(200,{'items':items,'total':len(items),'demo':True,'updated_at':iso_now()})
        if path.startswith('/api/v1/shipments/') and path.endswith('/events'):
            shipment_id = path.split('/')[-2]
            with db_open() as db:
                rows = db.execute('SELECT id,shipment_id,kind,description,time FROM events WHERE shipment_id=? ORDER BY id DESC LIMIT 30',(shipment_id,)).fetchall()
            return self.send_json(200,{'items':[rowdict(r) for r in rows],'total':len(rows)})
        if path.startswith('/api/v1/shipments/'):
            shipment_id = path.rsplit('/',1)[-1]
            with db_open() as db:
                row = db.execute('SELECT * FROM shipments WHERE id=?',(shipment_id,)).fetchone()
            return self.send_json(200,rowdict(row)) if row else self.send_json(404,{'error':'shipment_not_found'})
        if path == '/api/v1/alerts':
            with db_open() as db:
                rows = db.execute("SELECT * FROM alerts ORDER BY CASE status WHEN '待处理' THEN 0 WHEN '跟进中' THEN 1 ELSE 2 END,id DESC LIMIT 50").fetchall()
            return self.send_json(200,{'items':[rowdict(r) for r in rows],'total':len(rows),'demo':True,'updated_at':iso_now()})
        if path == '/api/v1/activity':
            with db_open() as db:
                rows = db.execute('SELECT id,shipment_id,kind,description,time FROM events ORDER BY id DESC LIMIT 12').fetchall()
            return self.send_json(200,{'items':[rowdict(r) for r in rows]})
        return self.send_json(404,{'error':'not_found'})
    def do_POST(self):
        path = urlparse(self.path).path
        TRAP.prepare(self, path, parse_qs(urlparse(self.path).query))
        body = self.read_json()
        if not isinstance(body,dict):
            return self.send_json(400,{'error':'invalid_json'})
        if path == '/api/v1/shipments':
            fields = ('client','origin','destination','cargo')
            values = {}
            for key in fields:
                value = body.get(key)
                if not isinstance(value,str) or not 1 <= len(value.strip()) <= 48:
                    return self.send_json(400,{'error':'invalid_'+key})
                values[key] = value.strip()
            with db_open() as db:
                if db.execute('SELECT count(*) FROM shipments').fetchone()[0] >= 100:
                    return self.send_json(429,{'error':'demo_limit_reached'})
                shipment_id = 'LG-' + datetime.now(TZ).strftime('%y%m%d') + '-' + uuid.uuid4().hex[:6].upper()
                item = {
                    'id':shipment_id,'route':values['origin']+' → '+values['destination'],
                    'cargo':values['cargo'],'client':values['client'],'state':'在途',
                    'temp':4.0,'range':'2–8°C',
                    'eta':(datetime.now(TZ)+timedelta(hours=6)).strftime('今日 %H:%M'),
                    'updated':clock(),'progress':4,
                    'origin':values['origin'],'destination':values['destination'],
                    'created_at':iso_now()
                }
                db.execute("""INSERT INTO shipments(id,route,cargo,client,state,temp,range,eta,updated,progress,origin,destination,created_at)
                           VALUES(:id,:route,:cargo,:client,:state,:temp,:range,:eta,:updated,:progress,:origin,:destination,:created_at)""",item)
                add_event(db,shipment_id,'created','演示运单已创建并进入在途监测')
                db.commit()
            return self.send_json(201,item)
        if path.startswith('/api/v1/alerts/') and path.endswith('/ack'):
            alert_id = path.split('/')[-2]
            with db_open() as db:
                row = db.execute('SELECT * FROM alerts WHERE id=?',(alert_id,)).fetchone()
                if not row:
                    return self.send_json(404,{'error':'alert_not_found'})
                db.execute("UPDATE alerts SET status='已确认',time=? WHERE id=?",(clock(),alert_id))
                add_event(db,row['shipment_id'],'alert_ack','预警已由演示用户确认')
                db.commit()
            return self.send_json(200,{'id':alert_id,'status':'已确认'})
        if path.startswith('/api/v1/shipments/') and path.endswith('/note'):
            shipment_id = path.split('/')[-2]
            note = body.get('note')
            if not isinstance(note,str) or not 1 <= len(note.strip()) <= 160:
                return self.send_json(400,{'error':'invalid_note'})
            with db_open() as db:
                if not db.execute('SELECT 1 FROM shipments WHERE id=?',(shipment_id,)).fetchone():
                    return self.send_json(404,{'error':'shipment_not_found'})
                if db.execute('SELECT count(*) FROM events').fetchone()[0] >= 1000:
                    return self.send_json(429,{'error':'demo_limit_reached'})
                add_event(db,shipment_id,'note',note.strip())
                db.commit()
            return self.send_json(201,{'shipment_id':shipment_id,'note':note.strip(),'time':clock()})
        if path.startswith('/api/v1/shipments/') and path.endswith('/advance'):
            shipment_id = path.split('/')[-2]
            with db_open() as db:
                row = db.execute('SELECT * FROM shipments WHERE id=?',(shipment_id,)).fetchone()
                if not row:
                    return self.send_json(404,{'error':'shipment_not_found'})
                progress = min(100,row['progress']+20)
                state = '已签收' if progress == 100 else row['state']
                db.execute('UPDATE shipments SET progress=?,state=?,updated=? WHERE id=?',(progress,state,clock(),shipment_id))
                add_event(db,shipment_id,'delivered' if progress == 100 else 'moving',
                          '货物已签收' if progress == 100 else f'模拟线路进度更新至 {progress}%')
                db.commit()
            return self.send_json(200,{'id':shipment_id,'progress':progress,'state':state})
        return self.send_json(404,{'error':'not_found'})

if __name__ == '__main__':
    init_db()
    threading.Thread(target=simulation_loop,daemon=True).start()
    print(f'LanPort stateful demo listening on 127.0.0.1:{PORT}',flush=True)
    server=ThreadingHTTPServer(('127.0.0.1',PORT),Handler)
    server.daemon_threads=True
    server.serve_forever()
