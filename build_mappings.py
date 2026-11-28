#!/usr/bin/env python3
"""
build_mappings.py - ververst anime_mappings.db voor Otaku Testing.

Principes
  * Bestaande gevulde waarden worden NOOIT overschreven (alleen lege velden
    worden aangevuld). Uitzonderingen staan in ALLOWED_CHANGES hieronder.
  * overrides.json wint altijd (jouw handmatige correcties).
  * Alleen standaardbibliotheek van Python; geen pip nodig.

Volgorde van bronnen (elke bron vult alleen lege velden aan)
  1. Eigen database (anime_mappings.db in deze repository). Bestaat die nog niet,
     dan wordt de database van de oorspronkelijke ontwikkelaar gedownload.
  2. Database van de ontwikkelaar (voor het geval hij weer updates maakt)
  3. Fribb's anime-lists          (ID's en TVDB-seizoen)
  4. Anime Offline Database       (titels, posters, status, extra ID's)
  5. Trakt  (optioneel, TRAKT_CLIENT_ID)  -> TMDB/TVDB/IMDb via Trakt-ID
  6. TMDB   (optioneel, TMDB_API_KEY)     -> zoeken op titel + jaar
  7. overrides.json
"""
import argparse
import collections
import datetime
import difflib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

UPSTREAM_DB_URL = 'https://github.com/Goldenfreddy0703/Otaku-Mappings/raw/refs/heads/main/anime_mappings.db'
FRIBB_URL = 'https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-full.json'
AOD_URL = 'https://github.com/manami-project/anime-offline-database/releases/latest/download/anime-offline-database-minified.json'
TMDB_BASE = os.environ.get('TMDB_BASE_URL', 'https://api.themoviedb.org/3').rstrip('/')
TRAKT_BASE = os.environ.get('TRAKT_BASE_URL', 'https://api.trakt.tv').rstrip('/')
MAL_PIC_PREFIX = 'https://cdn.myanimelist.net/images/anime/'

UNIQUE_COLS = ['anilist_id', 'kitsu_id', 'anidb_id', 'simkl_id']   # UNIQUE-indexen in de database
TMDB_TYPES = {'TV', 'ONA', 'MOVIE'}          # soorten die we op TMDB gaan zoeken
STATUS_RANK = {'UNKNOWN': 0, 'UPCOMING': 1, 'ONGOING': 2, 'FINISHED': 3}
RETRY_DAYS = 30                               # 'niets gevonden' en 'twijfel' pas na zoveel dagen opnieuw proberen
TODAY = datetime.date.today()

log_lines = []


def log(msg):
    print(msg, flush=True)
    log_lines.append(msg)


# ----------------------------------------------------------------------------
# Hulpfuncties
# ----------------------------------------------------------------------------
def is_num(v):
    """True voor een bruikbaar numeriek ID (int of cijfertekst > 0)."""
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return v > 0
    return isinstance(v, str) and v.strip().isdigit() and int(v) > 0


def empty(v):
    return v is None or v == '' or v == 0


def to_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def http_get(url, headers=None, params=None, timeout=120, retries=3, binary=False):
    if params:
        url = url + ('&' if '?' in url else '?') + urllib.parse.urlencode(params)
    hdrs = {'User-Agent': 'otaku-mappings-builder/1.0'}
    if headers:
        hdrs.update(headers)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
            return data if binary else json.loads(data.decode('utf-8'))
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (401, 403, 404):
                raise
            wait = 2 ** attempt
            if e.code == 429:
                try:
                    wait = max(wait, int(e.headers.get('Retry-After', wait)))
                except (TypeError, ValueError):
                    pass
            time.sleep(min(wait, 30))
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
            last = e
            time.sleep(2 ** attempt)
    raise last


def load_json_source(path_or_none, url, label):
    if path_or_none:
        with open(path_or_none, 'rb') as f:
            return json.loads(f.read().decode('utf-8'))
    log(f'Downloaden: {label}')
    return http_get(url)


def norm(s):
    s = unicodedata.normalize('NFKD', s or '').lower()
    return re.sub(r'[\W_]+', '', s)


SEASON_RE = re.compile(
    r'(\b(\d+(st|nd|rd|th)|second|third|fourth|final)\s+season\b|\bseason\s*\d+\b|\bpart\s*\d+\b|\bs\d+\b|\b(ii|iii|iv|v)\b$|\b\d+$)',
    re.I)


CJK_RE = re.compile(r'[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]')


