#!/usr/bin/env python3
"""Daily refresh of the research metrics on https://abdelmalek-1971.github.io

Run every day at 00:00 Algeria time by .github/workflows/update-metrics.yml.
It rewrites metrics.json, bibliometrics.json and the figures printed inside
index.html, so the three always agree. A failed or doubtful retrieval never
replaces a stored value.

Source           How it is read                           Repository secret(s)
---------------  ---------------------------------------  -----------------------------
OpenAlex         REST API                                 OPENALEX_API_KEY (free, advised)
ORCID, Zenodo    public REST APIs                         none
Google Scholar   SerpApi; otherwise the public profile    SERPAPI_API_KEY (free plan)
                 (which also gives the citations of each article)
Scopus           Author Retrieval API, METRICS view;      SCOPUS_API_KEY, SCOPUS_INSTTOKEN
                 if refused, Scopus Search API (free key)
Web of Science   Starter API, documents of the RID        WOS_STARTER_API_KEY
ResearchGate     no API: typed into the "Run workflow" form

Options
  --page-only            copy the stored JSON figures into index.html, fetch nothing
  --skip-if-done-today   do nothing if today's update already ran (backup schedule)
"""
import datetime as dt
import html
import json
import math
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(os.getenv('SITE_ROOT') or Path(__file__).resolve().parent)
ORCID = '0000-0003-2552-0427'
RESEARCHER_ID = 'AFW-2924-2022'
SCOPUS_ID = '56921948900'
SCHOLAR_ID = '-VDsMUUAAAAJ'
SURNAME = 'boumali'
BIB = ('google_scholar', 'researchgate', 'web_of_science', 'scopus')  # rows of the table on the page
LABEL = {'google_scholar': 'Google Scholar', 'researchgate': 'ResearchGate',
         'web_of_science': 'Web of Science', 'scopus': 'Scopus'}
MONTHS = ('January', 'February', 'March', 'April', 'May', 'June', 'July',
          'August', 'September', 'October', 'November', 'December')
USER_AGENT = 'Mozilla/5.0 (compatible; AcademicSiteMetrics/2.0; +https://abdelmalek-1971.github.io)'
WOS_STARTER = 'https://api.clarivate.com/apis/wos-starter/v1/documents'
SCHOLAR_ARTICLES = {}  # article id on Google Scholar -> times cited, when the profile could be read

try:
    from zoneinfo import ZoneInfo
    ALGIERS = ZoneInfo('Africa/Algiers')
except Exception:  # Algeria keeps UTC+1 all year round
    ALGIERS = dt.timezone(dt.timedelta(hours=1))


def _now():
    fixed = os.getenv('METRICS_NOW')  # used by tests only
    moment = dt.datetime.fromisoformat(fixed.replace('Z', '+00:00')) if fixed else dt.datetime.now(dt.timezone.utc)
    return moment.astimezone(dt.timezone.utc).replace(microsecond=0)


NOW_DT = _now()
NOW = NOW_DT.isoformat().replace('+00:00', 'Z')
TODAY = NOW_DT.astimezone(ALGIERS).date().isoformat()  # the calendar day in Algeria


class NotConfigured(Exception):
    """No API key is stored for this source."""


class Rejected(Exception):
    """An answer arrived but cannot be trusted (wrong author, impossible figures, ...)."""


class Doubtful(Exception):
    """A figure fell sharply; the stored one is kept until someone confirms the drop."""


# ---------------------------------------------------------------- helpers

def fetch(url, params=None, headers=None, as_json=True, timeout=40):
    if params:
        url += ('&' if '?' in url else '?') + urlencode(params)
    head = {'User-Agent': USER_AGENT, 'Accept': 'application/json' if as_json else 'text/html'}
    head.update(headers or {})
    with urlopen(Request(url, headers=head), timeout=timeout) as response:
        body = response.read()
    return json.loads(body) if as_json else body.decode('utf-8', 'replace')


def secret(*names):
    for name in names:
        value = os.getenv(name, '').strip()
        if value:
            return value
    raise NotConfigured()


