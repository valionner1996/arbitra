"""
ARBITRA ENGINE
--------------
Thin layer on top of MetaAdsCollector so the dashboard can drive it:

  * keyword research      -> ads + Facebook's real duplicate count (collation)
  * green ocean check     -> how many ads exist per keyword (0 = free lane)
  * competitor snapshot   -> ads running now, launch dates, top creatives

Everything reports through `log()` so the dashboard streams it live, and
checks `should_stop()` so the Stop button actually stops.
"""

import json
import os
import re
import shutil
import time
import uuid
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from meta_ads_collector import MetaAdsCollector, extract_page_id_from_url
from meta_ads_collector.constants import (
    AD_TYPE_ALL,
    SEARCH_KEYWORD,
    SEARCH_PAGE,
    SORT_IMPRESSIONS,
    STATUS_ACTIVE,
    STATUS_ALL,
)
from meta_ads_collector.models import Ad


def _iso(dt):
    return dt.strftime('%Y-%m-%d') if isinstance(dt, datetime) else ''


_INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_folder_name(name, fallback='page'):
    """Strip characters Windows/mac/Linux all disallow in a filename, keep
    everything else (accents, Arabic, emoji) so the folder still reads like
    the advertiser's actual page name."""
    name = _INVALID_FS_CHARS.sub('_', (name or '').strip()).strip(' .')
    return name[:80] or fallback


# ------------------------------------------- single-ad links (creatives) ----
# The public "about this ad" page embeds the full ad snapshot (page, text,
# media urls) as JSON, and unlike the Ad Library detail route it answers 200
# to plain requests - that is what makes downloading creatives from ONE ad
# link possible without knowing its advertiser page id.
_AD_ARCHIVE_URL = 'https://www.facebook.com/ads/archive/'
_JSON_BLOCK_RE = re.compile(
    r'<script type="application/json"[^>]*data-sjs[^>]*>(.*?)</script>', re.S)
_PAGE_ID_JSON_RE = re.compile(r'"page_id"\s*:\s*"(\d+)"')


def _parse_ad_link(value):
    """An Ad Library ad link (or bare ad id) -> ids found inside it.

    Understands facebook.com/ads/library/?id=<ad>, /ads/archive/?id=<ad>,
    links that also carry view_all_page_id=<page>, and plain numeric ids.
    Returns {'ad_id', 'page_id', 'country'} - every field may be blank.
    """
    found = {'ad_id': '', 'page_id': '', 'country': ''}
    value = (value or '').strip()
    if not value:
        return found
    if value.isdigit():
        found['ad_id'] = value
        return found
    if not value.startswith(('http://', 'https://')):
        value = 'https://' + value
    try:
        parsed = urlparse(value)
    except Exception:
        return found
    query = parse_qs(parsed.query)
    ad_id = (query.get('id', [''])[0] or '').strip()
    if ad_id.isdigit():
        found['ad_id'] = ad_id
    page_id = (query.get('view_all_page_id', [''])[0] or '').strip()
    if page_id.isdigit():
        found['page_id'] = page_id
    country = (query.get('country', [''])[0] or '').strip().upper()
    if re.fullmatch(r'[A-Z]{2}', country):
        found['country'] = country
    return found


def _archive_nodes(html, ad_id):
    """The <ad_archive_id> nodes with a snapshot embedded in archive HTML."""
    target = str(ad_id)
    stack = []
    for block in _JSON_BLOCK_RE.findall(html or ''):
        if '"ad_archive_id"' not in block:
            continue
        try:
            stack.append(json.loads(block))
        except Exception:
            continue
    nodes = []
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            if (str(current.get('ad_archive_id') or '') == target
                    and isinstance(current.get('snapshot'), dict)):
                nodes.append(current)
            stack.extend(v for v in current.values() if isinstance(v, (dict, list)))
        elif isinstance(current, list):
            stack.extend(v for v in current if isinstance(v, (dict, list)))
    return nodes


def _ad_from_archive_node(node):
    """Build an Ad the downloader understands from an archive-page JSON node.

    The node keeps the ad level fields (id, collation, page) and nests all the
    creative fields in 'snapshot' - flatten the two into the shape
    Ad.from_graphql_response() calls the "live API" format.
    """
    data = dict(node.get('snapshot') or {})
    for key in ('ad_archive_id', 'collation_count', 'collation_id', 'is_active',
                'page_id'):
        if node.get(key) is not None:
            data[key] = node[key]
    if node.get('start_date') is not None:
        data['ad_delivery_start_time'] = node['start_date']
    if node.get('end_date') is not None:
        data['ad_delivery_stop_time'] = node['end_date']
    return Ad.from_graphql_response(data)