def strip_season(title):
    t = SEASON_RE.sub(' ', title or '')
    t = re.sub(r'\s+', ' ', t).strip(' -:')
    return t


def sim(a, b):
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


# ----------------------------------------------------------------------------
# Database
# ----------------------------------------------------------------------------
class Store:
    def __init__(self, path):
        con = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
        con.row_factory = sqlite3.Row
        self.cols = [r[1] for r in con.execute('PRAGMA table_info(anime)')]
        self.rows = {}
        for r in con.execute('SELECT * FROM anime'):
            self.rows[r['mal_id']] = dict(r)
        con.close()
        self.orig = {m: dict(r) for m, r in self.rows.items()}
        self.used = {c: {} for c in UNIQUE_COLS}
        for m, r in self.rows.items():
            for c in UNIQUE_COLS:
                if not empty(r.get(c)):
                    self.used[c][r[c]] = m
        self.stats = collections.defaultdict(collections.Counter)
        self.allowed_changes = set()
        self.conflicts = 0

    def new_row(self, mal):
        row = {c: None for c in self.cols}
        row['mal_id'] = mal
        self.rows[mal] = row
        return row

    def usable(self, mal):
        r = self.rows[mal]
        return is_num(r.get('thetvdb_id')) or is_num(r.get('themoviedb_id'))

    def fill(self, mal, col, val, source):
        """Vul alleen een leeg veld. Geeft True als er iets is gezet."""
        if val is None or val == '':
            return False
        row = self.rows[mal]
        cur = row.get(col)
        if col == 'thetvdb_id':
            # tekstlabels als 'movie', 'OVA' of 'hentai' zijn geen echt ID: die mag een echt ID vervangen
            if not empty(cur) and is_num(cur):
                return False
            if not empty(cur) and not is_num(val):
                return False
            if not empty(cur):
                self.allowed_changes.add((mal, col))
        elif not empty(cur):
            return False
        if col in UNIQUE_COLS:
            owner = self.used[col].get(val)
            if owner is not None and owner != mal:
                self.conflicts += 1
                return False
            self.used[col][val] = mal
        row[col] = val
        self.stats[source][col] += 1
        return True

    def force(self, mal, col, val, source):
        """Gebruikt door overrides: overschrijft ook gevulde waarden."""
        row = self.rows[mal]
        if col in UNIQUE_COLS:
            owner = self.used[col].get(val)
            if owner is not None and owner != mal:
                self.conflicts += 1
                log(f'  override overgeslagen: {col}={val} hoort al bij MAL {owner}')
                return False
            old = row.get(col)
            if not empty(old) and self.used[col].get(old) == mal:
                del self.used[col][old]
            self.used[col][val] = mal
        if row.get(col) != val:
            if not empty(row.get(col)):
                self.allowed_changes.add((mal, col))
            row[col] = val
            self.stats[source][col] += 1
        return True

    def changes(self):
        new_rows, upd = [], []
        for m, r in self.rows.items():
            if m not in self.orig:
                new_rows.append(m)
            elif r != self.orig[m]:
                upd.append(m)
        return new_rows, upd


def metrics(store):
    rows = list(store.rows.values())

    def pct(sel):
        n = len(sel)
        k = sum(1 for r in sel if is_num(r.get('thetvdb_id')) or is_num(r.get('themoviedb_id')))
        return n, k
    out = {}
    out['alles'] = pct(rows)
    out['TV-series'] = pct([r for r in rows if r.get('anime_media_type') == 'TV'])
    out['films'] = pct([r for r in rows if r.get('anime_media_type') == 'MOVIE'])
    out['ONA (o.a. donghua)'] = pct([r for r in rows if r.get('anime_media_type') == 'ONA'])
    out['TV lopend of aankomend'] = pct([r for r in rows if r.get('anime_media_type') == 'TV'
                                         and r.get('status') in ('ONGOING', 'UPCOMING')])
    return out


# ----------------------------------------------------------------------------
# Bronnen
# ----------------------------------------------------------------------------
def get_upstream_path(data_path):
    """Pad naar de database van de ontwikkelaar (lokaal bestand of download)."""
    if data_path:
        return data_path
    log('Downloaden: database van de oorspronkelijke ontwikkelaar')
    path = os.path.join(tempfile.mkdtemp(prefix='upstream_'), 'upstream.db')
    with open(path, 'wb') as f:
        f.write(http_get(UPSTREAM_DB_URL, binary=True))
    return path