def number(value):
    """A non-negative whole number from JSON or text such as '1,414' or '1 414'."""
    if isinstance(value, bool):
        raise ValueError('not a count')
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, float) and value >= 0 and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = re.sub(r'[\s,   ]', '', value)
        if re.fullmatch(r'\d{1,3}(\.\d{3})+', text):  # 1.414 written with a dot separator
            text = text.replace('.', '')
        if re.fullmatch(r'\d+', text):
            return int(text)
    raise ValueError('missing or invalid count')


def bib_record(citations, h_index, method='api', recorded_on=None):
    c, h = number(citations), number(h_index)
    if h * h > c:
        raise Rejected(f'an h-index of {h} is impossible with {c:,} citations')
    if h > 500 or c > 10_000_000:
        raise Rejected('implausible figures')
    record = {'citations': c, 'h_index': h, 'recorded_on': recorded_on or TODAY, 'method': method}
    record['retrieved_at' if method == 'api' else 'entered_at'] = NOW
    return record


def describe(exc):
    """A short reason that never contains a URL or a key."""
    if isinstance(exc, HTTPError):
        return {401: 'HTTP 401 (key rejected or not entitled)', 403: 'HTTP 403 (access not authorised)',
                404: 'HTTP 404 (profile not found)', 429: 'HTTP 429 (rate limited or blocked)'
                }.get(exc.code, f'HTTP {exc.code}')
    if isinstance(exc, (Rejected, Doubtful)):
        return str(exc)
    if isinstance(exc, URLError):
        return 'network error'
    if isinstance(exc, TimeoutError) or 'timed out' in str(exc):
        return 'timed out'
    if isinstance(exc, (KeyError, IndexError, TypeError, ValueError)):
        return 'unexpected response format'
    return type(exc).__name__


def check_change(old, new, fields):
    """Refuse a sharp fall (more than 10 % of citations, more than 2 in h-index)."""
    for field in fields:
        before, after = old.get(field), new.get(field)
        if not isinstance(before, int) or not isinstance(after, int) or before == 0:
            continue
        if field == 'h_index':
            if after < before - 2:
                raise Doubtful(f'h-index fell from {before} to {after}')
        elif after < before * 0.9:
            raise Doubtful(f'{field.replace("_", " ")} fell from {before:,} to {after:,}')


def algiers_day(iso):
    return dt.datetime.fromisoformat(iso.replace('Z', '+00:00')).astimezone(ALGIERS).date().isoformat()


def algiers_stamp(iso):
    t = dt.datetime.fromisoformat(iso.replace('Z', '+00:00')).astimezone(ALGIERS)
    return f'{t.day} {MONTHS[t.month - 1]} {t.year}, {t:%H:%M} (Algeria time)'


def unsuccessful(status):
    return isinstance(status, str) and status != '' and not re.match(r'(ok|not configured|manual)', status, re.I)


def fail(message):
    print('::error::' + message)
    sys.exit(1)


# ---------------------------------------------------------------- sources

def openalex():
    params = {}
    key = os.getenv('OPENALEX_API_KEY', '').strip()
    if key:
        params['api_key'] = key
    d = fetch('https://api.openalex.org/authors/orcid:' + ORCID, params)
    if d.get('orcid') != 'https://orcid.org/' + ORCID or not re.fullmatch(r'https://openalex\.org/A\d+', str(d.get('id'))):
        raise Rejected('author mismatch')
    stats = d['summary_stats']
    return {'author_id': d['id'], 'h_index': number(stats['h_index']), 'i10_index': number(stats['i10_index']),
            'cited_by_count': number(d['cited_by_count']), 'works_count': number(d['works_count']), 'retrieved_at': NOW}


def orcid():
    headers = {'Accept': 'application/vnd.orcid+json'}
    token = os.getenv('ORCID_ACCESS_TOKEN', '').strip()
    if token:
        headers['Authorization'] = 'Bearer ' + token
    groups = fetch('https://pub.orcid.org/v3.0/' + ORCID + '/works', headers=headers).get('group')
    if not isinstance(groups, list):
        raise Rejected('unexpected response')
    return {'works_count': len(groups), 'retrieved_at': NOW}


def zenodo():
    hits = fetch('https://zenodo.org/api/records',
                 {'q': f'creators.orcid:"{ORCID}"', 'size': 5, 'sort': 'mostrecent'})['hits']
    total = hits['total']
    if isinstance(total, dict):
        if total.get('relation') not in (None, 'eq'):
            raise Rejected('inexact total')
        total = total['value']
    recent = [{'id': number(r['id']), 'title': r['metadata']['title']}
              for r in hits['hits'] if isinstance(r.get('metadata', {}).get('title'), str)]
    return {'records_count': number(total), 'recent': recent, 'retrieved_at': NOW}


