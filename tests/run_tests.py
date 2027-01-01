#!/usr/bin/env python3
"""MeterMail — end-to-end tests in headless Chrome via CDP (standard library only).

Run:
    python3 tests/run_tests.py
    python3 tests/run_tests.py --app /path/MeterMail.html --registry /path/registry.xlsx --archive /path/archive

The tests never commit anything and never send data over the network: Chrome runs
locally with a temporary profile and all files are read from disk. When the data
(registry/archive) is not found, data-dependent checks are skipped and structural
checks still run.
"""
import argparse
import base64
import email
import email.header
import email.utils
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote
from urllib.request import urlopen

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def find_chrome():
    candidates = [
        '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        '/Applications/Chromium.app/Contents/MacOS/Chromium',
        '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
        shutil.which('google-chrome'),
        shutil.which('google-chrome-stable'),
        shutil.which('chromium'),
        shutil.which('chromium-browser'),
        shutil.which('msedge'),
        r'C:\Program Files\Google\Chrome\Application\chrome.exe',
        r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
        os.path.expandvars(r'%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe'),
        r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
    ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return None


def find_data():
    data = os.path.join(ROOT, 'data')
    reg, arc = None, None
    if os.path.isdir(data):
        for f in sorted(os.listdir(data)):
            if f.lower().endswith('.xlsx') and not f.startswith('~$'):
                reg = os.path.join(data, f)
                break
        cand = os.path.join(data, 'archive')
        if os.path.isdir(cand):
            arc = cand
    return reg, arc


class WS:
    """Minimal CDP WebSocket client (stdlib)."""

    def __init__(self, url):
        rest = url.split('://', 1)[1]
        hostport, path = rest.split('/', 1)
        host, port = hostport.split(':')
        self.sock = socket.create_connection((host, int(port)), timeout=60)
        self.sock.settimeout(1.0)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f'GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nUpgrade: websocket\r\n'
               f'Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n')
        self.sock.sendall(req.encode())
        resp = b''
        while b'\r\n\r\n' not in resp:
            resp += self.sock.recv(4096)
        head, _, rest = resp.partition(b'\r\n\r\n')
        assert b'101' in head.split(b'\r\n')[0], head[:200]
        self.buf = rest
        self.mid = 0
        self.events = []

    def send(self, obj):
        data = json.dumps(obj).encode()
        mask = os.urandom(4)
        header = bytearray([0x81])
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack('>H', n)
        else:
            header.append(0x80 | 127)
            header += struct.pack('>Q', n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + mask + masked)

    def recv(self):
        while True:
            if len(self.buf) >= 2:
                b1, b2 = self.buf[0], self.buf[1]
                op = b1 & 0x0f
                ln = b2 & 0x7f
                off = 2
                complete = True
                if ln == 126:
                    if len(self.buf) >= 4:
                        ln = struct.unpack('>H', self.buf[2:4])[0]
                        off = 4
                    else:
                        complete = False
                elif ln == 127:
                    if len(self.buf) >= 10:
                        ln = struct.unpack('>Q', self.buf[2:10])[0]
                        off = 10
                    else:
                        complete = False
                if complete and len(self.buf) >= off + ln:
                    payload = self.buf[off:off + ln]
                    self.buf = self.buf[off + ln:]
                    if op == 8:
                        raise ConnectionError('ws close')
                    if op == 9:
                        self.sock.sendall(bytes([0x8A, 0x80]) + os.urandom(4))
                        continue
                    if op in (1, 2, 0):
                        return json.loads(payload.decode())
                    continue
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                return None
            if not chunk:
                raise ConnectionError('ws closed')
            self.buf += chunk

    def cmd(self, method, params=None, session=None, timeout=90):
        self.mid += 1
        mid = self.mid
        msg = {'id': mid, 'method': method, 'params': params or {}}
        if session:
            msg['sessionId'] = session
        self.send(msg)
        deadline = time.time() + timeout
        while time.time() < deadline:
            m = self.recv()
            if m is None:
                continue
            if m.get('id') == mid:
                if 'error' in m:
                    raise RuntimeError(f'{method}: {m["error"]}')
                return m.get('result', {})
            self.events.append(m)
        raise TimeoutError(method)