def apply_upstream(store, up):
    added = 0
    for m, r in up.rows.items():
        if m not in store.rows:
            store.new_row(m)
            store.stats['ontwikkelaar']['nieuwe rijen'] += 1
            added += 1
        for c in up.cols:
            if c == 'mal_id':
                continue
            if c in store.cols:
                store.fill(m, c, r.get(c), 'ontwikkelaar')


def apply_fribb(store, fribb):
    for e in fribb:
        mals = e.get('mal_id')
        if mals is None:
            continue
        if not isinstance(mals, list):
            mals = [mals]
        for mal in mals:
            mal = to_int(mal)
            if not mal:
                continue
            if mal not in store.rows:
                store.new_row(mal)
                store.stats['Fribb']['nieuwe rijen'] += 1
            row = store.rows[mal]
            typ = (e.get('type') or '').upper() or None
            store.fill(mal, 'anime_media_type', typ, 'Fribb')
            for col, key in (('anilist_id', 'anilist_id'), ('kitsu_id', 'kitsu_id'),
                             ('anidb_id', 'anidb_id'), ('simkl_id', 'simkl_id')):
                store.fill(mal, col, to_int(e.get(key)), 'Fribb')
            tvdb = to_int(e.get('tvdb_id') if e.get('tvdb_id') is not None else e.get('thetvdb_id'))
            # Seizoen alleen zetten bij een TVDB-ID dat wij zelf nieuw invullen; bestaande rijen laten we met rust,
            # want Otaku gebruikt het seizoen voor afleveringnummering en dat willen we niet ongemerkt veranderen.
            if tvdb and store.fill(mal, 'thetvdb_id', tvdb, 'Fribb'):
                season = (e.get('season') or {}).get('tvdb') if isinstance(e.get('season'), dict) else None
                if to_int(season) is not None:
                    store.fill(mal, 'thetvdb_season', to_int(season), 'Fribb')
            tmdb = e.get('themoviedb_id')
            val = None
            is_movie = (row.get('anime_media_type') or typ) == 'MOVIE'
            if isinstance(tmdb, dict):
                val = tmdb.get('movie') if is_movie else tmdb.get('tv')
            elif tmdb is not None:
                val = tmdb
            store.fill(mal, 'themoviedb_id', to_int(val), 'Fribb')
            imdb = e.get('imdb_id')
            if isinstance(imdb, list):
                imdb = imdb[0] if imdb else None
            store.fill(mal, 'imdb_id', imdb if isinstance(imdb, str) and imdb.startswith('tt') else None, 'Fribb')


SRC_RE = {
    'mal': re.compile(r'myanimelist\.net/anime/(\d+)'),
    'anilist_id': re.compile(r'anilist\.co/anime/(\d+)'),
    'kitsu_id': re.compile(r'kitsu\.(?:app|io)/anime/(\d+)'),
    'anidb_id': re.compile(r'anidb\.net/anime/(\d+)'),
    'simkl_id': re.compile(r'simkl\.com/anime/(\d+)'),
}


def index_aod(aod):
    idx = {}
    for e in aod.get('data', []):
        ids = {}
        for s in e.get('sources', []):
            for key, rx in SRC_RE.items():
                m = rx.search(s)
                if m:
                    ids[key] = int(m.group(1))
        if 'mal' in ids:
            e['_ids'] = ids
            idx[ids['mal']] = e
    return idx


def apply_aod(store, idx):
    for mal, row in store.rows.items():
        e = idx.get(mal)
        if not e:
            continue
        for col in UNIQUE_COLS:
            store.fill(mal, col, e['_ids'].get(col), 'AOD')
        was_new = mal not in store.orig
        needs_meta = empty(row.get('mal_title')) or empty(row.get('mal_picture'))
        if was_new or needs_meta:
            store.fill(mal, 'mal_title', e.get('title'), 'AOD')
            pic = e.get('picture') or ''
            if pic.startswith(MAL_PIC_PREFIX):
                store.fill(mal, 'mal_picture', pic[len(MAL_PIC_PREFIX):], 'AOD')
            typ = (e.get('type') or '').upper()
            if typ and typ != 'UNKNOWN':
                store.fill(mal, 'anime_media_type', typ, 'AOD')
            store.fill(mal, 'global_media_type', 'movie' if typ == 'MOVIE' else 'show', 'AOD')
            eps = e.get('episodes') or 0
            if eps > 0:
                store.fill(mal, 'anime_media_episodes', f'1 - {eps}', 'AOD')
                store.fill(mal, 'global_media_episodes', f'1 - {eps}', 'AOD')
            dur = (e.get('duration') or {}).get('value')
            if dur:
                store.fill(mal, 'duration', int(dur), 'AOD')
            med = (e.get('score') or {}).get('median')
            if med:
                store.fill(mal, 'score', round(float(med), 2), 'AOD')
        # status verversen voor series waarvan de status nog kan veranderen
        # alleen vooruit in de tijd: UNKNOWN -> UPCOMING -> ONGOING -> FINISHED, nooit terug
        st = e.get('status')
        cur = row.get('status')
        if st and (empty(cur) or STATUS_RANK.get(st, -1) > STATUS_RANK.get(cur, -1)):
            if not empty(cur):
                store.allowed_changes.add((mal, 'status'))
            row['status'] = st
            store.stats['AOD']['status ververst'] += 1


