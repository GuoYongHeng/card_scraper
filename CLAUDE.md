# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

A single-file, headless, low-rate scraper ([scraper.py](scraper.py)) for JanitorAI character cards, designed from the technical plan in [desc.md](desc.md). It uses `curl_cffi` (TLS/HTTP2 fingerprint impersonation) instead of a browser, and SQLite as both a resumable work queue and result store. Not a git repository; no tests or lint config exist.

## Commands

```bash
# latest curl_cffi (0.17.x, includes chrome154 impersonation) requires Python >= 3.10;
# the system /usr/bin/python3 is 3.9, so use a 3.11/3.12 interpreter or a venv
python3.11 -m venv .venv && source .venv/bin/activate
pip install curl_cffi        # only dependency
python3 scraper.py           # run from repo root (DB path is relative: janitor_cards.db)
```

There is no build, test, or lint step. Verify changes by running the script against a real cookie (or by exercising `stage_1_collect_ids` / `stage_2_fetch_details` individually).

## Configuration (.env)

All tunables live in `.env` (gitignored), loaded by a small built-in parser at the top of `scraper.py` (no `python-dotenv` dependency; real environment variables take precedence):

- Credentials: `COOKIE_STR`, `USER_AGENT`, `PROXY_URL`, `IMPERSONATE` (Chrome major version must match the cookie's origin browser).
- Endpoints: `LIST_URL` (`{page}` placeholder), `LIST_REFERER`, `DETAIL_URL` + `DETAIL_REFERER` (`/hampter/characters/{char_id}`, character definition), `META_URL` + `META_REFERER` (`/hampter/reviews/{char_id}?...`, metadata + avatar) — both use `{char_id}`.
- Behavior: `MAX_PAGES`, `DB_PATH` (relative paths resolve to repo root), `LOG_LEVEL`, sleep/pacing params, `RATE_LIMIT_SLEEP`, `ERROR_SLEEP`.

Logs go to stdout via `logging` (timestamped). They include request URLs/status/latency, response snippets on non-200/JSON failures, list top-level and first-item keys (to verify the `showdefinition` filter field), and per-stage success/failure counts. Cookie is never logged in full.

**Auth gotcha**: the detail endpoint returns null `personality`/`first_message`/`scenario` unless the request carries `Authorization: Bearer <supabase access_token>`. The script extracts that token automatically from the `sb-*-auth-token.N` cookie chunks and sets the header; an `AUTH_TOKEN` env var can override it. The token expires (logged at startup when so) — re-export the cookie when it does.

**Filtering gotcha**: the list endpoint's `showdefinition` field is unreliable (observed always `False`), so hidden-definition characters are filtered in stage 2 based on the detail response's `showdefinition` (marked `skip`). The meta/reviews endpoint returns a JSON **array** of reviews, not an object.

Run the smoke test with env overrides (real env vars beat `.env`): `MAX_PAGES=1 DB_PATH=/tmp/janitor_test.db DETAIL_SLEEP_MIN=2 DETAIL_SLEEP_MAX=3 .venv/bin/python scraper.py`.

**Stage 3 (`stage_3_download_avatars`)**: runs after stages 1–2 (even if stage 1 aborted), for all `status='done'` rows. Downloads `AVATAR_URL.format(avatar=detail["avatar"])` (character avatars live at `https://ella.janitorai.com/bot-avatars/{avatar}`, not `/avatars/` which is user avatars) into `AVATAR_DIR` (`avatars/`), using a separate session without Cookie/Authorization. Resumable via existing-file check; writes via `.part` then rename; env `AVATAR_SLEEP_MIN/MAX`, `AVATAR_RETRIES`.

## Architecture

Setup at module import time (top-level side effects): builds one `curl_cffi.requests.Session` and opens `janitor_cards.db`, creating a `characters(char_id PK, list_summary, detail_json, meta_json, status, updated_at)` table if missing (adds `meta_json` to pre-existing DBs via `ALTER TABLE`).

Two stages, invoked sequentially from `__main__` (stage 2 only runs if stage 1 returns `True`):

1. **`stage_1_collect_ids(max_pages)`** — pages the list API, `INSERT OR IGNORE` each item with `status='pending'` (dedup by `char_id`). Aborts on 403/429; stops early on empty page.
2. **`stage_2_fetch_details()`** — loads all `pending` IDs into memory once, fetches the detail endpoint then the meta endpoint for each item, updates row to `status='done'` only when both succeed, or `'skip'` when the detail payload lacks `id`. Network exceptions and 429s `continue` (row stays `pending` for the next run); **403 breaks the loop** (fatal: cookie/IP mismatch — refresh credentials and rerun to resume from pending).

`human_sleep(step_count, min_sec, max_sec, batch_size)` is the pacing primitive: random jitter per step, plus a long rest every `batch_size` steps. Stage 1 uses 4–9s / rest every 15 pages at 120–240s; stage 2 uses 8–18s / rest every 25 items. Treat these anti-detection timings and the 403/429 handling as intentional design (see [desc.md](desc.md) §3–4) — don't tighten them or remove the circuit breakers.

## Constraints that matter when editing

- **Same egress IP as the cookie**: `cf_clearance` is bound to the IP that generated it; `PROXY_URL` must match the proxy used when exporting `COOKIE_STR` on the local machine, or every request 403s.
- **Keep requests text-only**: images/static assets belong in a separate low-concurrency script (desc.md §4.3).
- Schema/status values (`pending` / `done` / `skip`) are the resume contract; changing them requires handling existing DB rows.
