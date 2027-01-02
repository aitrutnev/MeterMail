# MeterMail tests

Two independent test tools, Python standard library only, no network requests:

1. **`run_tests.py`** — end-to-end tests in headless Chrome via CDP.
2. **`test_anonymity.py`** — static anonymity audit (RULE 0 in AGENTS.md), no browser needed.

Nothing is ever committed by the tests.

## Anonymity audit

```bash
python3 tests/test_anonymity.py
```

Scans every tracked or would-be-committed file (gitignore respected; `data/` and
`docs/` are never scanned) for:
- emails on non-tutorial domains (only `example.com/.ru/.org/.net` allowed);
- serial-like literals (8+ digits) except technical constants;
- recent calendar years (201x/202x) and `DD.MM.YYYY` dates;
- contract-like and feeder-like identifiers;
- app locality: no network APIs / external resources, CSP meta with `connect-src 'none'`.

**Local denylist (optional):** `docs/anonymity_denylist.txt` — gitignored, one
term per line (`#` comments). Adds real names/places/organizations/brands that
cannot be detected generically. The denylist itself must NEVER be committed;
without it the generic rules still run. Exit codes: `0` clean, `1` violations,
`2` environment error.

## End-to-end tests

```bash
python3 tests/run_tests.py
```

Optional explicit paths:

```bash
python3 tests/run_tests.py --app /path/MeterMail.html --registry /path/registry.xlsx --archive /path/archive
```

By default the app is taken from the project root (`MeterMail.html`) and the data
from `data/` (first top-level `.xlsx` = registry, `data/archive` = profiles).
Without data, data-dependent checks are skipped (`SKIP`) and structural checks run.

## Requirements

- Python 3.8+
- Chrome / Chromium / Edge (auto-detected on macOS, Windows, Linux)

## What is checked

Structure and security (always):
- page title `MeterMail`, default test address `test`;
- manual mail editor controls present (compose button, modal, file picker);
- menu order: start page, main table, problem dashboard, help, refresh;
- help page: 8 steps, 6 diagrams, only tutorial emails `@example.com/.ru`;
- Escape closes the help page; theme toggle switches the dark class and keeps controls/diagrams readable; footer shows the app version;
- core logic on synthetic data: `№` header maps to row number without A-column notes,
  registry health detects duplicate serials / test addresses / text instead of email,
  RFC 2047 encoded words are ≤75 chars and round-trip (incl. emoji), base64 lines ≤76
  with no trailing CRLF, EML keeps `X-Unsent: 1` / folds `To` / blocks header injection,
  malformed XML terminates, manual override rewires a pair and recomputes rows without file;
- period summary logic on synthetic names: one period, mixed periods, unknown period;
- **CSP**: `fetch`, `XMLHttpRequest`, `WebSocket`, `sendBeacon` and external images
  are blocked (`securitypolicyviolation`, `connect-src`/`img-src`).

With data (when registry and archive are found):
- all files accounted: matched + unmatched = file count; ≥ 90% matched;
- mixed-period warning matches the archive: summary chip and dashboard alert
  appear only when files of different periods are present;
- default tab is the registry; registry table rows = registry rows;
- pairs table = file count; type grouping builds without a brand dictionary;
- dashboard opens, counters non-empty, CSV export button present;
- refresh opens no file picker and preserves matches;
- mail in test mode: `.eml` downloaded, `To: test`, `X-Unsent: 1`,
  `X-Original-To` preserved, attachments byte-identical to originals with matching names;
- editable letter modal: opens from a pair, prefilled with recipients/files,
  picks files for a specific recipient, lists all archive files, and builds an
  edited `.eml` whose attachment equals the selected file;
- mail tab is the default view in one-letter-per-recipient mode: each email
  address appears in exactly one group; three visible mode buttons switch the
  table and its caption (registry rows / same recipients / per recipient);
- searching recipients/abonents filters the table and the ZIP export contains
  only the found letters;
- no JS exceptions during the whole run.

Exit codes: `0` — all checks passed, `1` — some FAIL, `2` — environment problem
(Chrome or app not found).

## Notes

- CDP cannot pick folders in a `webkitdirectory` input, so the test copy uses a
  plain `multiple` input and disables the File System Access API — the fallback
  path is exercised (as in Firefox/Safari). The Chrome/Edge source-persistence
  path cannot be automated headless.
- The tests never commit anything. Data (`*.xlsx`) and `docs/` are gitignored.
- Test code, comments and docs are English; the app UI remains Russian.