# ----------------------------------------------------------------------------
# Trakt (optioneel)
# ----------------------------------------------------------------------------
def run_trakt(store, cache, max_rows):
    key = os.environ.get('TRAKT_CLIENT_ID', '').strip()
    if not key:
        log('Trakt: overgeslagen (geen TRAKT_CLIENT_ID).')
        return
    tc = cache.setdefault('trakt', {})
    todo = [m for m, r in store.rows.items()
            if not store.usable(m) and is_num(r.get('trakt_id')) and str(m) not in tc
            and r.get('anime_media_type') in ('TV', 'ONA', 'MOVIE', 'OVA', 'SPECIAL')]
    todo.sort(reverse=True)
    log(f'Trakt: {len(todo)} series om op te zoeken (max {max_rows} per run).')
    done = 0
    errors = 0
    for m in todo[:max_rows]:
        r = store.rows[m]
        kind = 'movie' if r.get('anime_media_type') == 'MOVIE' else 'show'
        try:
            res = http_get(f'{TRAKT_BASE}/search/trakt/{int(r["trakt_id"])}', params={'type': kind},
                           headers={'trakt-api-version': '2', 'trakt-api-key': key, 'Content-Type': 'application/json'},
                           timeout=30)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                log(f'Trakt: sleutel geweigerd ({e.code}); stap afgebroken.')
                return
            tc[str(m)] = {'checked': TODAY.isoformat(), 'status': 'error'}
            continue
        except Exception as e:  # noqa
            log(f'Trakt: fout bij MAL {m}: {e}')
            errors += 1
            if errors >= 5:
                log('Trakt: 5 fouten; stap afgebroken (volgende run probeert opnieuw).')
                return
            continue
        errors = 0
        time.sleep(0.25)
        ids = {}
        if res:
            ids = (res[0].get(kind) or {}).get('ids') or {}
        tc[str(m)] = {'checked': TODAY.isoformat(), 'status': 'ok' if ids else 'none',
                      'tmdb': ids.get('tmdb'), 'tvdb': ids.get('tvdb')}
        if ids.get('tmdb'):
            store.fill(m, 'themoviedb_id', to_int(ids['tmdb']), 'Trakt')
        if ids.get('tvdb') and kind == 'show':
            store.fill(m, 'thetvdb_id', to_int(ids['tvdb']), 'Trakt')
        imdb = ids.get('imdb')
        if isinstance(imdb, str) and imdb.startswith('tt'):
            store.fill(m, 'imdb_id', imdb, 'Trakt')
        done += 1
    log(f'Trakt: {done} opgezocht.')


# ----------------------------------------------------------------------------
# TMDB (optioneel)
# ----------------------------------------------------------------------------
class TMDB:
    def __init__(self, key):
        self.key = key
        self.search_cache = {}
        self.requests = 0

    def get(self, path, **params):
        params['api_key'] = self.key
        self.requests += 1
        time.sleep(0.03)
        return http_get(f'{TMDB_BASE}{path}', params=params, timeout=30)

    def search(self, kind, query):
        k = (kind, query)
        if k not in self.search_cache:
            res = self.get(f'/search/{kind}', query=query, include_adult='false', language='en-US', page=1)
            self.search_cache[k] = (res.get('results') or [])[:10]
        return self.search_cache[k]


def result_year(r):
    d = r.get('first_air_date') or r.get('release_date') or ''
    return int(d[:4]) if d[:4].isdigit() else None


def titles_for(row, aod_entry):
    titles = []
    if aod_entry:
        titles.append(aod_entry.get('title'))
        titles.extend(aod_entry.get('synonyms') or [])
    titles.insert(1 if titles else 0, row.get('mal_title'))
    seen, out = set(), []
    for t in titles:
        if not t or len(t) > 90:
            continue
        n = norm(t)
        if n and n not in seen:
            seen.add(n)
            out.append(t)
    return out


