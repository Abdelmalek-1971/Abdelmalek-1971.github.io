#!/usr/bin/env python3
"""Refresh public author indicators. Never replace valid values on failed retrieval."""
import json, os, re, datetime as dt
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import urlencode
from urllib.error import HTTPError
from concurrent.futures import ThreadPoolExecutor

ROOT=Path(__file__).resolve().parents[1]
ORCID='0000-0003-2552-0427'
RID='AFW-2924-2022'
SCOPUS='56921948900'
SCHOLAR='-VDsMUUAAAAJ'
NOW=dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds').replace('+00:00','Z')
TODAY=NOW[:10]
class NotConfigured(Exception): pass

def get(url,params=None,headers=None):
    if params: url+='?'+urlencode(params)
    h={'Accept':'application/json','User-Agent':'AcademicCV-Metrics/1.0'}
    h.update(headers or {})
    with urlopen(Request(url,headers=h),timeout=35) as r:
        return json.load(r)

def number(x):
    if type(x) is int and x>=0: return x
    if isinstance(x,str) and re.fullmatch(r'\d+',x): return int(x)
    raise ValueError('Missing or invalid count')

def secret(name):
    val=os.getenv(name,'').strip()
    if not val: raise NotConfigured()
    return val

def openalex():
    p={}; key=os.getenv('OPENALEX_API_KEY','').strip()
    if key: p['api_key']=key
    d=get('https://api.openalex.org/authors/orcid:'+ORCID,p)
    if d.get('orcid')!='https://orcid.org/'+ORCID or not re.fullmatch(r'https://openalex.org/A\d+',d['id']): raise ValueError('Author mismatch')
    return dict(author_id=d['id'],h_index=number(d['summary_stats']['h_index']),i10_index=number(d['summary_stats']['i10_index']),cited_by_count=number(d['cited_by_count']),works_count=number(d['works_count']),retrieved_at=NOW)

def orcid():
    h={'Accept':'application/vnd.orcid+json'}
    if os.getenv('ORCID_ACCESS_TOKEN'): h['Authorization']='Bearer '+os.environ['ORCID_ACCESS_TOKEN']
    d=get('https://pub.orcid.org/v3.0/'+ORCID+'/works',headers=h)
    if not isinstance(d['group'],list): raise ValueError('Invalid work groups')
    return dict(works_count=len(d['group']),retrieved_at=NOW)

def zenodo():
    d=get('https://zenodo.org/api/records',{'q':'creators.orcid:'+ORCID,'size':5,'sort':'mostrecent'})['hits']
    total=d['total']
    if isinstance(total,dict):
        if total.get('relation')!='eq': raise ValueError('Inexact total')
        total=total['value']
    recent=[dict(id=number(r['id']),title=r['metadata']['title']) for r in d['hits'] if isinstance(r['metadata']['title'],str)]
    return dict(records_count=number(total),recent=recent,retrieved_at=NOW)

def bibliometric(c,h):
    c,h=number(c),number(h)
    if h*h>c: raise ValueError('Inconsistent metrics')
    return dict(citations=c,h_index=h,recorded_on=TODAY,retrieved_at=NOW,method='api')

def google_scholar():
    d=get('https://serpapi.com/search.json',{'engine':'google_scholar_author','author_id':SCHOLAR,'api_key':secret('SERPAPI_API_KEY'),'hl':'en','no_cache':'true'})
    if 'boumali' not in d['author']['name'].lower(): raise ValueError('Author mismatch')
    table={k:v['all'] for row in d['cited_by']['table'] for k,v in row.items() if isinstance(v,dict) and 'all' in v}
    return bibliometric(table['citations'],table['h_index'])

def scopus():
    h={'X-ELS-APIKey':secret('SCOPUS_API_KEY')}
    if os.getenv('SCOPUS_INSTTOKEN'): h['X-ELS-Insttoken']=os.environ['SCOPUS_INSTTOKEN']
    d=get('https://api.elsevier.com/content/author/author_id/'+SCOPUS,{'view':'ENHANCED'},h)['author-retrieval-response'][0]
    c=d['coredata']
    if c['dc:identifier']!='AUTHOR_ID:'+SCOPUS: raise ValueError('Author mismatch')
    return bibliometric(c['citation-count'],d['h-index'])

def web_of_science():
    d=get('https://api.clarivate.com/apis/wos-researcher/researchers',{'q':'RID='+RID,'limit':10},{'X-ApiKey':secret('WOS_API_KEY')})
    hits=[r for r in d['hits'] if RID in r['rid']]
    if len(hits)!=1: raise ValueError('Author mismatch')
    return bibliometric(hits[0]['totalTimesCited'],hits[0]['hIndex'])

def load(name):
    p=ROOT/name
    if p.exists():
        d=json.loads(p.read_text())
        if d['orcid']!=ORCID or d['schema_version']!=1 or not isinstance(d['sources'],dict): raise ValueError('Unexpected schema')
        return d
    return dict(schema_version=1,orcid=ORCID,sources={})

def attempt(fn):
    try: return fn(),'ok'
    except NotConfigured: return None,'API access not configured'
    except HTTPError as e: return None,'Retrieval failed (HTTP '+str(e.code)+')'
    except Exception as e: return None,'Retrieval failed ('+type(e).__name__+')'

def main():
    live,snap=load('metrics.json'),load('bibliometrics.json')
    jobs={'openalex':(live,openalex),'orcid':(live,orcid),'zenodo':(live,zenodo),'google_scholar':(snap,google_scholar),'scopus':(snap,scopus),'web_of_science':(snap,web_of_science)}
    with ThreadPoolExecutor(max_workers=4) as pool:
        results={k:pool.submit(attempt,fn) for k,(_,fn) in jobs.items()}
        for k,(doc,_) in jobs.items():
            value,status=results[k].result()
            if value is not None:
                old=doc['sources'].get(k,{})
                if value.get('recorded_on',TODAY)>=old.get('recorded_on','') and value.get('retrieved_at','')>=old.get('retrieved_at',''):
                    doc['sources'][k]=value
                else: status='Newer snapshot retained'
            doc.setdefault('status',{})[k]=status
            print(k+': '+status) # Never log request URLs or keys.
    snap.setdefault('status',{})['researchgate']='Manual verification required'
    for name,doc in [('metrics.json',live),('bibliometrics.json',snap)]:
        doc['checked_at']=NOW
        p=ROOT/name; temp=p.with_suffix('.tmp');temp.write_text(json.dumps(doc,ensure_ascii=False,indent=2)+'\n');temp.replace(p)
if __name__=='__main__': main()