def google_scholar():
    problems = []
    key = os.getenv('SERPAPI_API_KEY', '').strip()
    if key:
        try:
            return scholar_via_serpapi(key)
        except Exception as exc:
            problems.append('SerpApi ' + describe(exc))
    else:
        problems.append('no SerpApi key')
    try:
        return scholar_profile_page()
    except Exception as exc:
        problems.append('profile page ' + describe(exc))
    raise Rejected('; '.join(problems))


def scholar_via_serpapi(key):
    d = fetch('https://serpapi.com/search.json', {'engine': 'google_scholar_author', 'author_id': SCHOLAR_ID,
                                                  'hl': 'en', 'num': 100, 'no_cache': 'true', 'api_key': key})
    if d.get('error'):
        raise Rejected(str(d['error'])[:100])
    if SURNAME not in str((d.get('author') or {}).get('name', '')).lower():
        raise Rejected('author mismatch')
    named, ordered = {}, []
    for row in d['cited_by']['table']:  # [{citations: {all, since_...}}, {h_index: ...}, {i10_index: ...}]
        for name, cell in row.items():
            if isinstance(cell, dict) and 'all' in cell:
                named[name.lower()] = cell['all']
                ordered.append(cell['all'])
    citations = named.get('citations', ordered[0] if ordered else None)
    h_index = next((named[k] for k in ('h_index', 'indice_h', 'h-index') if k in named),
                   ordered[1] if len(ordered) > 1 else None)
    record = bib_record(citations, h_index)
    try:  # the 100 most cited articles come with the same request
        for row in d.get('articles') or []:
            owner, _, article = str(row.get('citation_id', '')).partition(':')
            if owner == SCHOLAR_ID and article:
                SCHOLAR_ARTICLES[article] = number((row.get('cited_by') or {}).get('value') or 0)
    except Exception as exc:  # the totals above stay valid
        SCHOLAR_ARTICLES.clear()
        print('::notice::Google Scholar, citations per article: ' + describe(exc))
    return record


def scholar_profile_page():
    page = fetch('https://scholar.google.com/citations', {'user': SCHOLAR_ID, 'hl': 'en', 'pagesize': 100},
                 headers={'Accept-Language': 'en'}, as_json=False)
    if re.search(r'gs_captcha|unusual traffic|recaptcha|/sorry/', page, re.I):
        raise Rejected('blocked by a CAPTCHA')
    name = re.search(r'id="gsc_prf_in"[^>]*>(.*?)</div>', page, re.S)
    if not name or SURNAME not in html.unescape(re.sub(r'<[^>]+>', '', name.group(1))).lower():
        raise Rejected('author mismatch')
    cells = re.findall(r'<td class="gsc_rsb_std"[^>]*>([^<]*)</td>', page)  # all, since, all, since, ...
    if len(cells) < 3:
        raise Rejected('statistics table not found')
    record = bib_record(cells[0], cells[2])
    try:
        SCHOLAR_ARTICLES.update(scholar_rows(page))
    except Exception as exc:  # the totals above stay valid
        print('::notice::Google Scholar, citations per article: ' + describe(exc))
    return record


def scholar_rows(page):
    """{article id: times cited} for the articles on the profile page (the 100 most cited)."""
    found = {}
    for row in re.findall(r'<tr[^>]*\bgsc_a_tr\b[^>]*>(.*?)</tr>', page, re.S):
        row = html.unescape(row)
        article = re.search('citation_for_view=' + re.escape(SCHOLAR_ID) + r'(?::|%3A)([\w-]+)', row)
        cell = re.search(r'\bgsc_a_ac\b[^>]*>([^<]*)<', row)
        if article and cell:
            found[article.group(1)] = number(cell.group(1).strip() or 0)  # empty = not cited yet
    return found