def att_info(part):
    """Attachment name (RFC 2231) and bytes."""
    name = None
    for k, v in (part.get_params(header='content-disposition') or []):
        if k == 'filename' and isinstance(v, tuple):
            name = email.utils.collapse_rfc2231_value(v)
    if name is None:
        name = part.get_filename()
    return name, part.get_payload(decode=True)


def main():
    ap = argparse.ArgumentParser(description='MeterMail E2E tests')
    ap.add_argument('--app', default=os.path.join(ROOT, 'MeterMail.html'))
    ap.add_argument('--registry', default=None)
    ap.add_argument('--archive', default=None)
    args = ap.parse_args()

    chrome = find_chrome()
    if not chrome:
        print('FAIL: Chrome/Chromium/Edge not found')
        return 2
    if not os.path.exists(args.app):
        print(f'FAIL: app not found: {args.app}')
        return 2
    reg, arc = args.registry, args.archive
    if reg is None or arc is None:
        dreg, darc = find_data()
        reg = reg or dreg
        arc = arc or darc

    results = []

    def check(name, ok, detail=''):
        results.append((name, bool(ok), detail))
        print(('PASS' if ok else 'FAIL') + f'  {name}' + (f'  [{detail}]' if detail and not ok else ''))

    tmp = tempfile.mkdtemp(prefix='metermail_test_')
    dl = os.path.join(tmp, 'dl')
    os.makedirs(dl)
    profile = os.path.join(tmp, 'profile')
    proc = None
    try:
        # Test copy: plain multi-input instead of webkitdirectory (CDP cannot pick
        # folders); FS Access API disabled — the fallback path is exercised.
        src = open(args.app, encoding='utf-8').read()
        copy = src.replace('<input type="file" id="dirInput" webkitdirectory multiple>',
                           '<input type="file" id="dirInput" multiple>')
        copy = copy.replace('<script id="core">',
                            '<script>window.showDirectoryPicker=undefined;window.showOpenFilePicker=undefined;</script>\n<script id="core">', 1)
        app_copy = os.path.join(tmp, 'app.html')
        open(app_copy, 'w', encoding='utf-8').write(copy)

        proc = subprocess.Popen([
            chrome, '--headless', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage', '--no-first-run',
            '--no-default-browser-check', '--disable-breakpad',
            '--remote-debugging-port=0', f'--user-data-dir={profile}',
            '--allow-file-access-from-files', 'about:blank',
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

        port = None
        deadline = time.time() + 20
        while time.time() < deadline and port is None:
            try:
                port = int(open(os.path.join(profile, 'DevToolsActivePort')).readline().strip())
            except Exception:
                time.sleep(0.3)
        if port is None:
            print('FAIL: Chrome did not start (DevToolsActivePort)')
            return 2
        ws_url = None
        deadline = time.time() + 15
        while time.time() < deadline and not ws_url:
            try:
                ws_url = json.load(urlopen(f'http://127.0.0.1:{port}/json/version', timeout=2))['webSocketDebuggerUrl']
            except Exception:
                time.sleep(0.3)
        if not ws_url:
            print('FAIL: CDP not reachable')
            return 2
        ws = WS(ws_url)
        ws.cmd('Browser.setDownloadBehavior', {'behavior': 'allow', 'downloadPath': dl, 'eventsEnabled': True})
        tgt = ws.cmd('Target.createTarget', {'url': 'file://' + quote(app_copy)})
        S = ws.cmd('Target.attachToTarget', {'targetId': tgt['targetId'], 'flatten': True})['sessionId']
        ws.cmd('Runtime.enable', session=S)
        ws.cmd('DOM.enable', session=S)
        ws.cmd('Page.enable', session=S)
        ws.cmd('Page.setInterceptFileChooserDialog', {'enabled': True}, session=S)

        def ev(expr):
            r = ws.cmd('Runtime.evaluate', {'expression': expr, 'returnByValue': True, 'awaitPromise': True}, session=S)
            if 'exceptionDetails' in r:
                raise RuntimeError('page exception: ' + json.dumps(r['exceptionDetails'])[:300])
            return r.get('result', {}).get('value')

        for _ in range(100):
            if ev('document.readyState') == 'complete':
                break
            time.sleep(0.2)

        # --- structural checks ---
        check('page title is MeterMail', ev('document.title') == 'MeterMail')
        check('CSP meta present', ev('!!document.querySelector(\'meta[http-equiv="Content-Security-Policy"]\')'))
        check('default test address is test', ev('document.getElementById("testAddress").value') == 'test')
        ev('document.getElementById("menuBtn").click()')
        items = ev('Array.from(document.querySelectorAll(".drawer-item")).map(b=>b.textContent.trim())')
        check('menu order', items == ['🏠 Стартовая страница', '📋 Основная таблица', '🚨 Дашборд проблем', '📖 Инструкция', '⟳ Обновить'], str(items))
        ev('document.getElementById("drawerClose").click()')
        ev('document.getElementById("helpFab").click()')
        check('help: 8 steps', ev('document.querySelectorAll("#helpPage .help-step").length') == 8)
        check('help: 6 diagrams', ev('document.querySelectorAll("#helpPage svg").length') == 6)
        help_emails = ev('JSON.stringify((document.getElementById("helpPage").textContent.match(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}/g)||[]))')
        he = json.loads(help_emails)
        check('help: only example emails', all(re.search(r'@example\.(com|ru)$', x) for x in he), str(he))
        ev('document.getElementById("helpBack").click()')

        # --- CSP: network is forbidden ---
        viol = ev('''(async function(){
          var v=[];
          document.addEventListener('securitypolicyviolation',function(e){ v.push(e.violatedDirective); });
          try{ await fetch('https://example.com/a'); }catch(e){}
          try{ var x=new XMLHttpRequest(); x.open('GET','https://example.com/b'); x.send(); }catch(e){}
          try{ new WebSocket('wss://example.com/c'); }catch(e){}
          try{ navigator.sendBeacon('https://example.com/d','x'); }catch(e){}
          var i=new Image(); i.src='https://example.com/p.png';
          await new Promise(r=>setTimeout(r,400));
          return JSON.stringify(v);
        })()''')
        vv = json.loads(viol)
        check('CSP blocks fetch/XHR/WS/beacon/img', vv.count('connect-src') == 4 and 'img-src' in vv, str(vv))

        # --- data-dependent checks ---
        if reg and arc and os.path.exists(reg) and os.path.isdir(arc):
            files = sorted(os.path.join(arc, f) for f in os.listdir(arc)
                           if f.lower().endswith('.xlsx') and not f.startswith('~$'))
            doc = ws.cmd('DOM.getDocument', session=S)
            n = ws.cmd('DOM.querySelector', {'nodeId': doc['root']['nodeId'], 'selector': '#regInput'}, session=S)
            ws.cmd('DOM.setFileInputFiles', {'files': [reg], 'nodeId': n['nodeId']}, session=S)
            for _ in range(150):
                if ev('document.getElementById("regViewBtn").disabled') is False:
                    break
                time.sleep(0.2)
            check('registry parsed', ev('document.getElementById("regViewBtn").disabled') is False)
            n = ws.cmd('DOM.querySelector', {'nodeId': doc['root']['nodeId'], 'selector': '#dirInput'}, session=S)
            ws.cmd('DOM.setFileInputFiles', {'files': files, 'nodeId': n['nodeId']}, session=S)
            for _ in range(200):
                if ev('document.getElementById("stFiles").textContent') == str(len(files)):
                    break
                time.sleep(0.2)
            matched = int(ev('document.getElementById("stMatched").textContent'))
            unmatched = int(ev('document.getElementById("stUnmatched").textContent'))
            stfiles = int(ev('document.getElementById("stFiles").textContent'))
            strows = int(ev('document.getElementById("stRows").textContent'))
            check('all files accounted (matched + unmatched)', matched + unmatched == stfiles == len(files),
                  f'{matched}+{unmatched} vs {stfiles}/{len(files)}')
            check('most files matched', matched >= max(1, int(len(files) * 0.9)), str(matched))
            check('default tab is registry', ev('document.querySelector(".tab.active").getAttribute("data-tab")') == 'registry')
            check('registry table = all rows', ev('document.querySelectorAll("#tableWrap tbody tr:not(.grouprow)").length') == strows)
            ev('document.querySelector(\'[data-tab="pairs"]\').click()')
            check('pairs table = all files', ev('document.querySelectorAll("#tableWrap tbody tr:not(.grouprow)").length') == stfiles)
            # type grouping builds without a brand dictionary
            ev('var g=document.getElementById("groupBy"); g.value="type"; g.dispatchEvent(new Event("change"));')
            groups = ev('document.querySelectorAll("#tableWrap tr.grouprow").length')
            check('type grouping builds', groups >= 2, str(groups))
            ev('var g=document.getElementById("groupBy"); g.value=""; g.dispatchEvent(new Event("change"));')
            # dashboard
            ev('document.getElementById("menuBtn").click()')
            ev('document.getElementById("miDash").click()')
            check('dashboard opens', ev('document.body.classList.contains("dash-open")'))
            check('dashboard chips non-empty', ev('document.getElementById("dashChips").textContent.trim().length') > 0)
            ev('document.getElementById("dashBack").click()')
            # refresh must not open file pickers
            ev('document.getElementById("menuBtn").click()')
            ev('document.getElementById("miRefresh").click()')
            time.sleep(2)
            choosers = [e for e in ws.events if e.get('method') == 'Page.fileChooserOpened']
            check('refresh opens no file chooser', len(choosers) == 0, str(len(choosers)))
            check('matches preserved after refresh', int(ev('document.getElementById("stMatched").textContent')) == matched)
            # mail in test mode
            ev('var c=document.getElementById("testMode"); c.checked=true; c.dispatchEvent(new Event("change"));')
            ev('document.querySelector("#tableWrap [data-mail]").click()')
            eml = None
            deadline = time.time() + 60
            while time.time() < deadline and eml is None:
                time.sleep(1)
                for f in os.listdir(dl):
                    if f.endswith('.eml'):
                        eml = os.path.join(dl, f)
                        break
            check('.eml downloaded', eml is not None)
            if eml:
                msg = email.message_from_bytes(open(eml, 'rb').read())
                check('To = test (test mode)', str(msg['To']) == 'test', str(msg['To']))
                check('X-Unsent: 1 (draft)', str(msg['X-Unsent']) == '1')
                check('X-Original-To preserved', bool(msg['X-Original-To']))
                atts = [att_info(p) for p in msg.walk() if p.get_filename()]
                check('attachment present', len(atts) >= 1)
                hashes = {}
                for f in files:
                    hashes[hashlib.sha256(open(f, 'rb').read()).hexdigest()] = os.path.basename(f)
                ok_bytes = all(hashlib.sha256(d).hexdigest() in hashes for _, d in atts)
                ok_names = all(hashes.get(hashlib.sha256(d).hexdigest()) == n for n, d in atts)
                check('attachments byte-identical to originals', ok_bytes)
                check('attachment names match originals', ok_names)
        else:
            print('SKIP: data (registry/archive) not found — data checks skipped')

        exc = [e for e in ws.events if e.get('method') == 'Runtime.exceptionThrown']
        check('no JS exceptions', len(exc) == 0, json.dumps(exc)[:300])
    except Exception as e:
        check('run without errors', False, repr(e))
    finally:
        if proc:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                proc.terminate()
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [r for r in results if not r[1]]
    print(f'\nResult: {len(results) - len(failed)}/{len(results)} PASS')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
