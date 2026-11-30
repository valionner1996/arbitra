"""
ARBITRA DASHBOARD SERVER
------------------------
Local backend for dashboard.html. Start it, open http://127.0.0.1:8899 and run
everything from the browser: keyword research, green ocean scan, competitor
tracking - with a live log while it works.

    python server.py            (or double click run.bat)
    pythonw server.py           (no console window - see run_hidden.vbs)
"""

import ast
import http.server
import json
import os
import re
import shutil
import socket
import socketserver
import sys
import threading
import traceback
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime

import store
from engine import AdEngine, usage_level

BASE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get('METAAD_PORT', '8899'))
LOGFILE = os.path.join(store.DATA, 'server.log')
PAGE_COUNT_TTL = 6 * 3600   # seconds a cached "total ads" figure stays fresh
PAGE_COUNT_CAP = 300        # ad cap for a single on-demand page count
# Ad creative CDN hosts the /api/download proxy is allowed to fetch from -
# keeps it from being usable as an open proxy for arbitrary URLs.
DOWNLOAD_HOSTS = ('fbcdn.net', 'fbsbx.com', 'facebook.com', 'cdninstagram.com')


def _download_host_ok(host):
    host = (host or '').lower()
    return any(host == d or host.endswith('.' + d) for d in DOWNLOAD_HOSTS)


def _setup_output():
    """Started with pythonw (no console) there is no stdout at all, and every
    print() in the log path would raise. Send the output to data/server.log
    instead. With a console, just make it UTF-8 so emoji / arabic don't crash it.
    """
    headless = sys.stdout is None or sys.stderr is None
    if headless:
        f = open(LOGFILE, 'a', encoding='utf-8', errors='replace', buffering=1)
        sys.stdout = sys.stderr = f
        print(f'\n=== started {datetime.now():%Y-%m-%d %H:%M:%S} (no console) ===')
    else:
        for s in (sys.stdout, sys.stderr):
            try:
                s.reconfigure(encoding='utf-8', errors='replace')
            except Exception:
                pass
    return headless


HEADLESS = _setup_output()

STATE = {'job': None, 'thread': None, 'stop': False}


def parse_countries(val):
    """Normalize a country field from the request body into a display string.

    Accepts a single code, a list of codes (multi-select), or blank/missing -
    which means "ALL" (no country restriction). AdEngine re-splits this on
    commas, so 'MA,US' and 'ALL' both round-trip through job['country'].
    """
    if isinstance(val, list):
        codes = [str(c).strip().upper() for c in val if str(c).strip()]
    elif val:
        codes = [str(val).strip().upper()]
    else:
        codes = []
    codes = list(dict.fromkeys(codes))
    return ','.join(codes) if codes else 'ALL'


# ------------------------------------------------------------------- job core
def new_job(kind, **fields):
    job = {
        'id': datetime.now().strftime('%Y%m%d_%H%M%S'),
        'kind': kind,                  # research | green | tracker
        'status': 'running',
        'logs': [], 'rows': [], 'stats': {},
        'error': '', 'excel': '', 'page_name': '', 'out_dir': '',
        'started_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'finished_at': '', 'current': '', 'done': 0, 'total': 0,
    }
    job.update(fields)
    return job


def log(job, msg, level='info'):
    entry = {'t': datetime.now().strftime('%H:%M:%S'), 'msg': str(msg), 'level': level}
    job['logs'].append(entry)
    del job['logs'][:-1500]
    try:
        print(f"[{entry['t']}] {msg}")
    except UnicodeEncodeError:
        print(f"[{entry['t']}] " + str(msg).encode('ascii', 'replace').decode())


def busy():
    j = STATE['job']
    return bool(j and j['status'] == 'running')


def engine_for(job):
    return AdEngine(
        country=job['country'],
        log=lambda m, lvl='info': log(job, m, lvl),
        should_stop=lambda: STATE['stop'],
        delay=float(job.get('delay') or 1.5),
        include_inactive=bool(job.get('include_inactive')),
        date_from=job.get('date_from', ''),
        date_to=job.get('date_to', ''),
        date_strict=job.get('date_strict', True),
    )


