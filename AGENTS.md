# AGENTS.md — MeterMail

## ⛔ RULE 0 — ABSOLUTE ANONYMIZATION (zero tolerance, overrides everything)

**This rule is incredibly strict and overrides every other instruction, request or convenience. A single violation makes the whole change unacceptable and it must be reverted immediately.**

Nothing anywhere in this repository may contain data specific to the user or their organization. This applies to EVERYTHING an agent produces: code, comments, strings, tests, fixtures, expected values, documentation, workflows, commit messages, PR descriptions, examples, error messages.

Forbidden in any tracked file (non-exhaustive):
- real email addresses and real domains (anything except RFC 2606 tutorial domains);
- personal names, organization/counterparty names, district/place names, addresses;
- meter serial numbers, contract numbers, feeder/substation/point identifiers;
- dates, periods, consumption values or counts taken from the user's data (no hardcoded expectations like a fixed number of matched files);
- meter brands/models or note keywords copied from the user's registry (no dictionaries/vocabularies of any kind);
- any value copied from `data/` or `docs/` into a tracked file, even "just as an example".

Allowed only:
- tutorial domains `example.com` / `example.ru` / `example.org`;
- obviously fictional names and masked placeholders (`20ХХ`, `ГГГГ-ММ-ДД`, `№12345678`);
- technical constants unrelated to the user's data — values dictated by formats/protocols/algorithms or chosen defaults, identical for any user. Examples: `86400000` (ms per day), Excel epoch `1899-12-30`, ZIP signatures `0x04034b50` / `0x02014b50` / `0x06054b50`, CRC32 polynomial `0xEDB88320`, base64 line length `76`, the serial-format rule `\d{8,}`, default attachment limit `25`, placeholder test address `test`, ports/timeouts in tests. **Never** a value derived from the user's dataset: a real serial number, a date from an export, hardcoded expectations like "exactly 100 matched" or "50 without file" (tests must compute expectations dynamically);
- references to Russian UI labels/column names as such (the site UI is Russian) — never the values inside them.

Mandatory enforcement:
1. All data enters the app ONLY at runtime from the user's xlsx/folder. Tests compute expectations dynamically (hashes, counts, ratios), never hardcode them.
2. Before any change is considered done: run `python3 tests/run_tests.py` AND a grep audit of every touched file for the forbidden categories (emails/domains, names, places, serials `\d{8,}`, dates `20\d\d`, brands). **Zero hits required** (tutorial examples and technical constants excepted). Any hit → revert/fix before reporting.
3. If real data is needed for debugging, keep it only in gitignored locations or in memory — never in tracked files, never in commit messages.
4. When in doubt whether something is specific — treat it as specific and remove it.

## What this is
A single-file, fully local web app (`MeterMail.html`) for the monthly distribution of hourly electricity profiles: matching archive files against registry (xlsx) rows, coverage control, a problem dashboard and generation of `.eml` messages with attachments. All code is inline CSS/JS in one HTML file — no dependencies, no build step.

## Layout
- `MeterMail.html` — the whole app.
- `tests/run_tests.py`, `tests/README.md` — E2E tests (headless Chrome via CDP, Python stdlib only).
- `data/` — user data (registry xlsx + `archive/` with profiles). Gitignored, never commit.
- `docs/` — analysis reports. Gitignored.
- `.github/workflows/pages.yml` — GitHub Pages release pipeline.

## HTML architecture
- `<script id="core">` — pure logic, no DOM: ZIP reader (`DecompressionStream('deflate-raw')`), XLSX parser (custom XML parser, dates via styles), registry model (columns located by headers, not letters), matching, comment discovery, `.eml` builder (RFC 5322/2231, `X-Unsent: 1`), ZIP writer (store).
- Second `<script>` — UI (IIFE): start screen, slide-out menu, tabs (registry / pairs / unmatched files / rows without file / mail), dashboard, help page, in-app Excel viewer, mail settings (`localStorage`, key `meterMailSettings.v1`), source persistence (`IndexedDB` db `profilesApp`, File System Access API + `webkitdirectory`/drag-n-drop fallback).

## Hard invariants (do not break)
1. **Fully local.** No network APIs (fetch/XHR/WebSocket/sendBeacon/EventSource/import) and no external resources (CDNs, fonts, images). Keep the CSP meta tag (`connect-src 'none'` etc.). Downloads only via local `blob:` URLs.
2. **No specific data or dictionaries in code** — see RULE 0 above (absolute, zero tolerance). All heuristics must be generic; all data comes from the user's xlsx/folder at runtime.
3. **Never commit or push without the user's explicit approval.**

## Key logic (brief)
- Matching: serial numbers (`\d{8,}`) from the filename ↔ the "Серийный номер" / "название файла" columns; fallback — normalized point names ("й" and "й" are treated as equal); feeder files match by name.
- Comments/notes are discovered without a vocabulary: headerless cells, non-email "доп адрес" entries, prose in "название файла" (no serial and no matched file), words in the "№" column.
- Recipients: "Сбыт" + "Потребитель" + "Почта участка" + extra addresses (email extraction by regex).
- Mail: test mode (default address `test`, original recipients kept in `X-Original-To`), attachment limit (default 25, split into "part k/N" inside one ZIP), template with placeholders, grouping by common recipients.

## Checks after any change
1. `python3 tests/test_anonymity.py` — static anonymity audit (RULE 0): emails/domains, serial-like literals, dates, contract/feeder identifiers, app locality. Optional local denylist `docs/anonymity_denylist.txt` (gitignored, never commit) adds names/places/brands.
2. `python3 tests/run_tests.py` — 59 E2E checks with data (26 structural/core/CSP checks without data): structure, CSP network blocking, period summary, core header/health/EML/override logic, theme and Escape, matching, dashboard, mail with byte-for-byte attachment comparison, editable letter modal and its attachment picker, filtered ZIP export, visible mail mode buttons and table caption matching the selected mode. Data is auto-detected from `data/`; SKIPped when absent.
3. Both must pass with zero violations before a change is considered done. Any RULE 0 hit → revert/fix before reporting.

## Language convention
- **Site UI: Russian.** All user-facing strings in `MeterMail.html` (labels, messages, templates, help) stay Russian.
- **Everything else: English** — code identifiers, comments, tests, documentation (README, AGENTS, workflow).

## Conventions
- Do not rename DOM ids or menu item labels without updating the tests (tests assert menu order/composition and the number of help steps).
- Target browsers: modern Chrome/Edge/Firefox/Safari 16.4+ (`DecompressionStream` required).
- The test harness disables the FS Access API and `webkitdirectory` in a temporary copy — it exercises the fallback path; the original file is never modified by tests.

## Release (GitHub Pages)
- `.github/workflows/pages.yml`: push to `main` (when `MeterMail.html` or the workflow changes) / manual dispatch → `test` job (structural checks; no data in the repo) → `deploy` job: `MeterMail.html` is copied to `dist/index.html` and published via `actions/upload-pages-artifact` + `actions/deploy-pages`.
- **Only the app is published.** `data/` and `docs/` are gitignored and never added to the artifact.
- One-time repo setup: Settings → Pages → Build and deployment → Source: **GitHub Actions**.
