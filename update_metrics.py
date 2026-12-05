"""Retrieve public research metrics, keeping last valid values on failure."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import urlencode

ORCID = '0000-0003-2552-0427'
PATH = Path(__file__).resolve().with_name('metrics.json')

def fetch(url, params=None, headers=None):
    if params:
        url += '?' + urlencode(params)
    req = Request(url, headers={'User-Agent': 'AcademicCV-Metrics/1.0', 'Accept': 'application/json', **(headers or {})})
    with urlopen(req, timeout=25) as response:
        return json.load(response)

def count(value):
    if type(value) is not int or value < 0:
        raise ValueError('Invalid count')
    return value

def openalex():
    key = os.environ.get('OPENALEX_API_KEY', '').strip()
    a = fetch('https://api.openalex.org/authors/orcid:' + ORCID, headers={'Authorization': 'Bearer '+key} if key else {})
    if a.get('orcid') != 'https://orcid.org/' + ORCID:
        raise ValueError('Author ORCID mismatch')
    s = a['summary_stats']
    return {'author_id':a['id'], 'display_name':a['display_name'], 'h_index':count(s['h_index']), 'i10_index':count(s['i10_index']), 'cited_by_count':count(a['cited_by_count']), 'works_count':count(a['works_count'])}

def orcid():
    a = fetch('https://pub.orcid.org/v3.0/' + ORCID + '/works', headers={'Accept':'application/vnd.orcid+json'})
    return {'works_count':len(a['group'])}

def zenodo():
    a = fetch('https://zenodo.org/api/records', {'q':'creators.orcid:'+ORCID, 'size':5, 'sort':'mostrecent', 'all_versions':'false'})['hits']
    total = a['total']
    if isinstance(total,dict): total=total['value']
    recent=[]
    for record in a['hits']:
        recent.append({'id':count(int(record['id'])), 'title':str(record['metadata']['title'])})
    return {'records_count':count(total),'recent':recent}

def main():
    if PATH.exists():
        data=json.loads(PATH.read_text())
        if data.get('orcid') != ORCID or data.get('schema_version') != 1:
            raise ValueError('Unexpected metrics file')
    else: data={'schema_version':1,'orcid':ORCID,'sources':{}}
    success=0
    for name, get in [('openalex',openalex),('orcid',orcid),('zenodo',zenodo)]:
        try:
            item=get()
            item['retrieved_at']=datetime.now(timezone.utc).isoformat(timespec='seconds')
            data['sources'][name]=item
            success+=1
            print(name+': updated')
        except Exception as e:
            # Do not print credentials, URLs or response bodies.
            print(f'::warning::{name}: {type(e).__name__}; keeping previous data')
    if not success:
        raise SystemExit('No source was updated; existing file unchanged.')
    tmp=PATH.with_suffix('.tmp')
    tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    tmp.replace(PATH)
if __name__=='__main__': main()