def scopus():
    headers = {'X-ELS-APIKey': secret('SCOPUS_API_KEY')}
    token = os.getenv('SCOPUS_INSTTOKEN', '').strip()
    if token:
        headers['X-ELS-Insttoken'] = token
    try:
        reply = fetch('https://api.elsevier.com/content/author/author_id/' + SCOPUS_ID, {'view': 'METRICS'}, headers)
    except HTTPError as exc:
        if exc.code not in (401, 403):
            raise
        # The author profile needs an institutional subscription; the document search does not.
        return scopus_by_search(headers)
    profile = reply['author-retrieval-response']
    profile = profile[0] if isinstance(profile, list) else profile
    core = profile['coredata']
    if str(core.get('dc:identifier', '')).split(':')[-1] != SCOPUS_ID:
        raise Rejected('author mismatch')
    # citation-count = all citations; cited-by-count = number of citing documents (not used)
    return bib_record(core.get('citation-count', core.get('citations-count')), profile.get('h-index'))


def scopus_by_search(headers):
    """Citations and h-index worked out from the author's documents in Scopus Search."""
    cited, start, total = {}, 0, 0
    while start < 1000:
        d = fetch('https://api.elsevier.com/content/search/scopus',
                  {'query': f'AU-ID({SCOPUS_ID})', 'view': 'STANDARD', 'count': 25, 'start': start},
                  headers)['search-results']
        total = number(d['opensearch:totalResults'])
        entries = [e for e in d.get('entry') or [] if 'error' not in e]
        for entry in entries:
            cited[entry['dc:identifier']] = number(entry['citedby-count'])
        start += len(entries)
        if not entries or start >= total:
            break
        time.sleep(0.5)
    if total == 0:
        raise Rejected('no documents found for the Scopus author ID')
    if len(cited) != total:
        raise Rejected(f'incomplete document list ({len(cited)} of {total})')
    counts = sorted(cited.values(), reverse=True)
    return bib_record(sum(counts), sum(1 for rank, c in enumerate(counts, 1) if c >= rank))


def web_of_science():
    key = secret('WOS_STARTER_API_KEY', 'WOS_API_KEY')
    counts, page, total, has_times_cited = [], 1, 0, False
    while True:
        d = fetch(WOS_STARTER, {'q': f'AI=({RESEARCHER_ID})', 'db': 'WOS', 'limit': 50, 'page': page},
                  {'X-ApiKey': key})
        total = number(d['metadata']['total'])
        hits = d.get('hits') or []
        for document in hits:
            cited = 0
            for entry in document.get('citations') or []:
                if isinstance(entry, dict) and str(entry.get('db', '')).upper() == 'WOS':
                    cited, has_times_cited = number(entry.get('count', 0)), True
            counts.append(cited)
        if not hits or len(counts) >= total or page >= 20:
            break
        page += 1
        time.sleep(1.2)  # the free plan allows one request per second
    if total == 0:
        raise Rejected('no documents found for the ResearcherID')
    if not has_times_cited:
        raise Rejected('this Starter API plan returns no times-cited counts')
    counts.sort(reverse=True)
    h_index = sum(1 for rank, cited in enumerate(counts, 1) if cited >= rank)
    return bib_record(sum(counts), h_index)


def attempt(job):
    try:
        return job(), 'ok'
    except NotConfigured:
        return None, 'not configured'
    except Exception as exc:
        return None, 'failed: ' + describe(exc)


def manual_entry():
    """Figures typed into the workflow's "Run workflow" form."""
    source = os.getenv('MANUAL_SOURCE', '').strip()
    citations = os.getenv('MANUAL_CITATIONS', '').strip()
    h_index = os.getenv('MANUAL_H_INDEX', '').strip()
    if source.lower() in ('', 'none'):
        if citations or h_index:
            fail('Figures were typed but no source was chosen in "Enter figures by hand for".')
        return None
    key = {label.lower(): k for k, label in LABEL.items()}.get(source.lower())
    if not key:
        fail(f'Unknown source "{source}".')
    if not citations or not h_index:
        fail(f'Type both the citations and the h-index for {LABEL[key]}.')
    day = os.getenv('MANUAL_DATE', '').strip() or TODAY
    try:
        valid_day = dt.date.fromisoformat(day).isoformat() == day
    except ValueError:
        valid_day = False
    if not valid_day or day > TODAY:
        fail(f'The date "{day}" must be written YYYY-MM-DD and cannot be in the future.')
    try:
        record = bib_record(citations, h_index, method='manual', recorded_on=day)
    except ValueError:
        fail('Citations and h-index must be whole numbers, for example 1953 and 27.')
    except Rejected as exc:
        fail(f'The figures for {LABEL[key]} were not accepted: {exc}.')
    return key, record


