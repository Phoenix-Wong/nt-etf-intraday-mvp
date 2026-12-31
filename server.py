import argparse
import json
import logging
import os
import re
import signal
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from config import ROOT
from db import MonitorStore
from monitor import Monitor, SystemClock
import summary as sm

DATE_RE = re.compile(r'\A\d{4}-\d{2}-\d{2}\Z')


class Handler(BaseHTTPRequestHandler):
    def send(self, data, code=200, content_type=None, headers=None):
        raw = isinstance(data, bytes)
        body = data if raw else json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        ctype = content_type or (('text/html' if raw else 'application/json') + '; charset=utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Cache-Control', 'no-store')
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == '/healthz':
            return self.send({'status': 'ok'})
        if url.path == '/':
            return self.send((ROOT / 'static/index.html').read_bytes())
        if url.path == '/static/notifications.js':
            return self.send((ROOT / 'static/notifications.js').read_bytes(),
                             content_type='text/javascript; charset=utf-8')
        m = self.server.monitor
        if url.path == '/api/snapshot':
            return self.send(m.snapshot_payload())
        if url.path == '/api/curve':
            try:
                return self.send(m.curve_payload(parse_qs(url.query).get('target', ['index:CSI300'])[0]))
            except ValueError:
                return self.send({'error': '未知标的'}, 400)
        if url.path == '/api/summaries':
            return self.send({'items': m.list_summaries(30)})
        if url.path == '/api/summary':
            params = parse_qs(url.query)
            date = params.get('date', [''])[0].strip()
            live = params.get('live', [''])[0] == '1'
            fmt = params.get('format', ['json'])[0].strip().lower()
            download = params.get('download', [''])[0] == '1'
            if date and not DATE_RE.match(date):
                return self.send({'error': '日期格式应为 YYYY-MM-DD'}, 400)
            if fmt not in ('json', 'md'):
                return self.send({'error': '不支持的导出格式'}, 400)
            item = m.get_summary(date or None, live=live)
            if not item:
                return self.send({'error': '暂无收盘总结'}, 404)
            if fmt == 'md':
                md = sm.render_markdown(item).encode('utf-8')
                extra = {}
                tdate = item.get('trade_date')
                if download and isinstance(tdate, str) and DATE_RE.match(tdate):
                    extra['Content-Disposition'] = f'attachment; filename="etf-summary-{tdate}.md"'
                return self.send(md, 200, content_type='text/markdown; charset=utf-8', headers=extra)
            return self.send(item)
        self.send({'error': '路径不存在'}, 404)

    def do_POST(self):
        if self.headers.get('Sec-Fetch-Site') == 'cross-site':
            return self.send({'error': '禁止跨站操作'}, 403)
        if self.path == '/api/summary/generate':
            item = self.server.monitor.generate_summary()
            if not item:
                return self.send({'error': '行情尚未就绪，暂无法生成总结'}, 503)
            return self.send(item, 200)
        if self.path not in ('/api/refresh', '/api/rebuild-baseline'):
            return self.send({'error': '路径不存在'}, 404)
        ok = self.server.monitor.trigger(self.path.endswith('baseline'))
        self.send({'accepted': ok}, 202 if ok else 429)


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--host', default=os.getenv('MONITOR_HOST', '').strip() or '127.0.0.1')
    parser.add_argument('--port', type=int, default=os.getenv('MONITOR_PORT', '8765'))
    parser.add_argument('--interval', type=int, default=os.getenv('MONITOR_INTERVAL', '15'))
    parser.add_argument('--data-dir', default=os.getenv('MONITOR_DATA_DIR', '').strip() or str(ROOT / 'data'))
    parser.add_argument('--no-browser', action='store_true',
                        default=os.getenv('MONITOR_NO_BROWSER', '').strip().lower() in ('1', 'true', 'yes'))
    args = parser.parse_args(argv)
    args.host = args.host.strip()
    if not args.host:
        parser.error('host 不能为空')
    args.data_dir = args.data_dir.strip()
    if not args.data_dir:
        parser.error('data-dir 不能为空')
    args.data_dir = Path(args.data_dir)
    if args.data_dir.exists() and not args.data_dir.is_dir():
        parser.error('data-dir 必须是目录路径')
    if not 1 <= args.port <= 65535:
        parser.error('port 必须为 1 至 65535 的整数')
    if not 1 <= args.interval <= 86400:
        parser.error('interval 必须为 1 至 86400 的整数')
    return args


def main():
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    clock = SystemClock()
    store = MonitorStore(args.data_dir)
    store.init(cutoff=clock.now())
    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        server.monitor = m = Monitor(args.interval, store, clock=clock)

        def shutdown(signum, frame):
            m.stop()

        signal.signal(signal.SIGINT, shutdown)
        signal.signal(signal.SIGTERM, shutdown)
        server.timeout = .25
        worker = threading.Thread(target=m.run, daemon=True)
        worker.start()
        url = f'http://{args.host}:{server.server_port}'
        print(url, flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            while not m.stop_event.is_set():
                server.handle_request()
        finally:
            m.stop()
            server.server_close()
            deadline = time.monotonic() + 8
            worker.join(8)
            if m.t1_thread:
                m.t1_thread.join(max(0, deadline - time.monotonic()))


if __name__ == '__main__':
    main()