def _main_creative_file(results):
    """The one file that best represents an ad: HD video, then SD video, then
    the image. Used to put a single numbered creative at the top of a batch."""
    by_type = {}
    for r in results:
        if r.success and r.local_path and os.path.exists(r.local_path):
            by_type.setdefault(r.media_type, r.local_path)
    for kind in ('video_hd', 'video_sd', 'image'):
        path = by_type.get(kind)
        if path:
            return path
    return ''


def _restrict_creatives(ad, media_type):
    """Blank out creative URL fields download_page_media() shouldn't save,
    so MediaDownloader's per-field loop naturally skips them (it already
    skips any falsy url). Mutates ad.creatives in place - fine here, the ad
    isn't reused for anything else after this point."""
    if media_type not in ('images', 'videos'):
        return
    for creative in ad.creatives:
        if media_type == 'images':
            creative.video_url = creative.video_hd_url = creative.video_sd_url = None
            creative.thumbnail_url = None
        else:   # 'videos' - keep HD/SD video + their preview thumbnail, drop plain images
            creative.image_url = None


def _rename_with_dupe_count(results, dupe_count):
    """Prefix each successfully-downloaded file with dupN_ so the filename
    itself shows how many times Meta collated that creative as a duplicate.
    Leaves failed results untouched. Never raises - a rename failure just
    keeps the original filename."""
    renamed = []
    for r in results:
        if r.success and r.local_path:
            old_path = Path(r.local_path)
            new_path = old_path.with_name(f'dup{dupe_count}_{old_path.name}')
            try:
                old_path.rename(new_path)
                r = replace(r, local_path=str(new_path))
            except OSError:
                pass
        renamed.append(r)
    return renamed