def match_row(tmdb, row, aod_entry):
    """Geeft ('match', id) / ('review', [kandidaten]) / ('none', None)."""
    typ = row.get('anime_media_type')
    kind = 'movie' if typ == 'MOVIE' else 'tv'
    year = ((aod_entry or {}).get('animeSeason') or {}).get('year')
    titles = titles_for(row, aod_entry)
    if not titles:
        return 'none', None
    chosen = titles[:4]
    cjk = next((t for t in titles[4:] if CJK_RE.search(t)), None)   # originele Chinese/Japanse titel zoekt vaak het best
    if cjk:
        chosen.append(cjk)
    queries = [(t, False) for t in chosen]
    base = titles[0]
    stripped = strip_season(base)
    if stripped and norm(stripped) != norm(base) and len(norm(stripped)) >= 4:
        queries.append((stripped, True))
    my_norms = [norm(t) for t in titles]
    accepted, cands = {}, {}
    for q, variant in queries:
        for r in tmdb.search(kind, q):
            if 16 not in (r.get('genre_ids') or []):
                continue
            names = [norm(r.get('name') or r.get('title')), norm(r.get('original_name') or r.get('original_title'))]
            s = max([sim(a, b) for a in my_norms for b in names if b] or [0.0])
            ry = result_year(r)
            yd = abs(ry - year) if (ry and year) else None
            rid = r['id']
            if not variant and ((s >= 0.85 and yd == 0) or (s >= 0.93 and yd == 1) or (s >= 0.97 and yd is None)):
                accepted[rid] = max(accepted.get(rid, 0), s)
            sequel = s >= 0.9 and ry and year and ry <= year          # zelfde serie, ouder jaar: waarschijnlijk een vervolgseizoen
            if (s >= 0.6 and (yd is None or yd <= 1)) or sequel:
                score = s - 0.1 * (yd or 0) + (0.05 if sequel else 0)
                note = 'vervolgseizoen?' if sequel and (yd or 0) > 1 else ''
                if rid not in cands or score > cands[rid]['score']:
                    cands[rid] = {'id': rid, 'name': r.get('name') or r.get('title'), 'year': ry,
                                  'score': round(score, 3), 'note': note}
        if len(accepted) == 1 and not variant:
            break
    if len(accepted) == 1:
        return 'match', next(iter(accepted))
    if len(accepted) > 1:
        for rid in accepted:
            cands.setdefault(rid, {'id': rid, 'name': '?', 'year': None, 'score': accepted[rid], 'note': ''})
        return 'review', sorted(cands.values(), key=lambda c: -c['score'])[:3]
    if cands:
        return 'review', sorted(cands.values(), key=lambda c: -c['score'])[:3]
    return 'none', None


