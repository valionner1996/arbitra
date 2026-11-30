"""
Persistence for the Arbitra dashboard.

data/
  jobs.json           index of every run (research + green ocean)
  jobs/<id>.json      rows of one run
  competitors.json    tracked competitors + snapshot history
  media_jobs.json     index of every "download page creatives" run
reports/              excel / csv exports
downloads/<Page>_<id>/  creative files from a "download page creatives" run
"""

import json
import os
import re
import shutil
import threading
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, 'data')
JOBS_DIR = os.path.join(DATA, 'jobs')
REPORTS = os.path.join(BASE, 'reports')
DOWNLOADS = os.path.join(BASE, 'downloads')
JOBS_INDEX = os.path.join(DATA, 'jobs.json')
COMPETITORS = os.path.join(DATA, 'competitors.json')
PAGE_COUNTS = os.path.join(DATA, 'page_counts.json')
MEDIA_JOBS_INDEX = os.path.join(DATA, 'media_jobs.json')

_lock = threading.Lock()

for d in (DATA, JOBS_DIR, REPORTS, DOWNLOADS):
    os.makedirs(d, exist_ok=True)


def _read(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def _write(path, payload):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ----------------------------------------------------------------- jobs index
def list_jobs():
    return _read(JOBS_INDEX, [])


def save_job_meta(meta):
    with _lock:
        jobs = [j for j in _read(JOBS_INDEX, []) if j.get('id') != meta['id']]
        jobs.insert(0, meta)
        _write(JOBS_INDEX, jobs[:150])


def delete_job(job_id):
    with _lock:
        jobs = _read(JOBS_INDEX, [])
        meta = next((j for j in jobs if j.get('id') == job_id), None)
        _write(JOBS_INDEX, [j for j in jobs if j.get('id') != job_id])
    try:
        os.remove(os.path.join(JOBS_DIR, f'{job_id}.json'))
    except OSError:
        pass
    if meta and meta.get('excel'):
        try:
            os.remove(os.path.join(REPORTS, meta['excel']))
        except OSError:
            pass


def save_job_rows(job_id, rows):
    _write(os.path.join(JOBS_DIR, f'{job_id}.json'), rows)


# ----------------------------------------------------------- media jobs index
def list_media_jobs():
    return _read(MEDIA_JOBS_INDEX, [])


def save_media_job(meta):
    with _lock:
        jobs = [j for j in _read(MEDIA_JOBS_INDEX, []) if j.get('id') != meta['id']]
        jobs.insert(0, meta)
        _write(MEDIA_JOBS_INDEX, jobs[:150])


def delete_media_job(job_id):
    with _lock:
        jobs = _read(MEDIA_JOBS_INDEX, [])
        meta = next((j for j in jobs if j.get('id') == job_id), None)
        _write(MEDIA_JOBS_INDEX, [j for j in jobs if j.get('id') != job_id])
    if meta and meta.get('out_dir'):
        folder = os.path.abspath(os.path.join(BASE, meta['out_dir']))
        downloads_norm = os.path.normcase(DOWNLOADS)
        folder_norm = os.path.normcase(folder)
        # only ever rmtree something that actually lives under downloads/
        if folder_norm == downloads_norm or folder_norm.startswith(downloads_norm + os.sep):
            shutil.rmtree(folder, ignore_errors=True)


def load_job_rows(job_id):
    return _read(os.path.join(JOBS_DIR, f'{job_id}.json'), [])


# ----------------------------------------------------------------- competitors
def list_competitors():
    return _read(COMPETITORS, [])


def save_competitors(items):
    with _lock:
        _write(COMPETITORS, items)


def add_competitor(name, page_id, country, note='', source=''):
    items = list_competitors()
    key = (page_id or name or '').lower()
    for it in items:
        if (it.get('page_id') or it.get('name', '')).lower() == key:
            return it
    item = {
        'id': datetime.now().strftime('%Y%m%d%H%M%S%f')[:18],
        'name': name or page_id or source,
        'page_id': page_id or '',
        'source': source or '',
        'country': (country or 'MA').upper(),
        'note': note,
        'added_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'history': [],
    }
    items.append(item)
    save_competitors(items)
    return item


def remove_competitor(comp_id):
    save_competitors([c for c in list_competitors() if c.get('id') != comp_id])


def set_competitor_pinned(comp_id, pinned=True):
    """Star / unstar one competitor. Starred competitors are shown first in the
    dashboard. Returns the updated competitor, or None when the id is unknown."""
    items = list_competitors()
    found = None
    for c in items:
        if c.get('id') == comp_id:
            c['pinned'] = bool(pinned)
            c['pinned_at'] = (datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                              if c['pinned'] else '')
            found = c
            break
    if found is None:
        return None
    save_competitors(items)
    return found


def clear_competitors():
    """Delete every tracked competitor (and its snapshot history).

    'Delete all' is a one-click, irreversible action, so the old list is first
    copied to data/competitors_backup_<timestamp>.json - if it was a misclick
    the history can still be recovered by renaming that file back.
    Returns (removed_count, backup_filename or '').
    """
    with _lock:
        items = _read(COMPETITORS, [])
        backup = ''
        if items:
            backup = f'competitors_backup_{datetime.now():%Y%m%d_%H%M%S}.json'
            _write(os.path.join(DATA, backup), items)
        _write(COMPETITORS, [])
    return len(items), backup


def push_snapshot(comp_id, snapshot):
    items = list_competitors()
    for c in items:
        if c.get('id') == comp_id:
            hist = c.setdefault('history', [])
            hist.append(snapshot)
            del hist[:-60]
            if snapshot.get('page_id'):
                c['page_id'] = snapshot['page_id']
            if snapshot.get('page_name'):
                c['name'] = snapshot['page_name']
            break
    save_competitors(items)


# ------------------------------------------------------- page ad-count cache
def get_page_count(page_id, country):
    return _read(PAGE_COUNTS, {}).get(f'{page_id}:{country}')


def save_page_count(page_id, country, count, capped):
    with _lock:
        cache = _read(PAGE_COUNTS, {})
        cache[f'{page_id}:{country}'] = {
            'count': count, 'capped': capped,
            'checked_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
        _write(PAGE_COUNTS, cache)


# --------------------------------------------------------------- excel export
def _safe(text, limit=40):
    return re.sub(r'[^\w]+', '_', str(text))[:limit].strip('_') or 'run'


def export_research(meta, ads):
    """Winning-ads workbook for a keyword research run."""
    import pandas as pd
    from engine import usage_level

    if not ads:
        return None

    df = pd.DataFrame([{
        'Keyword': a.get('keyword', ''),
        'Page Name': a.get('page_name', ''),
        'Page ID': a.get('page_id', ''),
        'Ad Text': (a.get('ad_text') or '')[:900],
        'CTA': a.get('cta', ''),
        'Landing Page': a.get('link', ''),
        'Launched': a.get('started', ''),
        'Duplicates (collation)': int(a.get('dupes') or 1),
        'Usage Level': usage_level(int(a.get('dupes') or 1)),
        'Platforms': a.get('platforms', ''),
        'Media': a.get('media', ''),
        'Ad Library': f"https://www.facebook.com/ads/library/?id={a.get('library_id')}"
                      if a.get('library_id') else '',
        'Country': a.get('country', ''),
    } for a in ads]).sort_values('Duplicates (collation)', ascending=False)

    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    name = _safe('_'.join(meta.get('keywords', [])))
    path = os.path.join(REPORTS, f'{name}_{meta.get("country", "XX")}_{ts}.xlsx')

    with pd.ExcelWriter(path, engine='xlsxwriter') as writer:
        wb = writer.book
        df.to_excel(writer, sheet_name='Ads', index=False, startrow=1)
        ws = writer.sheets['Ads']

        title = wb.add_format({'bold': True, 'font_size': 13, 'bg_color': '#1a1a2e',
                               'font_color': 'white', 'border': 1})
        head = wb.add_format({'bold': True, 'bg_color': '#2E86AB', 'font_color': 'white',
                              'border': 1, 'text_wrap': True})
        gold = wb.add_format({'bg_color': '#FFD700', 'bold': True, 'border': 1})
        green = wb.add_format({'bg_color': '#90EE90', 'border': 1, 'text_wrap': True})

        ws.merge_range(0, 0, 0, len(df.columns) - 1,
                       f'ADS: {", ".join(meta.get("keywords", []))} | '
                       f'{meta.get("country", "")} | {len(df)} ads', title)
        for i, col in enumerate(df.columns):
            ws.write(1, i, col, head)
        for i, w in enumerate([20, 26, 16, 80, 14, 45, 12, 20, 16, 30, 10, 45, 9]):
            if i < len(df.columns):
                ws.set_column(i, i, w)

        dup_col = df.columns.get_loc('Duplicates (collation)')
        for r in range(len(df)):
            v = df.iloc[r, dup_col]
            if v >= 50:
                ws.set_row(r + 2, None, gold)
            elif v >= 10:
                ws.set_row(r + 2, None, green)

        ws.autofilter(1, 0, len(df) + 1, len(df.columns) - 1)
        ws.freeze_panes(2, 0)

        pd.DataFrame([
            ['Keywords', ', '.join(meta.get('keywords', []))],
            ['Country', meta.get('country', '')],
            ['Run date', meta.get('started_at', '')],
            ['Total ads', len(df)],
            ['Ads with 10+ duplicates', int((df[df.columns[dup_col]] >= 10).sum())],
            ['Max duplicates', int(df[df.columns[dup_col]].max())],
            ['Unique advertisers', int(df['Page Name'].nunique())],
        ], columns=['Metric', 'Value']).to_excel(writer, sheet_name='Summary', index=False)

    return path


def export_green_ocean(meta, rows):
    """Green ocean workbook: one row per keyword, free lanes first."""
    import pandas as pd

    if not rows:
        return None

    df = pd.DataFrame([{
        'Keyword': r.get('keyword', ''),
        'Ads Found': r.get('ads_found', 0),
        'Advertisers': r.get('advertisers', 0),
        'Verdict': r.get('verdict', ''),
        'Green Ocean': bool(r.get('green_ocean')),
        'Oldest Ad': r.get('oldest_ad', ''),
        'Newest Ad': r.get('newest_ad', ''),
        'Top Advertiser': r.get('top_page', ''),
        'Top Duplicates': r.get('top_dupes', 0),
        'Country': r.get('country', ''),
        'Error': r.get('error', ''),
    } for r in rows]).sort_values(['Ads Found', 'Keyword'])

    ts = datetime.now().strftime('%Y%m%d_%H%M%S')
    path = os.path.join(REPORTS, f'green_ocean_{meta.get("country", "XX")}_{ts}.xlsx')

    with pd.ExcelWriter(path, engine='xlsxwriter') as writer:
        wb = writer.book
        df.to_excel(writer, sheet_name='Keywords', index=False, startrow=1)
        ws = writer.sheets['Keywords']

        title = wb.add_format({'bold': True, 'font_size': 13, 'bg_color': '#1a1a2e',
                               'font_color': 'white', 'border': 1})
        head = wb.add_format({'bold': True, 'bg_color': '#2E86AB', 'font_color': 'white',
                              'border': 1, 'text_wrap': True})
        free = wb.add_format({'bg_color': '#90EE90', 'bold': True, 'border': 1})
        low = wb.add_format({'bg_color': '#FFF2A8', 'border': 1})

        green_n = int(df['Green Ocean'].sum())
        ws.merge_range(0, 0, 0, len(df.columns) - 1,
                       f'GREEN OCEAN | {meta.get("country", "")} | '
                       f'{green_n} of {len(df)} keywords have ZERO ads', title)
        for i, col in enumerate(df.columns):
            ws.write(1, i, col, head)
        for i, w in enumerate([42, 11, 12, 18, 12, 12, 12, 26, 14, 9, 30]):
            if i < len(df.columns):
                ws.set_column(i, i, w)

        for r in range(len(df)):
            n = df.iloc[r]['Ads Found']
            if df.iloc[r]['Green Ocean']:
                ws.set_row(r + 2, None, free)
            elif n < 5:
                ws.set_row(r + 2, None, low)

        ws.autofilter(1, 0, len(df) + 1, len(df.columns) - 1)
        ws.freeze_panes(2, 0)

        df[df['Green Ocean']][['Keyword', 'Country']].to_excel(
            writer, sheet_name='Zero Ads', index=False)

    return path
