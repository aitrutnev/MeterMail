#!/usr/bin/env python3
"""MeterMail anonymity audit — RULE 0 in AGENTS.md (zero tolerance).

Scans every file that is tracked or would be committed (git ls-files + untracked
non-ignored files) for data specific to the user. Standard library only, no
browser, no network.

Generic rules (no dictionary needed):
  - emails on non-tutorial domains (only example.com/.ru/.org/.net allowed);
  - serial-like literals (8+ digits) except technical constants;
  - recent calendar years (201x/202x) and DD.MM.YYYY dates;
  - contract-like and feeder-like identifiers;
  - locality of the app: no network APIs, CSP meta present, no external resources.

Optional LOCAL denylist: docs/anonymity_denylist.txt (gitignored, one term per
line, '#' comments). Adds names/places/organizations/brands that cannot be
detected generically. The denylist itself must NEVER be committed.

Run:  python3 tests/test_anonymity.py
Exit: 0 clean, 1 violations found, 2 environment error.
"""
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, 'MeterMail.html')
DENYLIST = os.path.join(ROOT, 'docs', 'anonymity_denylist.txt')

ALLOWED_EMAIL_DOMAINS = ('example.com', 'example.ru', 'example.org', 'example.net', 'profiles.local', 'localhost')
ALLOWED_LONG_NUMBERS = {'86400000', '12345678', '87654321'}  # ms/day, tutorial serials
TEXT_EXT = {'.html', '.py', '.md', '.yml', '.yaml', '.json', '.txt', '.js', '.css', '.gitignore', '.cfg', '.toml'}

EMAIL_RE = re.compile(r'[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})')
HEX_RE = re.compile(r'0x[0-9a-fA-F]+')
LONG_NUM_RE = re.compile(r'(?<!\d)\d{8,}(?!\d)')
YEAR_RE = re.compile(r'(?<!\d)20[12]\d(?!\d)')
DATE_RE = re.compile(r'\d{2}\.\d{2}\.20\d\d')
CONTRACT_RE = re.compile(r'ЭСК-\d|ЭИ\d{4}|\d{3,}э[А-Яа-яA-Z]', re.I)
FEEDER_RE = re.compile(r'ф\.\d{2,}')
NETWORK_RE = re.compile(r'\bfetch\s*\(|XMLHttpRequest|WebSocket|sendBeacon|EventSource|\bimport\s*\(|importScripts|serviceWorker|https?://|<link\b|<iframe\b|<form\b|window\.open|postMessage|@import|new\s+Image|\beval\s*\(')


def repo_files():
    try:
        tracked = subprocess.run(['git', '-C', ROOT, 'ls-files'], capture_output=True, text=True, check=True).stdout.splitlines()
        untracked = subprocess.run(['git', '-C', ROOT, 'ls-files', '--others', '--exclude-standard'],
                                   capture_output=True, text=True, check=True).stdout.splitlines()
        files = sorted(set(tracked + untracked))
        return [os.path.join(ROOT, f) for f in files if f]
    except Exception:
        # fallback without git: known publishable files only (data/ and docs/ excluded)
        out = []
        for name in ('MeterMail.html', 'README.md', 'AGENTS.md'):
            p = os.path.join(ROOT, name)
            if os.path.exists(p):
                out.append(p)
        for sub in ('tests', '.github/workflows'):
            d = os.path.join(ROOT, sub)
            for base, _, names in os.walk(d):
                for n in names:
                    out.append(os.path.join(base, n))
        return out


def read_text(path):
    if os.path.splitext(path)[1].lower() not in TEXT_EXT and os.path.basename(path) != '.gitignore':
        return None
    try:
        return open(path, encoding='utf-8').read()
    except (UnicodeDecodeError, OSError):
        return None


def load_denylist():
    terms = []
    if os.path.exists(DENYLIST):
        for line in open(DENYLIST, encoding='utf-8'):
            line = line.strip()
            if line and not line.startswith('#'):
                terms.append(line)
    return terms


def main():
    violations = []

    def report(rule, path, lineno, snippet):
        rel = os.path.relpath(path, ROOT)
        violations.append((rule, rel, lineno, snippet))

    files = repo_files()
    if not files:
        print('FAIL: no files to scan')
        return 2
    denylist = load_denylist()
    print(f'Scanning {len(files)} publishable files; local denylist: {len(denylist)} terms'
          + ('' if denylist else ' (absent — generic rules only)'))

    for path in files:
        text = read_text(path)
        if text is None:
            continue
        masked = HEX_RE.sub('0xH', text)
        lines = masked.split('\n')
        raw_lines = text.split('\n')
        for i, line in enumerate(lines):
            raw = raw_lines[i] if i < len(raw_lines) else line
            for m in EMAIL_RE.finditer(line):
                dom = m.group(1).lower()
                if dom not in ALLOWED_EMAIL_DOMAINS:
                    report('email on non-tutorial domain', path, i + 1, raw.strip()[:100])
            for m in LONG_NUM_RE.finditer(line):
                if m.group(0) not in ALLOWED_LONG_NUMBERS:
                    report('serial-like literal (8+ digits)', path, i + 1, raw.strip()[:100])
            for m in YEAR_RE.finditer(line):
                report('year from user data range', path, i + 1, raw.strip()[:100])
            for m in DATE_RE.finditer(line):
                report('DD.MM.YYYY date', path, i + 1, raw.strip()[:100])
            for m in CONTRACT_RE.finditer(line):
                report('contract-like identifier', path, i + 1, raw.strip()[:100])
            for m in FEEDER_RE.finditer(line):
                report('feeder-like identifier', path, i + 1, raw.strip()[:100])
            low = raw.lower()
            for term in denylist:
                if term.lower() in low:
                    report(f'denylist term "{term}"', path, i + 1, raw.strip()[:100])

    # locality of the app (static)
    app = read_text(APP)
    if app is None:
        print('FAIL: app file not readable')
        return 2
    if 'Content-Security-Policy' not in app:
        report('CSP meta missing', APP, 0, '')
    if "connect-src 'none'" not in app:
        report("CSP connect-src 'none' missing", APP, 0, '')
    for i, line in enumerate(app.split('\n')):
        if NETWORK_RE.search(line):
            report('network API / external resource in app', APP, i + 1, line.strip()[:100])

    if violations:
        print(f'\nFAIL: {len(violations)} violation(s)')
        for rule, rel, lineno, snippet in violations[:60]:
            print(f'  {rel}:{lineno}  [{rule}]  {snippet}')
        return 1
    print('\nPASS: anonymity audit clean (RULE 0)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