def finish(job, note=''):
    job['status'] = 'stopped' if STATE['stop'] else job.get('status', 'done')
    job['finished_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    job['current'] = ''
    if note:
        log(job, note, 'ok')


# --------------------------------------------------------------- research job
def compute_stats(rows):
    if not rows:
        return {'total': 0, 'winners': 0, 'pages': 0, 'max': 0}
    return {
        'total': len(rows),
        'winners': sum(1 for r in rows if r['dupes'] >= 10),
        'pages': len({(r.get('page_name') or '').strip().lower() for r in rows}),
        'max': max(r['dupes'] for r in rows),
    }


def decorate(rows):
    for r in rows:
        r['level'] = usage_level(int(r.get('dupes') or 1))
    rows.sort(key=lambda r: r['dupes'], reverse=True)
    return rows


def run_research(job):
    eng = engine_for(job)
    collected = {}
    try:
        job['total'] = len(job['keywords'])
        log(job, f"Research started - {job['total']} keyword(s), country {job['country']}, "
                 f"max {job['max_ads']} ads/keyword", 'ok')

        if job.get('date_from') or job.get('date_to'):
            log(job, f"Launch window: {job.get('date_from') or 'any'} to "
                     f"{job.get('date_to') or 'today'}"
                     f"{' (strict)' if job.get('date_strict', True) else ' (anything running in it)'}")
            today = datetime.now().strftime('%Y-%m-%d')
            if job.get('date_to') and job['date_to'] < today and not job.get('include_inactive'):
                log(job, 'That window is in the past - tick "Include inactive ads" '
                         'or you only get the ones still running today', 'warn')

        for i, kw in enumerate(job['keywords'], 1):
            if STATE['stop']:
                break
            job['current'] = kw
            log(job, f"[{i}/{job['total']}] {kw}")

            def progress(ads_so_far):
                merged = dict(collected)
                for a in ads_so_far:
                    merged[a['id']] = a
                job['rows'] = decorate(list(merged.values()))
                job['stats'] = compute_stats(job['rows'])

            for a in eng.search_keyword(kw, max_ads=job['max_ads'], on_progress=progress):
                collected[a['id']] = a

            job['done'] = i
            job['rows'] = decorate(list(collected.values()))
            job['stats'] = compute_stats(job['rows'])

        min_d = int(job.get('min_dupes') or 1)
        rows = [r for r in job['rows'] if r['dupes'] >= min_d]
        if min_d > 1:
            log(job, f'Kept {len(rows)} / {len(job["rows"])} ads with {min_d}+ duplicates')
        job['rows'] = rows
        job['stats'] = compute_stats(rows)

        meta = {
            'id': job['id'], 'kind': 'research', 'keywords': job['keywords'],
            'country': job['country'], 'started_at': job['started_at'],
            'finished_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'total': len(rows), 'min_dupes': min_d, 'stats': job['stats'],
            'date_from': job.get('date_from', ''), 'date_to': job.get('date_to', ''),
        }
        store.save_job_rows(job['id'], rows)
        if rows:
            try:
                path = store.export_research(meta, rows)
                job['excel'] = meta['excel'] = os.path.basename(path)
                log(job, f'Excel saved: reports/{job["excel"]}', 'ok')
            except Exception as e:
                log(job, f'Excel export failed: {e}', 'warn')
        store.save_job_meta(meta)
        job['status'] = 'done'
        finish(job, f'Run {("stopped" if STATE["stop"] else "done").upper()} - '
                    f'{len(rows)} ads saved')
    except Exception as e:
        job['status'] = 'error'
        job['error'] = f'{e.__class__.__name__}: {e}'
        log(job, f'ERROR: {job["error"]}', 'error')
        traceback.print_exc()
        finish(job)
    finally:
        eng.stop()


# ------------------------------------------------------------ green ocean job
def run_green(job):
    eng = engine_for(job)
    rows = []
    try:
        job['total'] = len(job['keywords'])
        log(job, f"Green ocean scan - {job['total']} keyword(s) in {job['country']} "
                 f"(~{round(job['total'] * (float(job.get('delay') or 1.5) + 1.2) / 60, 1)} min)",
            'ok')

        for i, kw in enumerate(job['keywords'], 1):
            if STATE['stop']:
                break
            job['current'] = kw
            res = eng.check_keyword(kw, probe=int(job.get('probe') or 30))
            rows.append(res)
            job['done'] = i
            job['rows'] = rows
            free = sum(1 for r in rows if r['green_ocean'])
            job['stats'] = {'total': len(rows), 'green': free,
                            'low': sum(1 for r in rows if 0 < r['ads_found'] < 5)}
            mark = {'GREEN OCEAN': 'ok', 'LOW COMPETITION': 'ok',
                    'ERROR': 'error'}.get(res['verdict'], 'info')
            log(job, f"[{i}/{job['total']}] {kw} -> {res['verdict']} "
                     f"({res['ads_found']} ads, {res['advertisers']} advertisers)", mark)

        meta = {
            'id': job['id'], 'kind': 'green', 'keywords': job['keywords'][:12],
            'country': job['country'], 'started_at': job['started_at'],
            'finished_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'total': len(rows), 'stats': job['stats'],
        }
        store.save_job_rows(job['id'], rows)
        if rows:
            try:
                path = store.export_green_ocean(meta, rows)
                job['excel'] = meta['excel'] = os.path.basename(path)
                log(job, f'Excel saved: reports/{job["excel"]}', 'ok')
            except Exception as e:
                log(job, f'Excel export failed: {e}', 'warn')
        store.save_job_meta(meta)
        job['status'] = 'done'
        finish(job, f"Scan finished - {job['stats'].get('green', 0)} green ocean keywords")
    except Exception as e:
        job['status'] = 'error'
        job['error'] = f'{e.__class__.__name__}: {e}'
        log(job, f'ERROR: {job["error"]}', 'error')
        traceback.print_exc()
        finish(job)
    finally:
        eng.stop()


# ---------------------------------------------------------------- tracker job
def run_tracker(job):
    eng = engine_for(job)
    try:
        targets = job['targets']
        job['total'] = len(targets)
        log(job, f'Updating {len(targets)} competitor(s)...', 'ok')
        results = []

        for i, comp in enumerate(targets, 1):
            if STATE['stop']:
                break
            job['current'] = comp['name']
            log(job, f"[{i}/{len(targets)}] {comp['name']}")

            try:
                eng.country = (comp.get('country') or job['country']).upper()

                snap = eng.snapshot_competitor(page_id=comp.get('page_id') or None,
                                               page_name=comp.get('name', ''),
                                               hint=comp.get('source') or '',
                                               max_ads=int(job.get('max_ads') or 500))
                store.push_snapshot(comp['id'], snap)

                hist = next((c.get('history', []) for c in store.list_competitors()
                             if c['id'] == comp['id']), [])
                prev = hist[-2] if len(hist) >= 2 else None
                delta = snap['active_ads'] - prev['active_ads'] if prev else 0
                if prev:
                    log(job, f"  change since {prev['checked_at'][:16]}: "
                             f"{'+' if delta > 0 else ''}{delta} ads",
                        'ok' if delta >= 0 else 'warn')
                else:
                    log(job, '  first snapshot recorded (baseline)')

                results.append({'name': snap['page_name'], 'active_ads': snap['active_ads'],
                                'delta': delta})
            except Exception as e:
                # One competitor failing (network hiccup, page re-resolution
                # error, etc.) must not abort the rest of the batch - log it
                # and keep going so "Update all" always attempts every
                # tracked competitor.
                log(job, f"  FAILED: {e.__class__.__name__}: {e}", 'error')
                traceback.print_exc()
                results.append({'name': comp.get('name', '?'), 'active_ads': None,
                                'delta': None, 'error': str(e)})

            job['done'] = i
            job['stats'] = {'checked': i, 'results': results}

        job['status'] = 'done'
        finish(job, 'Tracker update finished')
    except Exception as e:
        job['status'] = 'error'
        job['error'] = f'{e.__class__.__name__}: {e}'
        log(job, f'ERROR: {job["error"]}', 'error')
        traceback.print_exc()
        finish(job)
    finally:
        eng.stop()


# ------------------------------------------------------- page media-download job
def run_media_download(job):
    eng = engine_for(job)
    try:
        media_type = job.get('media_type', 'all')
        dupe_filter = job.get('dupe_filter', '')
        what = {'images': 'images only', 'videos': 'videos only'}.get(media_type, 'images + videos')
        dupe_note = ', duplicates only' if dupe_filter == 'duplicates' else ''
        log(job, f"Downloading creatives for page {job['page_id']} "
                 f"(max {job['max_ads']} ads, worldwide, {what}{dupe_note})...", 'ok')

        def progress(stats):
            job['done'] = stats['ads']
            job['stats'] = stats

        page_name, out_dir, stats, ads_meta = eng.download_page_media(
            job['page_id'], store.DOWNLOADS, max_ads=job['max_ads'],
            media_type=media_type, dupe_filter=dupe_filter, on_progress=progress)

        job['stats'] = stats
        job['page_name'] = page_name

        if not stats['ads']:
            job['status'] = 'done'
            finish(job, 'No ads found for this page - check the link, or try '
                        'raising "max ads" if it has a lot of history')
            return

        folder = os.path.relpath(out_dir, BASE).replace(os.sep, '/')
        job['out_dir'] = folder
        meta = {
            'id': job['id'], 'page_id': job['page_id'], 'page_name': page_name,
            'out_dir': folder, 'stats': stats, 'ads': ads_meta,
            'started_at': job['started_at'],
            'finished_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
        store.save_media_job(meta)
        job['status'] = 'done'
        finish(job, f'Done: {stats["ads"]} ads -> {stats["images"]} images, '
                    f'{stats["videos"]} video files'
                    + (f', {stats["failed"]} failed' if stats['failed'] else ''))
    except Exception as e:
        job['status'] = 'error'
        job['error'] = f'{e.__class__.__name__}: {e}'
        log(job, f'ERROR: {job["error"]}', 'error')
        traceback.print_exc()
        finish(job)
    finally:
        eng.stop()


# --------------------------------------------------- ad-link download job
def run_links_download(job):
    """Download creatives for a list of individual Ad Library ad links."""
    eng = engine_for(job)
    try:
        links = job['links']
        media_type = job.get('media_type', 'all')
        what = {'images': 'images only', 'videos': 'videos only'}.get(media_type, 'images + videos')
        log(job, f'Downloading creatives for {len(links)} ad link(s) ({what})...', 'ok')

        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        out_root = os.path.join(store.DOWNLOADS, f'links_{stamp}')

        def progress(stats):
            job['done'] = stats.get('links_done', 0)
            if stats.get('links_valid'):
                job['total'] = stats['links_valid']
            job['stats'] = stats

        label, out_dir, stats, ads_meta = eng.download_ad_links(
            links, out_root, media_type=media_type, on_progress=progress)

        job['stats'] = stats
        if not stats['ads']:
            job['status'] = 'done'
            finish(job, 'No creatives downloaded - none of those links resolved to a '
                        'live ad (a stopped/removed ad cannot be fetched anymore)')
            return

        folder = os.path.relpath(out_dir, BASE).replace(os.sep, '/')
        job['out_dir'] = folder
        meta = {
            'id': job['id'],
            'page_id': f'{stats["links"]} link' + ('' if stats['links'] == 1 else 's'),
            'page_name': 'Linked ads',
            'out_dir': folder, 'stats': stats, 'ads': ads_meta,
            'started_at': job['started_at'],
            'finished_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
        store.save_media_job(meta)
        job['status'] = 'done'
        finish(job, f'Done: {stats["ads"]}/{stats["links"]} ad(s) -> '
                    f'{stats["images"]} images, {stats["videos"]} video files'
                    + (f', {stats["flat"]} numbered at the top of the folder'
                       if stats.get('flat') else '')
                    + (f', {stats["failed_links"]} link(s) skipped'
                       if stats.get('failed_links') else ''))
    except Exception as e:
        job['status'] = 'error'
        job['error'] = f'{e.__class__.__name__}: {e}'
        log(job, f'ERROR: {job["error"]}', 'error')
        traceback.print_exc()
        finish(job)
    finally:
        eng.stop()


def start_job(job, runner):
    STATE['stop'] = False
    STATE['job'] = job
    t = threading.Thread(target=runner, args=(job,), daemon=True)
    STATE['thread'] = t
    t.start()


# ------------------------------------------------------- built-in keyword list
def illness_keywords():
    """Read ILLNESS_KEYWORDS out of arbitrage.py without executing the script."""
    path = os.path.join(BASE, 'arbitrage.py')
    try:
        tree = ast.parse(open(path, encoding='utf-8').read())
    except Exception:
        return []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == 'ILLNESS_KEYWORDS':
                    try:
                        return [str(v) for v in ast.literal_eval(node.value)]
                    except Exception:
                        return []
    return []


# ------------------------------------------------------------------- handler
class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=BASE, **kw)

    def log_message(self, *args):
        pass

    def end_headers(self):
        """Never let the browser cache the dashboard: without this, editing
        dashboard.html changes nothing until the user hard-refreshes."""
        path = urllib.parse.urlparse(self.path).path
        if path == '/' or path.endswith(('.html', '.js', '.css')):
            self.send_header('Cache-Control', 'no-store, must-revalidate')
            self.send_header('Pragma', 'no-cache')
        super().end_headers()

    def send_head(self):
        """SimpleHTTPRequestHandler answers 304 from If-Modified-Since before the
        no-store header can matter - drop that check for the dashboard itself."""
        path = urllib.parse.urlparse(self.path).path
        if path == '/' or path.endswith('.html'):
            for header in ('If-Modified-Since', 'If-None-Match'):
                if header in self.headers:
                    del self.headers[header]
        return super().send_head()

    def send_json(self, payload, code=200):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def body_json(self):
        n = int(self.headers.get('Content-Length') or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode('utf-8'))
        except Exception:
            return {}

    # ---------------------------------------------------------------- GET
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path, q = parsed.path, urllib.parse.parse_qs(parsed.query)

        if path == '/':
            self.path = '/dashboard.html'
            return super().do_GET()

        if path == '/api/state':
            since = int((q.get('since') or ['0'])[0])
            job = STATE['job']
            if not job:
                return self.send_json({'job': None, 'busy': False})
            return self.send_json({
                'busy': job['status'] == 'running',
                'job': {k: job[k] for k in ('id', 'kind', 'status', 'current', 'country',
                                            'stats', 'error', 'excel', 'started_at',
                                            'finished_at', 'done', 'total',
                                            'page_name', 'out_dir')},
                'rows_count': len(job.get('rows', [])),
                'logs': job['logs'][since:],
                'log_count': len(job['logs']),
            })

        if path == '/api/rows':
            jid = (q.get('id') or ['current'])[0]
            if jid in ('current', '') and STATE['job']:
                return self.send_json(STATE['job'].get('rows', []))
            return self.send_json(store.load_job_rows(jid))

        if path == '/api/jobs':
            return self.send_json(store.list_jobs())

        if path == '/api/competitors':
            return self.send_json(store.list_competitors())

        if path == '/api/keywords/illness':
            return self.send_json(illness_keywords())

        if path == '/api/reports':
            files = [f for f in sorted(os.listdir(store.REPORTS), reverse=True)
                     if f.lower().endswith(('.xlsx', '.csv'))]
            return self.send_json(files[:60])

        if path == '/api/page-ads-count':
            page_id = (q.get('page_id') or [''])[0].strip()
            country = (q.get('country') or ['MA'])[0].strip().upper()
            if not page_id:
                return self.send_json({'error': 'page_id required'}, 400)

            cached = store.get_page_count(page_id, country)
            if cached:
                age = (datetime.now()
                       - datetime.strptime(cached['checked_at'], '%Y-%m-%d %H:%M:%S')).total_seconds()
                if age < PAGE_COUNT_TTL:
                    return self.send_json({'ok': True, 'page_id': page_id, 'country': country,
                                            'count': cached['count'], 'capped': cached['capped'],
                                            'cached': True, 'checked_at': cached['checked_at']})

            try:
                eng = AdEngine(country=country, delay=1.0)
                try:
                    count, capped = eng.count_page_ads(page_id, max_ads=PAGE_COUNT_CAP)
                finally:
                    eng.stop()
            except Exception as e:
                return self.send_json({'error': f'{e.__class__.__name__}: {e}'}, 500)

            store.save_page_count(page_id, country, count, capped)
            return self.send_json({'ok': True, 'page_id': page_id, 'country': country,
                                    'count': count, 'capped': capped, 'cached': False,
                                    'checked_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')})

        if path == '/api/media-jobs':
            return self.send_json(store.list_media_jobs())

        if path == '/api/ad-video':
            library_id = (q.get('library_id') or [''])[0].strip()
            page_id = (q.get('page_id') or [''])[0].strip()
            country = (q.get('country') or ['MA'])[0].strip().upper()
            if not library_id:
                return self.send_json({'error': 'library_id required'}, 400)

            try:
                eng = AdEngine(country=country, delay=1.0)
                try:
                    video_url = eng.get_ad_video(library_id, page_id)
                finally:
                    eng.stop()
            except Exception as e:
                return self.send_json({'error': f'{e.__class__.__name__}: {e}'}, 500)

            return self.send_json({'ok': True, 'video_url': video_url})

        if path == '/api/download':
            url = (q.get('url') or [''])[0]
            name = (q.get('name') or ['ad-video'])[0]
            src = urllib.parse.urlparse(url)
            if src.scheme != 'https' or not _download_host_ok(src.hostname):
                return self.send_json({'error': 'Invalid or disallowed video URL'}, 400)

            safe_name = re.sub(r'[^A-Za-z0-9 _.-]+', '_', name).strip('_ ') or 'ad-video'
            if not os.path.splitext(safe_name)[1]:
                safe_name += '.mp4'

            try:
                resp = urllib.request.urlopen(
                    urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'}), timeout=30)
            except Exception as e:
                return self.send_json({'error': f'Could not fetch video: {e}'}, 502)

            try:
                self.send_response(200)
                self.send_header('Content-Type', resp.headers.get('Content-Type') or 'video/mp4')
                length = resp.headers.get('Content-Length')
                if length:
                    self.send_header('Content-Length', length)
                self.send_header('Content-Disposition', f'attachment; filename="{safe_name}"')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                shutil.copyfileobj(resp, self.wfile)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                pass
            finally:
                resp.close()
            return

        return super().do_GET()

    # --------------------------------------------------------------- POST
    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        data = self.body_json()
        try:
            if path in ('/api/run', '/api/green'):
                if busy():
                    return self.send_json({'error': 'A run is already in progress'}, 409)
                keywords = [k.strip() for k in (data.get('keywords') or []) if k.strip()]
                if not keywords:
                    return self.send_json({'error': 'No keywords given'}, 400)
                common = dict(
                    keywords=keywords,
                    delay=float(data.get('delay') or 1.5),
                    include_inactive=bool(data.get('include_inactive')),
                )
                if path == '/api/run':
                    job = new_job('research', max_ads=int(data.get('max_ads') or 300),
                                  min_dupes=int(data.get('min_dupes') or 1),
                                  date_from=(data.get('date_from') or '').strip(),
                                  date_to=(data.get('date_to') or '').strip(),
                                  date_strict=bool(data.get('date_strict', True)),
                                  country=parse_countries(data.get('country')),
                                  **common)
                    start_job(job, run_research)
                else:
                    job = new_job('green', probe=int(data.get('probe') or 30),
                                  country=(data.get('country') or 'MA').upper(), **common)
                    start_job(job, run_green)
                return self.send_json({'ok': True, 'id': job['id']})

            if path == '/api/stop':
                STATE['stop'] = True
                if STATE['job']:
                    log(STATE['job'], 'Stop requested by user...', 'warn')
                return self.send_json({'ok': True})

            if path == '/api/competitors/add':
                raw = (data.get('input') or '').strip()
                name = (data.get('name') or '').strip()
                if not raw and not name:
                    return self.send_json({'error': 'Give a page URL, page id or name'}, 400)
                from meta_ads_collector import extract_page_id_from_url
                pid = raw if raw.isdigit() else (extract_page_id_from_url(raw) or '')
                # A single-ad "copy link" (facebook.com/ads/library/?id=<archive_id>,
                # no view_all_page_id) can't be resolved to a page id from the URL
                # alone - catch it here instead of silently creating a competitor
                # that will never find any ads.
                if not pid and not name and 'ads/library' in raw and 'view_all_page_id' not in raw \
                        and re.search(r'[?&]id=\d+', raw):
                    return self.send_json({'error': (
                        'That looks like a link to a single ad, not a page. Open the ad, '
                        'click the advertiser\'s name/page, then copy the "View all ads from '
                        'this Page" link (it has view_all_page_id= in it) - or just type the '
                        'advertiser\'s name in the Name field instead.'
                    )}, 400)
                # A keyword-search Ad Library link (ads/library/?q=Some+Brand&
                # search_type=keyword_unordered, no view_all_page_id) carries the
                # advertiser name in "q" - use it as the competitor's name instead
                # of the raw URL, so tracking has a real search term to fall back
                # on instead of the literal link text.
                if not pid and not name and raw:
                    q_val = (urllib.parse.parse_qs(
                        urllib.parse.urlparse(raw).query).get('q', [''])[0] or '').strip()
                    if q_val:
                        name = q_val
                item = store.add_competitor(name or raw, pid,
                                            parse_countries(data.get('country')),
                                            data.get('note', ''), source=raw)
                return self.send_json({'ok': True, 'competitor': item})

            if path == '/api/competitors/remove':
                store.remove_competitor(data.get('id'))
                return self.send_json({'ok': True})

            # Star / pin a competitor: starred ones are listed first in the
            # dashboard, so they're the first thing seen when opening the tab.
            if path == '/api/competitors/pin':
                pinned = data.get('pinned')
                item = store.set_competitor_pinned(
                    data.get('id'), True if pinned is None else bool(pinned))
                if not item:
                    return self.send_json({'error': 'Competitor not found'}, 404)
                return self.send_json({'ok': True, 'competitor': item})

            # "Delete all" - wipes every tracked competitor in one go. Refused
            # while a job runs so a tracker update can't re-add a competitor
            # right after the list was cleared.
            if path == '/api/competitors/clear':
                if busy():
                    return self.send_json({'error': 'A run is in progress - stop it '
                                                    'before deleting the competitors'}, 409)
                removed, backup = store.clear_competitors()
                return self.send_json({'ok': True, 'removed': removed, 'backup': backup})

            if path == '/api/competitors/update':
                if busy():
                    return self.send_json({'error': 'A run is already in progress'}, 409)
                comps = store.list_competitors()
                tid = data.get('id')
                targets = [c for c in comps if not tid or tid == 'all' or c['id'] == tid]
                if not targets:
                    return self.send_json({'error': 'No competitor to update'}, 400)
                job = new_job('tracker', targets=targets,
                              country=(data.get('country') or targets[0].get('country')
                                       or 'MA').upper(),
                              delay=float(data.get('delay') or 1.5),
                              max_ads=int(data.get('max_ads') or 500),
                              keywords=[c['name'] for c in targets])
                start_job(job, run_tracker)
                return self.send_json({'ok': True, 'id': job['id']})

            if path == '/api/jobs/delete':
                store.delete_job(data.get('id'))
                return self.send_json({'ok': True})

            if path == '/api/download-page':
                if busy():
                    return self.send_json({'error': 'A run is already in progress'}, 409)
                raw = (data.get('input') or '').strip()
                if not raw:
                    return self.send_json({'error': 'Give a Facebook Ad Library page link or page id'}, 400)
                from meta_ads_collector import extract_page_id_from_url
                page_id = raw if raw.isdigit() else (extract_page_id_from_url(raw) or '')
                if not page_id:
                    return self.send_json({'error': "Could not find a page id in that link - "
                                                      "use the page's Ad Library URL "
                                                      "(…view_all_page_id=NNN…) or paste the id itself"}, 400)
                media_type = data.get('media_type') or 'all'
                if media_type not in ('all', 'images', 'videos'):
                    media_type = 'all'
                dupe_filter = data.get('dupe_filter') or ''
                if dupe_filter not in ('', 'duplicates'):
                    dupe_filter = ''
                job = new_job('media', page_id=page_id, country='ALL', media_type=media_type,
                              dupe_filter=dupe_filter,
                              max_ads=int(data.get('max_ads') or 300),
                              include_inactive=bool(data.get('include_inactive', True)),
                              delay=float(data.get('delay') or 1.5))
                start_job(job, run_media_download)
                return self.send_json({'ok': True, 'id': job['id']})

            # Download creatives of individual Ad Library ads: paste as many
            # ad links (or bare archive ids) as you like, one job for the batch.
            if path == '/api/download-links':
                if busy():
                    return self.send_json({'error': 'A run is already in progress'}, 409)
                links = [str(x).strip() for x in (data.get('links') or []) if str(x).strip()]
                if not links:
                    return self.send_json({'error': 'Paste at least one Ad Library ad link'}, 400)
                if len(links) > 500:
                    return self.send_json({'error': 'Too many links in one go (500 max) - '
                                                    'split them into smaller batches'}, 400)
                media_type = data.get('media_type') or 'all'
                if media_type not in ('all', 'images', 'videos'):
                    media_type = 'all'
                job = new_job('media', mode='links', links=links, country='ALL',
                              media_type=media_type, include_inactive=True,
                              max_ads=0, delay=float(data.get('delay') or 1.5))
                job['total'] = len(links)
                start_job(job, run_links_download)
                return self.send_json({'ok': True, 'id': job['id'], 'count': len(links)})

            if path == '/api/media-jobs/delete':
                store.delete_media_job(data.get('id'))
                return self.send_json({'ok': True})

            return self.send_json({'error': 'Unknown endpoint'}, 404)

        except Exception as e:
            traceback.print_exc()
            return self.send_json({'error': f'{e.__class__.__name__}: {e}'}, 500)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def already_running(port):
    """Another instance holding the port? Then just show its dashboard."""
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(('127.0.0.1', port)) == 0


def alert_box(msg):
    """Without a console there is nowhere to print a fatal error - pop a dialog."""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, msg, 'Arbitra', 0x10)
    except Exception:
        pass


if __name__ == '__main__':
    url = f'http://127.0.0.1:{PORT}'

    if already_running(PORT):
        print(f'Server already running on {url} - opening the dashboard.')
        try:
            webbrowser.open(url)
        except Exception:
            pass
        sys.exit(0)

    print('=' * 62)
    print('  ARBITRA')
    print('=' * 62)
    print(f'  Dashboard : {url}')
    print(f'  Folder    : {BASE}')
    print(f'  Keywords  : {len(illness_keywords())} illness keywords available')
    print('  Stop      : Ctrl+C' if not HEADLESS else '  Stop      : double click stop.bat')
    print('=' * 62)
    try:
        webbrowser.open(url)
    except Exception:
        pass
    try:
        with Server(('127.0.0.1', PORT), Handler) as httpd:
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                print('\nBye.')
    except Exception as e:
        print(f'FATAL: {e.__class__.__name__}: {e}')
        traceback.print_exc()
        if HEADLESS:
            alert_box(f'The server could not start:\n\n{e}\n\nDetails in data\\server.log')
        raise