def ad_to_dict(ad, keyword='', country=''):
    """Flatten an Ad object into the shape the dashboard/table expects."""
    creative = ad.creatives[0] if ad.creatives else None
    page = ad.page
    body = (creative.body if creative and creative.body else '') or ''
    title = (creative.title if creative and creative.title else '') or ''
    desc = (creative.description if creative and creative.description else '') or ''
    text = ' '.join(x for x in (title, body, desc) if x).strip()

    return {
        'id': str(ad.id),
        'library_id': str(ad.ad_library_id or ad.id),
        'keyword': keyword,
        'country': country,
        'page_name': (page.name if page else '') or 'Unknown',
        'page_id': (page.id if page else '') or '',
        'page_url': (page.page_url if page else '') or '',
        'ad_text': text[:1500],
        'title': title[:200],
        'link': (creative.link_url if creative and creative.link_url else '') or '',
        'cta': (creative.cta_text if creative and creative.cta_text else '') or '',
        'media': 'video' if (creative and (creative.video_url or creative.video_hd_url
                                           or creative.video_sd_url)) else
                 ('image' if creative and creative.image_url else ''),
        'thumb': (creative.thumbnail_url or creative.image_url
                  if creative else '') or '',
        'video_url': ((creative.video_hd_url or creative.video_url or creative.video_sd_url)
                      if creative else '') or '',
        'started': _iso(ad.delivery_start_time),
        'stopped': _iso(ad.delivery_stop_time),
        'active': bool(ad.is_active) if ad.is_active is not None else True,
        'platforms': ', '.join(p.title() for p in (ad.publisher_platforms or [])),
        'dupes': int(ad.collation_count or 1),
        'collation_id': ad.collation_id or '',
        'snapshot_url': ad.snapshot_url or ad.ad_snapshot_url or '',
        'extracted_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }


def _normalize_countries(country):
    """Accepts a code ('MA'), a comma-joined string ('MA,US'), a list/tuple of
    codes, or blank/'ALL' - always returns a non-empty list of upper codes.
    """
    raw = country if isinstance(country, (list, tuple, set)) else str(country or '').split(',')
    codes = list(dict.fromkeys(c.strip().upper() for c in raw if c and str(c).strip()))
    return codes or ['ALL']


def usage_level(count):
    if count >= 100:
        return '\U0001f525 100+ ADS'
    if count >= 50:
        return '\U0001f525 50-99 ADS'
    if count >= 20:
        return '⭐ 20-49 ADS'
    if count >= 10:
        return '\U0001f4c8 10-19 ADS'
    if count >= 5:
        return '\U0001f4ca 5-9 ADS'
    if count >= 2:
        return '• 2-4 ADS'
    return '• 1 AD'


class AdEngine:
    """One collector session reused for every keyword / competitor of a job."""

    def __init__(self, country='MA', log=None, should_stop=None,
                 delay=1.5, include_inactive=False, proxy=None,
                 date_from='', date_to='', date_strict=True):
        self.countries = _normalize_countries(country)
        self.country = ','.join(self.countries)   # display label - 'MA', 'MA,US', or 'ALL'
        self.delay = float(delay)
        self.status = STATUS_ALL if include_inactive else STATUS_ACTIVE
        self.proxy = proxy or None
        self._log = log or (lambda msg, level='info': None)
        self._should_stop = should_stop or (lambda: False)
        self.collector = None
        # date window asked from Facebook itself (see _install_date_window)
        self.date_from = (date_from or '').strip()
        self.date_to = (date_to or '').strip()
        if self.date_from and self.date_to and self.date_from > self.date_to:
            self.date_from, self.date_to = self.date_to, self.date_from
        self.date_strict = bool(date_strict)
        self.server_side_dates = False

    # ------------------------------------------------------------- lifecycle
    def log(self, msg, level='info'):
        self._log(msg, level)

    def _install_date_window(self, client):
        """Ask Facebook for a date window instead of downloading everything.

        The Ad Library GraphQL call carries a `startDate: {min, max}` variable -
        the same one the website sends when you set its date filter. The library
        always sends null, so we wrap the payload builder and fill it in.

        Careful with the semantics: Facebook returns ads that were RUNNING during
        the window, which includes older ads still live today. Keeping only the
        ads actually launched inside the window is done afterwards (date_strict).
        """
        window = {'min': self.date_from or '2000-01-01',
                  'max': self.date_to or datetime.now().strftime('%Y-%m-%d')}
        builder = getattr(client, '_build_graphql_payload', None)
        if builder is None:
            self.log('This collector version has no payload hook - the date range '
                     'will be applied locally only (slower)', 'warn')
            return
        def with_window(**kw):
            try:
                kw['variables']['startDate'] = window
            except Exception:
                pass
            return builder(**kw)
        client._build_graphql_payload = with_window
        self.server_side_dates = True
        self.log(f'Date window sent to Facebook: {window["min"]} to {window["max"]}')

    def start(self):
        if self.collector is None:
            self.collector = MetaAdsCollector(
                rate_limit_delay=self.delay,
                jitter=0.5,
                proxy=self.proxy,
            )
            self.log(f'Collector ready (country {self.country}, '
                     f'{self.delay}s between requests)', 'ok')
            if self.date_from or self.date_to:
                self._install_date_window(self.collector.client)
        return self.collector

    def stop(self):
        if self.collector is not None:
            try:
                self.collector.close()
            except Exception:
                pass
            self.collector = None

    # ------------------------------------------------------------ pagination
    def paginate(self, query='', page_ids=None, search_type=SEARCH_KEYWORD, max_ads=None):
        """Page through the Ad Library and yield Ad objects.

        We drive the client ourselves instead of using MetaAdsCollector.search()
        because that method reuses ONE session_id/collation_token for the whole
        search: Facebook then collapses the result set and answers with an empty
        page after ~100 ads, whatever max_results says. A fresh token per request
        keeps the pages coming (593+ ads on a query that used to stop at 104).
        """
        client = self.start().client
        cursor, seen, empties, retries = None, set(), 0, 0

        while True:
            if self._should_stop():
                return
            if max_ads and len(seen) >= max_ads:
                return

            try:
                resp, next_cursor = client.search_ads(
                    query=query, country=self.countries, ad_type=AD_TYPE_ALL,
                    active_status=self.status, search_type=search_type,
                    page_ids=page_ids, cursor=cursor, first=30,
                    sort_mode=SORT_IMPRESSIONS,
                    session_id=str(uuid.uuid4()),
                    collation_token=str(uuid.uuid4()),
                )
            except Exception as e:
                retries += 1
                self.log(f'  request failed ({e.__class__.__name__}), '
                         f'retry {retries}/3', 'warn')
                if retries >= 3:
                    return
                time.sleep(3 * retries)
                continue

            if resp.get('rate_limited'):
                retries += 1
                if retries > 3:
                    self.log('  rate limited too many times - stopping here', 'error')
                    return
                wait = 5 * retries
                self.log(f'  rate limited, waiting {wait}s...', 'warn')
                time.sleep(wait)
                continue

            if resp.get('session_expired'):
                retries += 1
                if retries > 3:
                    self.log('  session keeps expiring - stopping here', 'error')
                    return
                self.log('  session expired, refreshing...', 'warn')
                time.sleep(2)
                continue

            retries = 0
            ads_data = resp.get('ads', [])

            if not ads_data:
                empties += 1
                if not next_cursor or empties >= 3:
                    return
                cursor = next_cursor
                time.sleep(self.delay)
                continue
            empties = 0

            for ad_data in ads_data:
                try:
                    ad = Ad.from_graphql_response(ad_data)
                except Exception:
                    continue
                if not ad.id or ad.id in seen:
                    continue
                seen.add(ad.id)
                yield ad
                if max_ads and len(seen) >= max_ads:
                    return

            if not next_cursor:
                return
            cursor = next_cursor
            time.sleep(self.delay)

    # ------------------------------------------------------ keyword research
    def launched_inside_window(self, row):
        """True when the ad STARTED inside the requested window."""
        started = row.get('started') or ''
        if not started:
            return False
        if self.date_from and started < self.date_from:
            return False
        if self.date_to and started > self.date_to:
            return False
        return True

    def search_keyword(self, keyword, max_ads=300, on_progress=None):
        """Collect ads for one keyword. Returns a list of flat ad dicts."""
        self.start()
        self.log(f'Searching "{keyword}" in {self.country}...')

        windowed = bool(self.date_from or self.date_to)
        strict = windowed and self.date_strict
        # In strict mode max_ads counts the ads we KEEP, so keep paging past the
        # ones that were merely running during the window (with a scan ceiling
        # so a narrow window on a busy keyword cannot page forever).
        fetch_cap = None if strict else max_ads
        scan_ceiling = max_ads * 25 if strict else None

        ads, seen, dropped, scanned = [], set(), 0, 0
        try:
            for ad in self.paginate(query=keyword, max_ads=fetch_cap):
                if self._should_stop():
                    self.log('Stop requested - ending this keyword', 'warn')
                    break
                scanned += 1
                row = ad_to_dict(ad, keyword=keyword, country=self.country)
                if row['id'] in seen:
                    continue
                seen.add(row['id'])

                # Facebook returns everything that RAN during the window; keep
                # only what was actually launched inside it when asked to.
                if strict and not self.launched_inside_window(row):
                    dropped += 1
                    # a narrow window means a lot of skipping - keep the log alive
                    if dropped % 150 == 0:
                        self.log(f'  scanned {scanned} ads, {len(ads)} launched in the window '
                                 f'so far...')
                        if on_progress:
                            on_progress(ads)
                    if scan_ceiling and scanned >= scan_ceiling:
                        self.log(f'  scanned {scanned} ads for "{keyword}" and the window '
                                 f'is nearly empty - moving on', 'warn')
                        break
                    continue
                ads.append(row)
                if strict and len(ads) >= max_ads:
                    break

                if len(ads) and len(ads) % 25 == 0:
                    winners = sum(1 for a in ads if a['dupes'] >= 10)
                    self.log(f'  {len(ads)} ads  |  {winners} with 10+ duplicates')
                    if on_progress:
                        on_progress(ads)
        except Exception as e:
            self.log(f'"{keyword}" failed: {e.__class__.__name__}: {e}', 'error')

        if on_progress:
            on_progress(ads)
        if windowed and self.date_strict:
            self.log(f'Finished "{keyword}": {len(ads)} launched in the window '
                     f'({dropped} were running but started earlier)', 'ok')
        else:
            self.log(f'Finished "{keyword}": {len(ads)} ads', 'ok')
        return ads

    # ---------------------------------------------------------- green ocean
    def check_keyword(self, keyword, probe=30):
        """How crowded is this keyword? 0 ads found = green ocean."""
        self.start()
        ads = []
        error = ''
        try:
            for ad in self.paginate(query=keyword, max_ads=probe):
                ads.append(ad)
                if self._should_stop():
                    break
        except Exception as e:
            error = f'{e.__class__.__name__}: {e}'

        found = len(ads)
        advertisers = {a.page.id for a in ads if a.page and a.page.id}
        dates = [a.delivery_start_time for a in ads if a.delivery_start_time]
        top = max(ads, key=lambda a: a.collation_count or 1) if ads else None

        if error:
            verdict = 'ERROR'
        elif found == 0:
            verdict = 'GREEN OCEAN'
        elif found < 5:
            verdict = 'LOW COMPETITION'
        elif found < probe:
            verdict = 'COMPETITIVE'
        else:
            verdict = 'CROWDED'

        return {
            'keyword': keyword,
            'country': self.country,
            'ads_found': found,
            'capped': found >= probe,
            'advertisers': len(advertisers),
            'verdict': verdict,
            'green_ocean': verdict == 'GREEN OCEAN',
            'oldest_ad': _iso(min(dates)) if dates else '',
            'newest_ad': _iso(max(dates)) if dates else '',
            'top_page': (top.page.name if top and top.page else ''),
            'top_dupes': int((top.collation_count or 1) if top else 0),
            'error': error,
            'checked_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }

    # ------------------------------------------------------ competitor track
    def resolve_page(self, value, name_hint=''):
        """Page id from an id, an Ad Library URL, or an advertiser name."""
        c = self.start()
        value = (value or '').strip()
        # The competitor's stored "name" is very often just the raw link the
        # user pasted when adding it (there's no required separate name
        # field) rather than an actual advertiser name - a URL there is a
        # placeholder, not a usable search hint, so don't trust it as one.
        clean_hint = '' if not name_hint or name_hint.strip().lower().startswith(
            ('http://', 'https://')) else name_hint.strip()

        if value.isdigit():
            return value, clean_hint or value
        if 'facebook.com' in value or 'view_all_page_id' in value:
            pid = extract_page_id_from_url(value)
            if pid:
                return pid, clean_hint
            # Not a page-id link. A keyword-search Ad Library link
            # (ads/library/?q=Some+Brand&search_type=keyword_unordered, no
            # view_all_page_id) carries the searchable text in "q" - grab
            # that first, since the path has nothing useful (it's just
            # "ads/library/" followed by the query string) and falling
            # through to raw URL text as a search query finds nothing.
            q_param = parse_qs(urlparse(value).query).get('q', [''])[0]
            if q_param:
                value = clean_hint or q_param
            else:
                # vanity url -> use the last path segment as a name to search
                slug = value.rstrip('/').split('/')[-1].split('?')[0]
                value = clean_hint or slug.replace('.', ' ').replace('-', ' ')

        query = value or clean_hint
        if not query:
            return None, name_hint
        try:
            pages = c.search_pages(query=query, country=self.country)
        except Exception as e:
            self.log(f'  page search failed for "{query}": '
                     f'{e.__class__.__name__}: {e}', 'error')
            return None, name_hint
        if not pages:
            self.log(f'  no page found for "{query}"', 'warn')
            return None, name_hint

        # Big brands have one page per market (Glovo vs Glovo Maroc), and the
        # most-liked one often runs nothing locally - so prefer a candidate that
        # actually has ads in this country.
        ranked = sorted(pages, key=lambda p: p.page_like_count or 0, reverse=True)[:5]
        for p in ranked:
            if self._should_stop():
                break
            try:
                has_ads = next(iter(self.paginate(page_ids=[p.page_id],
                                                  search_type=SEARCH_PAGE,
                                                  max_ads=1)), None)
            except Exception:
                has_ads = None
            if has_ads is not None:
                self.log(f'  "{query}" -> page {p.page_id} ({p.page_name}, '
                         f'{p.page_like_count or 0:,} likes, running ads in {self.country})')
                return p.page_id, p.page_name

        best = ranked[0]
        self.log(f'  "{query}" -> page {best.page_id} ({best.page_name}) - '
                 f'no candidate is currently advertising in {self.country}', 'warn')
        return best.page_id, best.page_name

    def get_ad_video(self, library_id, page_id=''):
        """Best-effort video URL lookup for an ad scraped before rows started
        saving it directly (older stored runs only kept 'video'/'image' + thumb).
        Re-fetches the ad from the Ad Library by its archive id.

        get_ad_details() has two possible shapes depending on which approach
        found the ad: the detail-page route nests creative fields under a
        'snapshot' key, the page-scoped-search route returns them flat (same
        shape as a live search result) - handle both.
        """
        c = self.start()
        try:
            detail = c.client.get_ad_details(str(library_id), page_id or None)
        except Exception as e:
            self.log(f'  could not re-fetch ad {library_id}: {e.__class__.__name__}: {e}', 'warn')
            return ''
        snap = detail.get('snapshot') if isinstance(detail.get('snapshot'), dict) else detail
        videos = snap.get('videos') or []
        if videos:
            v = videos[0]
            url = v.get('video_hd_url') or v.get('video_url') or v.get('video_sd_url')
            if url:
                return url
        for card in (snap.get('cards') or []):
            url = card.get('video_hd_url') or card.get('video_sd_url')
            if url:
                return url
        return ''

    def count_page_ads(self, page_id, max_ads=300):
        """How many active ads a page is running right now (capped at max_ads).

        Lighter than snapshot_competitor: no creative text, no date parsing,
        just a count - used to show "total ads" next to a result row.
        """
        self.start()
        n = 0
        try:
            for _ in self.paginate(page_ids=[page_id], search_type=SEARCH_PAGE, max_ads=max_ads):
                n += 1
                if self._should_stop():
                    break
        except Exception as e:
            self.log(f'  page ad count failed: {e.__class__.__name__}: {e}', 'error')
        return n, n >= max_ads

    def download_page_media(self, page_id, out_root, max_ads=None, media_type='all',
                             dupe_filter='', on_progress=None):
        """Download image/video/thumbnail creatives for a page's ads into
        out_root/<PageName>_<page_id>/ - one subfolder per page, named from
        the first ad's advertiser name (unknown until then).

        media_type restricts what gets saved: 'images' (image creatives
        only), 'videos' (HD + SD video and their preview thumbnail), or
        'all' (everything, the default).

        dupe_filter: '' (no filter, the default) saves every ad. 'duplicates'
        skips ads Facebook hasn't grouped as a duplicate (collation_count < 2)
        and prefixes every saved file with dupN_, N being that ad's
        collation_count, so the duplication amount is visible in the
        filename.

        Returns (page_name, out_dir, stats, ads_meta). out_dir is None if no
        ads were found at all.
        """
        c = self.start()
        out_dir = None
        page_name = ''
        stats = {'ads': 0, 'images': 0, 'videos': 0, 'thumbnails': 0, 'failed': 0}
        ads_meta = []

        for ad in self.paginate(page_ids=[page_id], search_type=SEARCH_PAGE, max_ads=max_ads):
            if self._should_stop():
                break

            dup_count = int(ad.collation_count or 1)
            if dupe_filter == 'duplicates' and dup_count < 2:
                continue

            if out_dir is None:
                page_name = (ad.page.name if ad.page else '') or f'page_{page_id}'
                folder = f'{_safe_folder_name(page_name)}_{page_id}'
                out_dir = os.path.join(out_root, folder)
                os.makedirs(out_dir, exist_ok=True)
                self.log(f'Saving creatives to downloads/{folder}', 'ok')

            _restrict_creatives(ad, media_type)
            results = c.download_ad_media(ad, output_dir=out_dir)
            if dupe_filter == 'duplicates':
                results = _rename_with_dupe_count(results, dup_count)
            ok = [r for r in results if r.success]
            for r in ok:
                if r.media_type == 'image':
                    stats['images'] += 1
                elif r.media_type in ('video_hd', 'video_sd'):
                    stats['videos'] += 1
                elif r.media_type == 'thumbnail':
                    stats['thumbnails'] += 1
            stats['failed'] += len(results) - len(ok)
            stats['ads'] += 1

            creative = ad.creatives[0] if ad.creatives else None
            ads_meta.append({
                'id': ad.id,
                'text': ((creative.body if creative else '') or '')[:220],
                'started': _iso(ad.delivery_start_time),
                'files': len(ok),
                'dupes': dup_count,
            })

            self.log(f'  [{stats["ads"]}] ad {ad.id}: {len(ok)}/{len(results)} file(s) saved')
            if on_progress:
                on_progress(dict(stats))

        return page_name, out_dir, stats, ads_meta

    # ------------------------------------------------- ad-link downloads
    def _archive_ad(self, ad_id):
        """The public ad-archive page of one ad -> (node or None, page hint).

        https://www.facebook.com/ads/archive/?id=<ad id> embeds the whole ad
        (snapshot with media urls + page) as JSON. Returns the matching node
        and the page id found around it, which is used as a fallback hint.
        """
        client = self.start().client
        headers = dict(client._fingerprint.get_default_headers())
        headers['referer'] = client.AD_LIBRARY_URL
        headers['sec-fetch-site'] = 'same-origin'
        try:
            response = client._make_request('GET', _AD_ARCHIVE_URL,
                                            params={'id': str(ad_id)}, headers=headers)
        except Exception as e:
            self.log(f'  ad page request failed: {e.__class__.__name__}: {e}', 'warn')
            return None, ''
        status = getattr(response, 'status_code', 0)
        html = getattr(response, 'text', '') or ''
        if status != 200 or not html:
            self.log(f'  ad page answered HTTP {status}', 'warn')
            return None, ''
        nodes = _archive_nodes(html, ad_id)
        counts = Counter(_PAGE_ID_JSON_RE.findall(html))
        page_hint = counts.most_common(1)[0][0] if counts else ''
        return (nodes[0] if nodes else None), page_hint

    def linked_ad(self, ad_id, page_id=''):
        """Fetch one Ad Library ad (archive id) with its creative media urls.

        Tries, in order: the public ad-archive page (no page id needed), a
        page-scoped detail lookup, then a scan of that page's ads. Returns
        (Ad or None, page id that was used/found).
        """
        client = self.start().client
        node, page_hint = self._archive_ad(ad_id)
        if node is not None:
            try:
                ad = _ad_from_archive_node(node)
                return ad, str(node.get('page_id') or page_hint or '')
            except Exception as e:
                self.log(f'  could not read the ad data: {e.__class__.__name__}: {e}', 'warn')

        candidates = []
        for pid in (page_id, page_hint):
            pid = str(pid or '').strip()
            if pid.isdigit() and pid not in candidates:
                candidates.append(pid)

        for pid in candidates:
            if self._should_stop():
                break
            try:
                detail = client.get_ad_details(str(ad_id), page_id=pid)
                ad = Ad.from_graphql_response(detail)
                if ad.creatives:
                    return ad, pid
            except Exception:
                pass

        for pid in candidates:
            if self._should_stop():
                break
            self.log(f'  ad not on its archive page - scanning page {pid} for it', 'warn')
            try:
                for ad in self.paginate(page_ids=[pid], search_type=SEARCH_PAGE,
                                        max_ads=300):
                    if self._should_stop():
                        break
                    if str(ad.ad_library_id or ad.id) == str(ad_id):
                        return ad, pid
            except Exception as e:
                self.log(f'  page scan failed: {e.__class__.__name__}: {e}', 'warn')

        return None, (page_hint or page_id)

    def download_ad_links(self, links, out_root, media_type='all', on_progress=None):
        """Download creatives of individual Ad Library ads (links or ids).

        One subfolder per ad: out_root/<PageName>_<ad id>/, so a batch of
        links stays organised. Besides that, one main creative per ad (HD
        video first, then SD video, then the image) is copied to the top of
        the batch as 1.mp4, 2.mp4, ... in the order the links were given -
        a ready-to-use flat set. Links that cannot be resolved are logged and
        skipped - the rest of the batch still runs.

        Returns (label, out_dir, stats, ads_meta); out_dir is out_root.
        """
        collector = self.start()
        items, skipped = [], 0
        for raw in links:
            parsed = _parse_ad_link(raw)
            if parsed['ad_id']:
                items.append(parsed)
            else:
                skipped += 1
                if parsed['page_id']:
                    self.log(f'  skipped a page link ({raw[:70]}) - use '
                             f'"Download page creatives" for whole pages', 'warn')
                else:
                    self.log(f'  skipped (no ad id in it): {raw[:70]}', 'warn')

        stats = {'ads': 0, 'images': 0, 'videos': 0, 'thumbnails': 0, 'failed': 0,
                 'links': len(links), 'links_valid': len(items),
                 'links_done': 0, 'failed_links': skipped, 'flat': 0}
        ads_meta = []
        flat_names = []

        for i, parsed in enumerate(items, 1):
            if self._should_stop():
                break
            ad_id = parsed['ad_id']
            self.log(f'[{i}/{len(items)}] ad {ad_id}')
            try:
                ad, page_id = self.linked_ad(ad_id, parsed['page_id'])
                if ad is None:
                    stats['failed_links'] += 1
                    self.log('  could not find that ad - it may already be stopped or '
                             'removed (open it in the Ad Library while it is live and '
                             'copy the link again)', 'error')
                    continue
                page_name = (ad.page.name if ad.page else '') or f'ad {ad_id}'
                folder = f'{_safe_folder_name(page_name, "ad")}_{ad_id}'
                out_dir = os.path.join(out_root, folder)
                os.makedirs(out_dir, exist_ok=True)
                self.log(f'  {page_name} -> downloads/{os.path.basename(out_root)}/{folder}', 'ok')
                _restrict_creatives(ad, media_type)
                results = collector.download_ad_media(ad, output_dir=out_dir)
                ok = [r for r in results if r.success]
                for r in ok:
                    if r.media_type == 'image':
                        stats['images'] += 1
                    elif r.media_type in ('video_hd', 'video_sd'):
                        stats['videos'] += 1
                    elif r.media_type == 'thumbnail':
                        stats['thumbnails'] += 1
                stats['failed'] += len(results) - len(ok)
                stats['ads'] += 1
                creative = ad.creatives[0] if ad.creatives else None
                ads_meta.append({
                    'id': str(ad.id),
                    'page': page_name,
                    'text': ((creative.body if creative else '') or '')[:220],
                    'started': _iso(ad.delivery_start_time),
                    'files': len(ok),
                })
                self.log(f'  [{stats["ads"]}] ad {ad_id}: {len(ok)}/{len(results)} '
                         f'file(s) saved', 'ok' if ok else 'warn')

                # One flat, numbered copy per ad at the top of the batch.
                flat = _main_creative_file(ok) if ok else ''
                if flat:
                    number = len(flat_names) + 1
                    ext = os.path.splitext(flat)[1].lower() or '.bin'
                    flat_name = f'{number}{ext}'
                    try:
                        shutil.copy2(flat, os.path.join(out_root, flat_name))
                        flat_names.append(flat_name)
                        stats['flat'] = len(flat_names)
                        self.log(f'  copied as {flat_name} (top of the batch)')
                    except OSError as e:
                        self.log(f'  could not copy the numbered file: {e}', 'warn')

                if not ok:
                    try:
                        os.rmdir(out_dir)   # nothing kept - don't leave an empty folder
                    except OSError:
                        pass
            except Exception as e:
                stats['failed_links'] += 1
                self.log(f'  FAILED: {e.__class__.__name__}: {e}', 'error')
            finally:
                stats['links_done'] = i
                if on_progress:
                    on_progress(dict(stats))
            if self.delay and i < len(items) and not self._should_stop():
                time.sleep(self.delay)

        if flat_names:
            self.log(f'  {len(flat_names)} main creative(s) copied to the top of the '
                     f'batch as 1..{len(flat_names)}', 'ok')
        label = (f'{len(items)} linked ad' if len(items) != 1 else '1 linked ad')
        return label, out_root, stats, ads_meta

    def snapshot_competitor(self, page_id=None, page_name='', hint='', max_ads=400):
        """One measurement of a competitor: ads now, launch dates, top ads."""
        self.start()

        if not page_id:
            try:
                page_id, resolved = self.resolve_page(hint or page_name, page_name)
            except Exception as e:
                self.log(f'  page resolution failed: {e.__class__.__name__}: {e}', 'error')
                page_id, resolved = None, ''
            page_name = page_name or resolved

        label = page_name or page_id or '?'
        self.log(f'Checking competitor: {label}')

        ads = []
        if page_id:
            try:
                for ad in self.paginate(page_ids=[page_id], search_type=SEARCH_PAGE,
                                        max_ads=max_ads):
                    ads.append(ad)
                    if self._should_stop():
                        break
            except Exception as e:
                self.log(f'  collection failed: {e.__class__.__name__}: {e}', 'error')
        else:
            self.log('  no page id - falling back to a keyword search '
                     '(approximate numbers)', 'warn')
            try:
                for ad in self.paginate(query=page_name, max_ads=max_ads):
                    ads.append(ad)
                    if self._should_stop():
                        break
            except Exception as e:
                self.log(f'  search failed: {e.__class__.__name__}: {e}', 'error')

        # A stored page id that suddenly returns nothing is usually the wrong
        # market (global page instead of the local one) - try to re-resolve once.
        if page_id and not ads and (page_name or hint) and not self._should_stop():
            self.log('  0 ads on the saved page - re-resolving the advertiser...', 'warn')
            try:
                new_id, new_name = self.resolve_page(hint or page_name, page_name)
            except Exception as e:
                self.log(f'  re-resolution failed: {e.__class__.__name__}: {e}', 'error')
                new_id, new_name = None, ''
            if new_id and new_id != page_id:
                self.log(f'  switching to page {new_id}', 'ok')
                page_id, page_name = new_id, (new_name or page_name)
                try:
                    for ad in self.paginate(page_ids=[page_id], search_type=SEARCH_PAGE,
                                            max_ads=max_ads):
                        ads.append(ad)
                        if self._should_stop():
                            break
                except Exception as e:
                    self.log(f'  collection failed: {e.__class__.__name__}: {e}', 'error')

        # Prefer the advertiser's real name straight off the ad data over
        # whatever "name" was passed in - in practice that's usually just the
        # raw link/id the user pasted when adding the competitor (the add
        # form has no separate required name field), so trusting it here
        # left every resolved competitor permanently displayed as a giant
        # raw URL instead of its actual page name.
        if ads and ads[0].page and ads[0].page.name:
            page_name = ads[0].page.name

        dates = [a.delivery_start_time for a in ads if a.delivery_start_time]
        variants = sum((a.collation_count or 1) for a in ads)
        top = sorted(ads, key=lambda a: a.collation_count or 1, reverse=True)[:5]

        # Full per-ad inventory for this snapshot so "advertiser stability" can
        # later tell which ads stayed live and which were closed between checks.
        ad_rows = [{
            'library_id': str(a.ad_library_id or a.id),
            'started': _iso(a.delivery_start_time),
            'dupes': int(a.collation_count or 1),
        } for a in ads]

        capped = len(ads) >= max_ads
        if capped:
            self.log(f'  hit the {max_ads} ad cap - the real total is higher, '
                     f'raise "max ads / competitor" for exact tracking', 'warn')

        snap = {
            'checked_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'country': self.country,
            'page_id': page_id or '',
            'page_name': page_name or label,
            'active_ads': len(ads),
            'variants': variants,
            'ads': ad_rows,
            'capped': capped,
            'exact': bool(page_id),
            'first_launch': _iso(min(dates)) if dates else '',
            'newest_ad': _iso(max(dates)) if dates else '',
            'top_ads': [{
                'library_id': str(a.ad_library_id or a.id),
                'dupes': int(a.collation_count or 1),
                'started': _iso(a.delivery_start_time),
                'text': ((a.creatives[0].body if a.creatives and a.creatives[0].body
                          else '') or '')[:220],
                'link': ((a.creatives[0].link_url if a.creatives else '') or ''),
            } for a in top],
        }
        self.log(f'  {snap["page_name"]}: {snap["active_ads"]} ads '
                 f'({variants} with duplicates)'
                 + (f' | first launch {snap["first_launch"]}' if snap['first_launch'] else ''),
                 'ok')
        return snap
