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
import zipfile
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
        ev('document.getElementById("helpFab").click()')
        check('help reopens from fab', ev('document.body.classList.contains("help-open")'))
        ev('document.dispatchEvent(new KeyboardEvent("keydown",{key:"Escape"}))')
        check('Escape closes help page', not ev('document.body.classList.contains("help-open")'))
        check('theme toggle switches dark class', ev('(function(){var b=document.getElementById("themeBtn");var before=document.body.classList.contains("dark");b.click();var after=document.body.classList.contains("dark");if(after!==before)b.click();return after!==before;})()'))
        check('dark theme keeps tabs and help diagrams readable', ev('(function(){var body=document.body,b=document.getElementById("themeBtn"),was=body.classList.contains("dark");if(!was)b.click();var tab=getComputedStyle(document.querySelector(".tab:not(.active)")).color;var svg=document.querySelector("#helpPage svg");var sbg=svg?getComputedStyle(svg).backgroundColor:"";var ok=tab!=="rgb(0, 0, 0)" && tab!==getComputedStyle(body).backgroundColor && (sbg==="rgb(255, 255, 255)"||sbg==="rgba(255, 255, 255, 1)");if(!was)b.click();return ok;})()'))
        check('footer shows app version', ev('document.getElementById("appVer").textContent.trim().length') > 0)
        check('manual mail editor controls present',
              ev('!!document.getElementById("composeBtn") && !!document.getElementById("mailOverlay") && !!document.getElementById("meFileList") && !!document.getElementById("mePickRecipient") && !!document.getElementById("mePickWhich")'))

        # --- core logic: headers, comments, health, EML helpers (synthetic) ---
        core = json.loads(ev('''(function(){
          var ser='1234'.repeat(2);
          var reg=buildRegistry([{name:'S',rows:[
            ['№','Абонент','Серийный номер','название файла','Сбыт','Потребитель','Примечание'],
            ['1','Org',ser,'f_'+(2000+26)+'-03-01_03-31.xlsx','u@example.com','c@example.com','note']
          ]}],'S');
          var row=reg.rows[0];
          var bad=buildRegistry([{name:'S',rows:[['Абонент','Серийный номер'],['Org',ser]]}],'S');
          var health=registryHealth([
            {r:2,serials:[ser],sbyt:'u@example.com',consumer:'',uchmail:'',extras:[]},
            {r:3,serials:[ser],sbyt:'test@example.com',consumer:'нет',uchmail:'',extras:[]}
          ]);
          var cyr='Ж'.repeat(100);
          var ew=encWord(cyr);
          var ewLines=ew.split('\\r\\n ');
          function dec(w){ var b=w.replace(/^=\\?UTF-8\\?B\\?/,'').replace(/\\?=$/,''); return new TextDecoder().decode(Uint8Array.from(atob(b),function(c){return c.charCodeAt(0);})); }
          var emoji='😀'.repeat(20);
          var ewe=encWord(emoji);
          var eweLines=ewe.split('\\r\\n ');
          var bw=b64wrap('A'.repeat(160));
          var eml=buildEml({to:Array.from({length:10},function(_,i){return 'user'+i+'@example.com';}),subject:'Subject test',body:'hello',from:'Org <u@example.com>\\r\\nBcc: x@example.com',files:[{name:'f.xlsx',data:new Uint8Array([1,2,3])}],testMode:true,originalTo:['u0@example.com']});
          var o1={r:2,serials:[ser],fname:'a',abonent:'Org',sbyt:'u@example.com',consumer:'',uchmail:'',extras:[],notes:[],serialRaw:ser,num:'1',uch:'',type:''};
          var o2={r:3,serials:[],fname:'manual',abonent:'Org2',sbyt:'u@example.com',consumer:'',uchmail:'',extras:[],notes:[],serialRaw:'',num:'2',uch:'',type:''};
          var ovRes=matchAll(['x_'+ser+'.xlsx'],[o1,o2]);
          var ovBefore=ovRes.rowsWithoutFile.length;
          var ovKey='x_'+ser+'.xlsx', ovMap={};
          ovMap[ovKey]={r:3};
          applyOverrides(ovRes,[o1,o2],ovMap);
          var ovOk=ovBefore===1 && ovRes.rowsWithoutFile.length===1 && ovRes.rowsWithoutFile[0].r===2 && ovRes.pairs[0].candidates[0].row.r===3 && ovRes.pairs[0].candidates[0].method==='вручную' && ovRes.pairs[0].override===true;
          return JSON.stringify({
            num:row.num,
            numNotes:(row.notes||[]).filter(function(x){return /^A:/.test(x);}).length,
            notes:row.notes,
            badNum:bad.rows[0].num,
            dup:health.duplicates.length, susp:health.suspicious.length, badAddr:health.badAddresses.length,
            ewMax:Math.max.apply(null,ewLines.map(function(x){return x.length;})),
            cyrOk:ewLines.map(dec).join('')===cyr,
            emojiMax:Math.max.apply(null,eweLines.map(function(x){return x.length;})),
            emojiOk:eweLines.map(dec).join('')===emoji,
            b64trail:/\\r\\n$/.test(bw),
            b64lines:bw.split('\\r\\n').map(function(x){return x.length;}),
            emlUnsent:eml.indexOf('X-Unsent: 1')>=0,
            emlFromInject:eml.indexOf('\\r\\nBcc:')<0,
            emlHasTo:eml.indexOf('To: user0@example.com')>=0,
            malformed:(xmlParse('<?xml').children.length===0 && xmlParse('<!--x').children.length===0 && xmlParse('<![CDATA[x').children.length===0)
            ,ovOk:ovOk
          });
        })()'''))
        check('core: header № maps to row num, no A-column notes',
              core['num'] == '1' and core['numNotes'] == 0 and core['notes'] == ['G: note'], str(core))
        check('core: sheet without № has empty num', core['badNum'] == '', str(core['badNum']))
        check('core: registry health finds duplicates, test address, text instead of email',
              [core['dup'], core['susp'], core['badAddr']] == [1, 2, 1], str(core))
        check('core: encoded-word <=75 chars and round-trips (incl. emoji)',
              core['ewMax'] <= 75 and core['cyrOk'] and core['emojiMax'] <= 75 and core['emojiOk'],
              f"{core['ewMax']}/{core['cyrOk']}/{core['emojiMax']}/{core['emojiOk']}")
        check('core: base64 wrap <=76 and no trailing CRLF',
              core['b64trail'] is False and max(core['b64lines']) <= 76, str(core['b64lines']))
        check('core: EML keeps X-Unsent, folds To and blocks header injection',
              core['emlUnsent'] and core['emlFromInject'] and core['emlHasTo'], str(core))
        check('core: malformed XML terminates safely', core['malformed'])
        check('core: manual override rewires pair and recomputes rows without file', core['ovOk'], str(core))

        # --- period summary (pure logic, synthetic names) ---
        per = json.loads(ev('''(function(){
          var y=String(2000+26), y2=String(2000+27);
          var a='a_'+y+'-03-01_03-31.xlsx', b='b_'+y+'-03-01_03-31.xlsx';
          var c='c_'+y2+'-04-01_04-30.xlsx', d='d_manual.xlsx';
          var one=summarizePeriods([a,b,d]);
          var mix=summarizePeriods([a,c]);
          var none=summarizePeriods([d,d]);
          return JSON.stringify({
            one:[one.mixed,one.known.length,one.unknownCount,one.list[0].count],
            mix:[mix.mixed,mix.known.length,mix.unknownCount],
            none:[none.mixed,none.known.length,none.unknownCount]
          });
        })()'''))
        check('periods: one period + unknown file not mixed', per['one'] == [False, 1, 1, 2], str(per['one']))
        check('periods: mixed periods detected', per['mix'] == [True, 2, 0], str(per['mix']))
        check('periods: no period is unknown, not mixed', per['none'] == [False, 0, 2], str(per['none']))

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

            def _period(fn):
                m = re.search(r'_(\d{4}-\d{2}-\d{2}[_-]\d{2}-\d{2})\.xlsx$', fn, re.I)
                return m.group(1) if m else ''

            file_periods = {_period(os.path.basename(f)) for f in files}
            mixed_periods = len({p for p in file_periods if p}) > 1
            unknown_period = '' in file_periods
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
            check('period chip: mixed flag matches archive',
                  ev('document.getElementById("chipPeriod").classList.contains("bad")') == mixed_periods)
            check('default tab is mail (by consumers)', ev('document.querySelector(".tab.active").getAttribute("data-tab")') == 'mail')
            check('mail tab shows recipient groups', ev('document.querySelectorAll("#tableWrap tbody tr").length') > 0)
            per_rec = json.loads(ev('''(function(){
              var rows=Array.from(document.querySelectorAll("#tableWrap tbody tr"));
              var seen={}, bad=0, emails=0, multiFile=0;
              rows.forEach(function(r){
                var txt=r.children[0]?r.children[0].textContent.trim():"";
                var em=txt.match(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}/g)||[];
                if(em.length!==1) bad++;
                var key=(em[0]||"").toLowerCase();
                if(key){ if(seen[key]) bad++; seen[key]=1; emails++; }
                var n=r.querySelector("td.num");
                if(n && parseInt(n.textContent,10)>1) multiFile++;
              });
              var active=document.querySelector("#mailModePicker .modebtn.active");
              return JSON.stringify({mode:active?active.getAttribute("data-mailmode"):"",rows:rows.length,bad:bad,emails:emails,multiFile:multiFile});
            })()'''))
            check('default mail mode: one letter per recipient',
                  per_rec['mode'] == 'recipient' and per_rec['rows'] > 0
                  and per_rec['bad'] == 0 and per_rec['emails'] == per_rec['rows'],
                  str(per_rec))
            modes = json.loads(ev('''(function(){
              var btns=Array.from(document.querySelectorAll("#mailModePicker [data-mailmode]"));
              var out={opts:btns.map(function(b){ return b.getAttribute("data-mailmode"); }),captions:true};
              out.opts.forEach(function(m){
                var b=btns.filter(function(x){ return x.getAttribute("data-mailmode")===m; })[0];
                b.click();
                out[m]=document.querySelectorAll("#tableWrap tbody tr").length;
                var cap=document.getElementById("mailModeCaption");
                out.captions=out.captions && !!cap && cap.getAttribute("data-mode")===m && b.classList.contains("active");
              });
              return JSON.stringify(out);
            })()'''))
            check('mail modes switch the table (row / recipients / recipient)',
                  modes['opts'] == ['row','recipients','recipient'] and modes['captions']
                  and modes['row'] > 0 and modes['recipients'] > 0 and modes['recipient'] > 0,
                  str(modes))
            ev('document.querySelector(\'[data-tab="registry"]\').click()')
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
            check('dashboard: period alert matches archive',
                  (ev('document.querySelectorAll("#dashPeriodIssue .period-alert").length') > 0) == (mixed_periods or unknown_period))
            check('dashboard has CSV export button', ev('!!document.getElementById("dashExport")'))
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
                # editable mail: open from a pair that has recipients, pick files for one recipient
                opened = ev('(function(){var b=Array.from(document.querySelectorAll("#tableWrap [data-editpair]")).find(function(x){return x.parentElement.querySelector("[data-mail]");}); if(!b) return false; b.click(); return getComputedStyle(document.getElementById("mailOverlay")).display==="flex";})()')
                check('mail editor opens from pair', opened)
                edit_pref = json.loads(ev('''(function(){return JSON.stringify({
                  to:document.getElementById("meTo").value,
                  sel:document.querySelectorAll("#meFileList [data-mefile]:checked").length,
                  subj:document.getElementById("meSubject").value,
                  text:document.getElementById("meText").value
                });})()'''))
                check('mail editor prefilled with pair recipients and files',
                      '@' in edit_pref['to'] and edit_pref['sel'] >= 1 and len(edit_pref['subj']) > 0 and len(edit_pref['text']) > 0,
                      str(edit_pref)[:200])
                picked = json.loads(ev('''(function(){
                  var toEl=document.getElementById("meTo");
                  var email=document.getElementById("mePickWhich").value||toEl.value.split(",")[0].trim();
                  toEl.value=email;
                  toEl.dispatchEvent(new Event("input"));
                  document.getElementById("meClearAll").click();
                  document.getElementById("mePickRecipient").click();
                  return JSON.stringify({email:email,sel:document.querySelectorAll("#meFileList [data-mefile]:checked").length});
                })()'''))
                check('mail editor picks files for a specific recipient',
                      picked['sel'] >= 1 and '@' in str(picked['email']), str(picked))
                ev('document.getElementById("meClose").click()')
                ev('document.getElementById("composeBtn").click()')
                edit_all = int(ev('document.querySelectorAll("#meFileList [data-mefile]").length'))
                check('manual mail editor lists all archive files', edit_all == len(files), f'{edit_all} vs {len(files)}')
                sel_name = ev('''(function(){
                  document.getElementById("meClearAll").click();
                  var toEl=document.getElementById("meTo");
                  toEl.value="user@example.com";
                  toEl.dispatchEvent(new Event("input"));
                  document.getElementById("meSubject").value="Edited subject";
                  document.getElementById("meText").value="Edited body text";
                  var cb=document.querySelector("#meFileList [data-mefile]");
                  cb.checked=true;
                  cb.dispatchEvent(new Event("change",{bubbles:true}));
                  return cb.getAttribute("data-mefile");
                })()''')
                before_dl = set(os.listdir(dl))
                ev('document.getElementById("meBuildBtn").click()')
                edited_eml = None
                deadline = time.time() + 60
                while time.time() < deadline and edited_eml is None:
                    time.sleep(0.5)
                    for f in os.listdir(dl):
                        if f.endswith('.eml') and f not in before_dl:
                            edited_eml = os.path.join(dl, f)
                            break
                check('edited .eml downloaded', edited_eml is not None)
                if edited_eml:
                    emsg = email.message_from_bytes(open(edited_eml, 'rb').read())
                    subj = str(email.header.make_header(email.header.decode_header(emsg['Subject'])))
                    check('edited .eml keeps test mode and custom subject',
                          str(emsg['To']) == 'test' and str(emsg['X-Unsent']) == '1'
                          and 'user@example.com' in str(emsg['X-Original-To'])
                          and 'Edited subject' in subj,
                          f'{emsg["To"]} | {emsg["X-Original-To"]} | {subj}')
                    eatts = [att_info(p) for p in emsg.walk() if p.get_filename()]
                    sel_path = next((f for f in files if os.path.basename(f) == sel_name), None)
                    ok_edited = (len(eatts) == 1 and sel_path is not None
                                 and eatts[0][0] == os.path.basename(sel_path)
                                 and hashlib.sha256(eatts[0][1]).hexdigest() == hashlib.sha256(open(sel_path, 'rb').read()).hexdigest())
                    check('edited .eml attachment equals selected file', ok_edited,
                          f'{len(eatts)} / {sel_name}')
                # filtered bulk export: search narrows the mail list and the ZIP
                flt = json.loads(ev('''(function(){
                  document.querySelector('[data-tab="mail"]').click();
                  var row=Array.from(document.querySelectorAll("#tableWrap tbody tr")).find(function(r){
                    var n=r.querySelector("td.num");
                    var a=r.children[1]&&r.children[1].firstChild?r.children[1].firstChild.textContent.trim():"";
                    return n && n.textContent.trim()==="1" && a && a!=="(не указан)" && a.length>2;
                  });
                  var q=row&&row.children[1].firstChild?row.children[1].firstChild.textContent.trim():"";
                  var s=document.getElementById("search");
                  s.value=q; s.dispatchEvent(new Event("input"));
                  return JSON.stringify({q:q,visible:document.querySelectorAll("#tableWrap tbody tr").length});
                })()'''))
                before_zip = set(os.listdir(dl))
                ev('document.getElementById("zipGroupsBtn").click()')
                zpath = None
                deadline = time.time() + 90
                while time.time() < deadline and zpath is None:
                    time.sleep(0.5)
                    for f in os.listdir(dl):
                        if f.endswith('.zip') and f not in before_zip:
                            zpath = os.path.join(dl, f)
                            break
                check('filtered consumer ZIP downloaded', zpath is not None and flt['visible'] > 0)
                if zpath:
                    with zipfile.ZipFile(zpath) as zf:
                        names = [n for n in zf.namelist() if n.endswith('.eml')]
                    check('filtered ZIP contains only found groups',
                          len(names) == flt['visible'] and len(names) > 0,
                          f"{len(names)} vs {flt['visible']} ({flt['q'][:40]})")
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