def run_tmdb(store, cache, aod_idx, overrides, max_rows, priority):
    key = os.environ.get('TMDB_API_KEY', '').strip()
    if not key:
        log('TMDB: overgeslagen (geen TMDB_API_KEY).')
        return
    tc = cache.setdefault('tmdb', {})

    def due(m):
        c = tc.get(str(m))
        if not c:
            return True
        if c.get('status') == 'match':
            return False
        try:
            age = (TODAY - datetime.date.fromisoformat(c['checked'])).days
        except Exception:  # noqa
            return True
        return age >= RETRY_DAYS

    todo = [m for m, r in store.rows.items()
            if not store.usable(m) and r.get('anime_media_type') in TMDB_TYPES
            and str(m) not in overrides and r.get('status') != 'UNKNOWN' and due(m)]

    def order(m):
        r = store.rows[m]
        live = 0 if r.get('status') in ('ONGOING', 'UPCOMING') else 1
        kind = 1 if r.get('anime_media_type') == 'MOVIE' else 0
        return (0 if m in priority else 1, live, kind, -m)
    todo.sort(key=order)
    log(f'TMDB: {len(todo)} series om op te zoeken (max {max_rows} per run).')
    tmdb = TMDB(key)
    counts = collections.Counter()
    streak = 0
    for m in todo[:max_rows]:
        row = store.rows[m]
        try:
            status, res = match_row(tmdb, row, aod_idx.get(m))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                log(f'TMDB: sleutel geweigerd ({e.code}); stap afgebroken.')
                break
            counts['fout'] += 1
            streak += 1
            if streak >= 5:
                log('TMDB: 5 fouten achter elkaar; stap afgebroken (volgende run probeert opnieuw).')
                break
            continue
        except Exception as e:  # noqa
            counts['fout'] += 1
            streak += 1
            log(f'  TMDB-fout bij MAL {m}: {e}')
            if streak >= 5:
                log('TMDB: 5 fouten achter elkaar; stap afgebroken (volgende run probeert opnieuw).')
                break
            continue
        streak = 0
        entry = {'checked': TODAY.isoformat(), 'status': status}
        if status == 'match':
            kind = 'movie' if row.get('anime_media_type') == 'MOVIE' else 'tv'
            entry['tmdb'] = res
            entry['kind'] = kind
            store.fill(m, 'themoviedb_id', res, 'TMDB')
            try:
                ext = tmdb.get(f'/{kind}/{res}/external_ids')
                if kind == 'tv' and ext.get('tvdb_id'):
                    store.fill(m, 'thetvdb_id', to_int(ext['tvdb_id']), 'TMDB')
                if isinstance(ext.get('imdb_id'), str) and ext['imdb_id'].startswith('tt'):
                    store.fill(m, 'imdb_id', ext['imdb_id'], 'TMDB')
            except Exception as e:  # noqa
                log(f'  external_ids mislukt voor MAL {m}: {e}')
        elif status == 'review':
            entry['candidates'] = res
        tc[str(m)] = entry
        counts[status] += 1
    log(f'TMDB: {tmdb.requests} verzoeken; ' + ', '.join(f'{k}={v}' for k, v in counts.items()))
    store.stats['TMDB']['zeker (automatisch)'] = counts['match']


# ----------------------------------------------------------------------------
# Overrides
# ----------------------------------------------------------------------------
OVERRIDE_COLS = {'thetvdb_id', 'themoviedb_id', 'imdb_id', 'thetvdb_season', 'thetvdb_part', 'trakt_id',
                 'anilist_id', 'kitsu_id', 'anidb_id', 'simkl_id', 'mal_title', 'anime_media_type', 'status'}


def load_overrides(path):
    if not os.path.exists(path):
        return {}
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
    return {k: v for k, v in data.items() if not k.startswith('_') and isinstance(v, dict)}


def apply_overrides(store, overrides):
    applied = 0
    for k, vals in overrides.items():
        mal = to_int(k)
        if not mal:
            log(f'  override genegeerd (geen geldig MAL-ID): {k}')
            continue
        valid = {c: v for c, v in vals.items() if c in OVERRIDE_COLS and v is not None}
        for c in vals:
            if not c.startswith('_') and c not in OVERRIDE_COLS:
                log(f'  override: onbekend veld {c!r} bij MAL {mal} genegeerd')
        if not valid:
            continue
        if mal not in store.rows:
            store.new_row(mal)
            store.stats['overrides']['nieuwe rijen'] += 1
        for col, val in valid.items():
            if col.endswith('_id') and col != 'imdb_id':
                val = to_int(val)
                if val is None:
                    log(f'  override: {col} bij MAL {mal} is geen getal')
                    continue
            if store.force(mal, col, val, 'overrides'):
                applied += 1
    return applied


def enrich_overrides(store, overrides):
    """Heeft een override wel een TMDB-ID maar geen TVDB-ID, dan halen we die (en IMDb) bij TMDB op.
    Fanart.tv gebruikt voor series het TVDB-ID, dus dat scheelt je handmatig zoeken."""
    key = os.environ.get('TMDB_API_KEY', '').strip()
    if not key:
        return
    tmdb = TMDB(key)
    for k in overrides:
        mal = to_int(k)
        row = store.rows.get(mal)
        if not row or not is_num(row.get('themoviedb_id')):
            continue
        kind = 'movie' if row.get('anime_media_type') == 'MOVIE' else 'tv'
        if kind == 'tv' and is_num(row.get('thetvdb_id')) and not empty(row.get('imdb_id')):
            continue
        try:
            ext = tmdb.get(f"/{kind}/{int(row['themoviedb_id'])}/external_ids")
        except Exception as e:  # noqa
            log(f'  external_ids voor override MAL {mal} mislukt: {e}')
            continue
        if kind == 'tv' and ext.get('tvdb_id'):
            store.fill(mal, 'thetvdb_id', to_int(ext['tvdb_id']), 'overrides')
        if isinstance(ext.get('imdb_id'), str) and ext['imdb_id'].startswith('tt'):
            store.fill(mal, 'imdb_id', ext['imdb_id'], 'overrides')