# ---------------------------------------------------------------- files

def load(name):
    path = ROOT / name
    if not path.exists():
        return {'schema_version': 1, 'orcid': ORCID, 'sources': {}, 'status': {}}
    data = json.loads(path.read_text(encoding='utf-8'))
    if data.get('schema_version') != 1 or data.get('orcid') != ORCID or not isinstance(data.get('sources'), dict):
        fail(f'{name} does not have the expected content.')
    if not isinstance(data.get('status'), dict):
        data['status'] = {}
    return data


def save(name, data):
    path = ROOT / name
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temp.replace(path)


def valid_bib(item):
    return isinstance(item, dict) and all(isinstance(item.get(k), int) for k in ('citations', 'h_index')) \
        and isinstance(item.get('recorded_on'), str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', item['recorded_on'])


def set_element(text, element_id, content=None, attrs=None, missing=None):
    """Replace the text (and some attributes) of the one element with this id."""
    pattern = re.compile(r'<(?P<tag>[a-z][a-z0-9]*)(?P<attrs>[^<>]*\sid="%s"[^<>]*)>(?P<body>[^<]*)</(?P=tag)>'
                         % re.escape(element_id))
    found = list(pattern.finditer(text))
    if len(found) != 1:
        if missing is not None:
            missing.append(element_id)
        return text
    m = found[0]
    attributes = m.group('attrs')
    for name, value in (attrs or {}).items():
        value = html.escape(value, quote=True)
        if re.search(r'\s%s="[^"]*"' % re.escape(name), attributes):
            attributes = re.sub(r'(\s%s=")[^"]*(")' % re.escape(name), lambda r: r.group(1) + value + r.group(2), attributes)
        else:
            attributes += f' {name}="{value}"'
    body = m.group('body') if content is None else html.escape(content, quote=False)
    return text[:m.start()] + f'<{m.group("tag")}{attributes}>{body}</{m.group("tag")}>' + text[m.end():]


def update_row(text, key, item, status, missing):
    row = re.search(r'(<tr data-source="%s">)(.*?)(</tr>)' % re.escape(key), text, re.S)
    if not row:
        missing.append('row ' + key)
        return text
    body = row.group(2)
    method = 'api' if item.get('method') == 'api' else 'manual'
    mode = 'Retrieved automatically' if method == 'api' else 'Verified manual snapshot'
    # set only when the citations are more recent than the h-index (ResearchGate shows it to members only)
    h_date = item.get('h_index_recorded_on')
    h_date = h_date if h_date and h_date != item['recorded_on'] else ''
    if h_date:
        mode += f' · h-index read on {h_date}'
    if method == 'api' and unsuccessful(status):
        mode += ' · latest daily attempt did not succeed'
    replacements = [
        (r'<td class="n" data-metric="citations">[^<]*</td>', f'<td class="n" data-metric="citations">{item["citations"]:,}</td>'),
        (r'<td class="n" data-metric="h_index">[^<]*</td>', f'<td class="n" data-metric="h_index">{item["h_index"]:,}</td>'),
        (r'<small class="metric-date"[^>]*>[^<]*</small>',
         f'<small class="metric-date" data-date="{item["recorded_on"]}">Recorded: {item["recorded_on"]}</small>'),
        (r'<small class="metric-mode"[^>]*>[^<]*</small>', f'<small class="metric-mode" data-method="{method}" data-h-date="{h_date}">{mode}</small>'),
    ]
    for pattern, new in replacements:
        body, count = re.subn(pattern, lambda _m, new=new: new, body)
        if count != 1:
            missing.append(f'{key} {pattern[:30]}')
            return text
    return text[:row.start(2)] + body + text[row.end(2):]


def update_articles(text, cited, missing):
    """Write the Google Scholar citations of each publication into the list on the page."""
    block = re.search(r'(<script type="application/json" id="data">)(.*?)(</script>)', text, re.S)
    if not block:
        missing.append('publication data')
        return text
    data, matched = json.loads(block.group(2)), 0
    for pub in data['pubs']:
        ids = pub.get('gs') or []  # the article and, if any, its duplicate entries
        known = [cited[i] for i in ids if i in cited]
        if not known:
            continue
        matched += 1
        before, after = pub.get('g') or 0, max(known)
        if len(known) < len(ids):
            after = max(before, after)
        if before < 10 or after >= before / 2:  # a collapse is a reading error, not news
            pub['g'] = after
    if matched < 20:
        missing.append(f'citations per article: only {matched} publications recognised, nothing changed')
        return text
    data['scholar_on'] = TODAY
    print(f'Google Scholar: citations of {matched} publications refreshed.')
    body = json.dumps(data, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')
    return text[:block.start(2)] + body + text[block.end(2):]


def update_page(live, snap, cited=None):
    """Write the stored figures into index.html; returns the anchors that were not found."""
    path = ROOT / 'index.html'
    original = path.read_text(encoding='utf-8')
    text, missing = original, []
    sources, status = snap['sources'], snap.get('status', {})

    for key in BIB:
        if valid_bib(sources.get(key)):
            text = update_row(text, key, sources[key], status.get(key), missing)
    if all(valid_bib(sources.get(k)) for k in BIB):
        mean_c = math.floor(sum(sources[k]['citations'] for k in BIB) / len(BIB) + 0.5)
        mean_h = math.floor(sum(sources[k]['h_index'] for k in BIB) / len(BIB) + 0.5)
        for element_id, value in (('mean-citations', mean_c), ('hero-mean-citations', mean_c),
                                  ('mean-h', mean_h), ('hero-mean-h', mean_h)):
            text = set_element(text, element_id, f'{value:,}', missing=missing)

    live_status = live.get('status', {})

    def stamp(iso, state):
        return 'Last successful retrieval: ' + algiers_stamp(iso) + \
            (' · latest daily attempt did not succeed' if unsuccessful(state) else '')

    a = live['sources'].get('openalex')
    if isinstance(a, dict) and a.get('retrieved_at'):
        for element_id, field in (('live-h', 'h_index'), ('live-citations', 'cited_by_count'),
                                  ('live-works', 'works_count'), ('live-i10', 'i10_index')):
            if isinstance(a.get(field), int):
                text = set_element(text, element_id, f'{a[field]:,}', missing=missing)
        text = set_element(text, 'live-openalex-date', stamp(a['retrieved_at'], live_status.get('openalex')),
                           {'data-retrieved': a['retrieved_at']}, missing)
        if re.fullmatch(r'https://openalex\.org/A\d+', str(a.get('author_id', ''))):
            text = set_element(text, 'live-openalex-link', None, {'href': a['author_id']}, missing)
    o = live['sources'].get('orcid')
    if isinstance(o, dict) and isinstance(o.get('works_count'), int) and o.get('retrieved_at'):
        text = set_element(text, 'live-orcid', f'{o["works_count"]:,}', missing=missing)
        text = set_element(text, 'live-orcid-date', stamp(o['retrieved_at'], live_status.get('orcid')),
                           {'data-retrieved': o['retrieved_at']}, missing)
    z = live['sources'].get('zenodo')
    if isinstance(z, dict) and isinstance(z.get('records_count'), int) and z.get('retrieved_at'):
        text = set_element(text, 'live-zenodo', f'{z["records_count"]:,}', missing=missing)
        text = set_element(text, 'live-zenodo-date', stamp(z['retrieved_at'], live_status.get('zenodo')),
                           {'data-retrieved': z['retrieved_at']}, missing)
        items = ''.join(f'<li><a href="https://zenodo.org/records/{r["id"]}">{html.escape(r["title"])}</a></li>'
                        for r in z.get('recent', []) if isinstance(r.get('id'), int) and isinstance(r.get('title'), str))
        text, count = re.subn(r'<ul id="live-zenodo-list"[^>]*>.*?</ul>',
                              lambda _m: f'<ul id="live-zenodo-list"{"" if items else " hidden"}>{items}</ul>',
                              text, flags=re.S)
        if count != 1:
            missing.append('live-zenodo-list')
    if cited:
        try:
            text = update_articles(text, cited, missing)
        except Exception as exc:
            missing.append('citations per article: ' + describe(exc))
    if live.get('checked_at'):
        text = set_element(text, 'refresh-attempt', 'Last daily update: ' + algiers_stamp(live['checked_at']) + '.',
                           missing=missing)

    if text != original:
        if abs(len(text) - len(original)) > 6000 or '</html>' not in text:
            missing.append('index.html changed more than expected; it was left untouched')
        else:
            path.write_text(text, encoding='utf-8')
    return missing


def report(live, snap, missing):
    def show(n):
        return f'{n:,}' if isinstance(n, int) else '—'
    lines = [f'### Research metrics, {algiers_stamp(NOW)}', '',
             '| Source | Citations | h-index | Date of figures | Obtained | Latest attempt |',
             '|---|---:|---:|---|---|---|']
    for key in BIB:
        item = snap['sources'].get(key, {})
        lines.append(f'| {LABEL[key]} | {show(item.get("citations"))} | {show(item.get("h_index"))} | '
                     f'{item.get("recorded_on", "—")} | {"automatically" if item.get("method") == "api" else "by hand"} | '
                     f'{snap["status"].get(key, "—")} |')
    a = live['sources'].get('openalex', {})
    lines.append(f'| OpenAlex | {show(a.get("cited_by_count"))} | {show(a.get("h_index"))} | '
                 f'{algiers_day(a["retrieved_at"]) if a.get("retrieved_at") else "—"} | automatically | '
                 f'{live["status"].get("openalex", "—")} |')
    for name in ('orcid', 'zenodo'):
        lines.append(f'| {name.upper() if name == "orcid" else name.title()} (works) | '
                     f'{show(live["sources"].get(name, {}).get("works_count" if name == "orcid" else "records_count"))} | | | '
                     f'automatically | {live["status"].get(name, "—")} |')
    summary = '\n'.join(lines)
    print(summary)
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as handle:
            handle.write(summary + '\n')
    for item in missing:
        print('::warning::index.html was not fully updated: ' + item)
    for doc in (snap, live):
        for name, state in doc['status'].items():
            if unsuccessful(state):
                print(f'::notice::{LABEL.get(name, name)}: {state}')


# ---------------------------------------------------------------- main

def main(argv):
    if not (ROOT / 'index.html').is_file():
        fail(f'index.html was not found in {ROOT}; the script must sit in the website folder.')
    live, snap = load('metrics.json'), load('bibliometrics.json')

    if '--page-only' in argv:
        missing = update_page(live, snap)
        for item in missing:
            print('index.html was not fully updated: ' + item)
        return 0

    if '--skip-if-done-today' in argv or os.getenv('SKIP_IF_DONE_TODAY') == 'true':
        last = live.get('checked_at')
        if isinstance(last, str) and algiers_day(last) == TODAY:
            print(f'The update for {TODAY} has already run; nothing to do.')
            return 0

    manual = manual_entry()
    accept_large = os.getenv('ACCEPT_LARGE_CHANGES', '').strip().lower() == 'true'
    jobs = {
        'openalex': (live, openalex, ('cited_by_count', 'h_index')),
        'orcid': (live, orcid, ()),
        'zenodo': (live, zenodo, ()),
        'google_scholar': (snap, google_scholar, ('citations', 'h_index')),
        'scopus': (snap, scopus, ('citations', 'h_index')),
        'web_of_science': (snap, web_of_science, ('citations', 'h_index')),
    }
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        results = {name: pool.submit(attempt, job) for name, (_, job, _) in jobs.items()}
    for name, (doc, _, fields) in jobs.items():
        value, state = results[name].result()
        if value is not None and not accept_large:
            try:
                check_change(doc['sources'].get(name, {}), value, fields)
            except Doubtful as exc:
                value, state = None, f'kept previous value: {exc}'
        if value is not None:
            doc['sources'][name] = value
        doc['status'][name] = state

    snap['status']['researchgate'] = 'manual (no API)'
    if manual:
        key, record = manual
        snap['sources'][key] = record
        snap['status'][key] = 'manual entry'

    live['checked_at'] = snap['checked_at'] = NOW
    save('metrics.json', live)
    save('bibliometrics.json', snap)
    cited = SCHOLAR_ARTICLES if snap['status']['google_scholar'] == 'ok' else None
    report(live, snap, update_page(live, snap, cited))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