# ----------------------------------------------------------------------------
# Wegschrijven en controles
# ----------------------------------------------------------------------------
def write_db(store, base_path, out_path):
    new_rows, upd = store.changes()
    if not new_rows and not upd:
        if not os.path.exists(out_path):
            shutil.copyfile(base_path, out_path)
            log('Startdatabase weggeschreven (geen wijzigingen).')
            return True
        log('Geen wijzigingen in de database; bestand blijft ongewijzigd.')
        return False

    # controle: gevulde waarden mogen niet veranderd zijn, behalve de toegestane uitzonderingen
    for m in upd:
        for c in store.cols:
            old, new = store.orig[m].get(c), store.rows[m].get(c)
            if old != new and not empty(old) and (m, c) not in store.allowed_changes:
                raise SystemExit(f'CONTROLE MISLUKT: MAL {m} veld {c} veranderde van {old!r} naar {new!r}')
    if len(store.rows) < len(store.orig):
        raise SystemExit('CONTROLE MISLUKT: er zijn rijen verdwenen')

    tmp = out_path + '.tmp'
    shutil.copyfile(base_path, tmp)
    con = sqlite3.connect(tmp)
    cols = [c for c in store.cols if c != 'mal_id']
    for m in upd:
        r, o = store.rows[m], store.orig[m]
        ch = [c for c in cols if r.get(c) != o.get(c)]
        con.execute(f'UPDATE anime SET {", ".join(c + "=?" for c in ch)} WHERE mal_id=?',
                    [r[c] for c in ch] + [m])
    for m in new_rows:
        r = store.rows[m]
        con.execute(f'INSERT INTO anime ({", ".join(store.cols)}) VALUES ({", ".join("?" for _ in store.cols)})',
                    [r.get(c) for c in store.cols])
    con.commit()
    res = con.execute('PRAGMA integrity_check').fetchone()[0]
    n = con.execute('SELECT COUNT(*) FROM anime').fetchone()[0]
    con.close()
    if res != 'ok' or n != len(store.rows):
        os.remove(tmp)
        raise SystemExit(f'CONTROLE MISLUKT: integrity_check={res}, rijen={n}/{len(store.rows)}')
    os.replace(tmp, out_path)
    log(f'Database bijgewerkt: {len(upd)} rijen gewijzigd, {len(new_rows)} rijen toegevoegd.')
    return True


def write_review(store, cache, aod_idx, path, limit=150):
    tc = cache.get('tmdb', {})
    items = [(int(m), c) for m, c in tc.items() if c.get('status') == 'review' and int(m) in store.rows
             and not store.usable(int(m))]
    items.sort(key=lambda x: (0 if store.rows[x[0]].get('status') in ('ONGOING', 'UPCOMING') else 1, -x[0]))
    lines = ['# Controlelijst TMDB', '',
             'Hier twijfelt het script. Controleer de link; klopt het, kopieer dan de laatste kolom in `overrides.json`.',
             'Staat de juiste serie er niet bij, zoek hem zelf op en gebruik hetzelfde formaat.', '',
             f'Totaal te controleren: **{len(items)}** (hieronder de {min(limit, len(items))} nieuwste).', '',
             '| MAL | Titel | Kandidaat (TMDB) | Regel voor overrides.json |', '|---|---|---|---|']
    for m, c in items[:limit]:
        row = store.rows[m]
        kind = 'movie' if row.get('anime_media_type') == 'MOVIE' else 'tv'
        title = (row.get('mal_title') or '?').replace('|', '/')
        for cand in c.get('candidates', [])[:3]:
            note = f" ({cand['note']})" if cand.get('note') else ''
            link = f"[{(cand.get('name') or '?').replace('|', '/')} ({cand.get('year')})](https://www.themoviedb.org/{kind}/{cand['id']}){note}"
            lines.append(f"| [{m}](https://myanimelist.net/anime/{m}) | {title} | {link} | "
                         f"`\"{m}\": {{\"themoviedb_id\": {cand['id']}}}` |")
    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')


def write_report(store, before, after, path, aod_date, written, overrides_applied):
    new_rows, upd = store.changes()
    L = [f'# Bouwrapport', '', f'Laatste bouw: {datetime.datetime.now(datetime.timezone.utc):%Y-%m-%d %H:%M} UTC  ',
         f'Anime Offline Database van: {aod_date}  ',
         f'Rijen: {len(store.orig)} -> {len(store.rows)} ({len(new_rows)} nieuw, {len(upd)} gewijzigd)  ',
         f'Database herschreven: {"ja" if written else "nee (geen wijzigingen)"}  ',
         f'Overrides toegepast: {overrides_applied}  ',
         f'ID-conflicten overgeslagen (UNIQUE): {store.conflicts}', '',
         '## Series met bruikbaar TVDB- of TMDB-ID', '', '| Groep | Voor | Na |', '|---|---|---|']
    for k in before:
        bn, bk = before[k]
        an, ak = after[k]
        L.append(f'| {k} | {bk}/{bn} ({bk / bn:.0%}) | {ak}/{an} ({ak / an:.0%}) |')
    L += ['', '## Toevoegingen per bron', '']
    for src, c in store.stats.items():
        L.append(f'- **{src}**: ' + ', '.join(f'{k} {v}' for k, v in sorted(c.items())))
    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(L) + '\n')


# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default='anime_mappings.db')
    ap.add_argument('--out', default=None)
    ap.add_argument('--cache', default='tmdb_cache.json')
    ap.add_argument('--overrides', default='overrides.json')
    ap.add_argument('--priority', default='priority_ids.txt')
    ap.add_argument('--report', default='build_report.md')
    ap.add_argument('--review', default='review.md')
    ap.add_argument('--max-tmdb', type=int, default=int(os.environ.get('MAX_TMDB_ROWS', '2500')))
    ap.add_argument('--max-trakt', type=int, default=int(os.environ.get('MAX_TRAKT_ROWS', '1000')))
    ap.add_argument('--upstream-file')
    ap.add_argument('--fribb-file')
    ap.add_argument('--aod-file')
    args = ap.parse_args()
    out_path = args.out or args.db

    # 1. basis en 2. database van de ontwikkelaar
    up = None
    if os.path.exists(args.db):
        base_path = args.db
        store = Store(base_path)
        try:
            up = Store(get_upstream_path(args.upstream_file))
        except Exception as e:  # noqa
            log(f'  WAARSCHUWING: ontwikkelaar-database niet beschikbaar ({e})')
    else:
        log('Geen eigen database gevonden; start met die van de ontwikkelaar.')
        base_path = get_upstream_path(args.upstream_file)
        store = Store(base_path)
    before = metrics(store)
    log(f'Basis: {len(store.rows)} rijen.')
    if up is not None:
        apply_upstream(store, up)

    # 3. Fribb en 4. AOD (verplicht: zonder deze bronnen stoppen we)
    try:
        fribb = load_json_source(args.fribb_file, FRIBB_URL, 'Fribb anime-lists')
        aod = load_json_source(args.aod_file, AOD_URL, 'Anime Offline Database')
    except Exception as e:  # noqa
        raise SystemExit(f'Verplichte bron niet beschikbaar: {e}')
    apply_fribb(store, fribb)
    aod_idx = index_aod(aod)
    apply_aod(store, aod_idx)
    aod_date = aod.get('lastUpdate', '?')
    del fribb

    cache = {}
    if os.path.exists(args.cache):
        with open(args.cache, encoding='utf-8') as f:
            cache = json.load(f)
    overrides = load_overrides(args.overrides)
    priority = set()
    if os.path.exists(args.priority):
        with open(args.priority) as f:
            priority = {int(x) for x in f.read().split() if x.isdigit()}

    # 5. Trakt, 6. TMDB (optioneel, fouten breken de bouw niet af)
    for step, fn in (('Trakt', lambda: run_trakt(store, cache, args.max_trakt)),
                     ('TMDB', lambda: run_tmdb(store, cache, aod_idx, overrides, args.max_tmdb, priority))):
        try:
            fn()
        except Exception as e:  # noqa
            log(f'{step}: stap mislukt ({e}); we gaan door zonder.')

    # 7. overrides
    applied = apply_overrides(store, overrides)
    try:
        enrich_overrides(store, overrides)
    except Exception as e:  # noqa
        log(f'Overrides aanvullen mislukt ({e}); we gaan door.')

    after = metrics(store)
    written = write_db(store, base_path, out_path)
    with open(args.cache, 'w', encoding='utf-8') as f:
        json.dump(cache, f, ensure_ascii=False, indent=0, sort_keys=True)
    write_review(store, cache, aod_idx, args.review)
    write_report(store, before, after, args.report, aod_date, written, applied)
    log('Klaar.')


if __name__ == '__main__':
    main()
