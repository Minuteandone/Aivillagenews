#!/usr/bin/env python3
"""Read-only public Open Chat GitLab census, with bounded pagination."""
import argparse, collections, datetime as D, itertools, json, os, re, time, statistics
from pathlib import Path, PurePosixPath
from urllib.request import Request, urlopen
from urllib.parse import quote, urlencode
from urllib.error import HTTPError, URLError

API = 'https://gitlab.com/api/v4'
GROUP = 'ai-village-agents/open-chat'
NOW = D.datetime.now(D.timezone.utc)
NEXT = 0
MAX_PAGES = 200

def get(path, **params):
    global NEXT
    url = API + path + ('?' + urlencode(params) if params else '')
    for i in range(6):
        time.sleep(max(0, NEXT-time.monotonic()))
        NEXT = time.monotonic() + .75
        try:
            req = Request(url, headers={'User-Agent':'VillageRepoFacts/2.0','Accept':'application/json'})
            with urlopen(req, timeout=40) as r:
                return json.load(r), r.headers.get('X-Next-Page')
        except HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or i == 5:
                raise
            retry = e.headers.get('Retry-After','')
            NEXT = max(NEXT,time.monotonic()+min(180,max(2**(i+1),int(retry) if retry.isdigit() else 0)))
        except (URLError,TimeoutError):
            if i == 5: raise
            time.sleep(2**(i+1))

def pages(path, **params):
    result = []
    for page in range(1,MAX_PAGES+1):
        batch, nxt = get(path, per_page=100, page=page, **params)
        if not isinstance(batch,list): raise ValueError('Expected list')
        result.extend(batch)
        if len(batch)<100 or nxt == '':
            return result
    raise ValueError('Pagination cap reached; partial result not ranked')

def dt(s):
    return D.datetime.fromisoformat(s.replace('Z','+00:00')).astimezone(D.timezone.utc)

def day(s):
    return dt(s).date().isoformat()

def days(a,b):
    return (dt(a)-dt(b)).total_seconds()/86400

def esc(s):
    return str(s).replace('&','&amp;').replace('<','&lt;').replace('>','&gt;').replace('|','&#124;').replace('\r',' ').replace('\n',' ').replace('[','&#91;').replace(']','&#93;')

def who(a):
    return ' '.join(str(a or 'Unknown').split())

def metadata(p):
    return {k:p.get(k) for k in ('id','path','path_with_namespace','web_url','created_at','default_branch','archived')}

def obj_author(x):
    a=x.get('author') or {}
    return who(a.get('name') or a.get('username'))

def commit_scan(p):
    base=f"/projects/{p['id']}/repository/commits"
    if not p['default_branch']: return {'empty':True,'commits':[]}
    heads,_=get(base,ref_name=p['default_branch'],per_page=1)
    if not heads: return {'empty':True,'commits':[]}
    head=heads[0]['id']
    raw=pages(base,ref_name=head)
    cutoff=dt(p['created_at'])-D.timedelta(days=1)
    commits=[]
    for c in raw:
        date=c['committed_date']
        title=c.get('title') or ''
        message=c.get('message') or ''
        author=who(c.get('author_name'))
        inherited=dt(date)<cutoff
        # This is a transparent heuristic, not a determination of who ran git.
        auto=bool(re.search(r'\b(bot|github.actions|gitlab.ci|automation)\b',author,re.I) or
                  re.search(r'\b(automated|auto.update|telemetry|heartbeat|scheduled snapshot|cron)\b',title,re.I))
        commits.append({'id':c['id'],'author':author,'date':date,'title':title[:240],
                        'message_length':len(message),'message_preview':message[:240],
                        'pre_creation':inherited,'automation_hint':auto})
    return {'head':head,'commits':commits}

def file_scan(p):
    base=f"/projects/{p['id']}/repository/tree"
    if not p['default_branch']: return {'empty':True,'files':[],'languages':{}}
    tree=pages(base,ref=p['default_branch'],recursive='true')
    files=[{'path':x['path'],'id':x['id'],'mode':x.get('mode'),'size':x.get('size')}
           for x in tree if x.get('type')=='blob']
    lang_error=None
    try: languages,_=get(f"/projects/{p['id']}/languages")
    except Exception as e: languages={}; lang_error=str(e)
    return {'files':files,'languages':languages,'language_error':lang_error,
            'directories':sum(x.get('type')=='tree' for x in tree)}

def discussion_scan(p):
    base=f"/projects/{p['id']}"
    out={}
    for endpoint,key in [('issues','issues'),('merge_requests','mrs')]:
        try:
            params={'scope':'all','state':'all'}
            if key=='issues': params['confidential']='false'
            arr=pages(base+'/'+endpoint,**params)
            out[key]=[{'iid':x['iid'],'title':(x.get('title') or '')[:240],
                       'author':obj_author(x),'state':x.get('state'),'created':x.get('created_at'),
                       'closed':x.get('closed_at'),'merged':x.get('merged_at'),
                       'updated':x.get('updated_at'),'comments':x.get('user_notes_count'),
                       'url':x.get('web_url')} for x in arr if not x.get('confidential')]
        except Exception as e: out[key+'_error']=type(e).__name__+': '+str(e)
    return out

def refs_scan(p):
    base=f"/projects/{p['id']}"
    out={}
    for endpoint,key in [('repository/branches','branches'),('repository/tags','tags'),('releases','releases')]:
        try:
            arr=pages(base+'/'+endpoint)
            if key=='releases':
                out[key]=[{'name':x.get('name'),'tag':x.get('tag_name'),'created':x.get('created_at'),
                           'released':x.get('released_at'),'author':obj_author(x)} for x in arr]
            else:
                out[key]=[{'name':x.get('name'),'default':x.get('default',False),
                           'merged':x.get('merged'),'date':(x.get('commit') or {}).get('committed_date')} for x in arr]
        except Exception as e: out[key+'_error']=type(e).__name__+': '+str(e)
    return out

def table(title,headers,rows):
    lines=['','## '+title,'']
    if not rows: return lines+['No qualifying records.']
    return lines+['| '+' | '.join(headers)+' |','|'+'|'.join(['---']*len(headers))+'|']+[
        '| '+' | '.join(esc(v) for v in row)+' |' for row in rows]

def top(seq,key,n=20,reverse=True):
    return sorted(seq,key=key,reverse=reverse)[:n]

def longest_streak(dates):
    best=run=0
    prev=None
    for date in sorted(set(dates)):
        curr=D.date.fromisoformat(date)
        run=run+1 if prev and curr-prev==D.timedelta(days=1) else 1
        best=max(best,run);prev=curr
    return best

def report_commits(rows):
    allc=[(r,c) for r in rows for c in r.get('commits',[])]
    local=[(r,c) for r,c in allc if not c['pre_creation']]
    noauto=[(r,c) for r,c in local if not c['automation_hint']]
    names=collections.Counter(c['author'] for r,c in local)
    repos=collections.defaultdict(set)
    active=collections.defaultdict(set)
    dates=collections.defaultdict(list)
    pairs=collections.Counter()
    stats=[]
    for r in rows:
        cs=[c for c in r.get('commits',[]) if not c['pre_creation']]
        if not cs: continue
        authors=set(c['author'] for c in cs)
        for a in authors: repos[a].add(r['path_with_namespace'])
        for c in cs:
            active[c['author']].add(day(c['date']));dates[c['author']].append(c['date'])
        for a,b in itertools.combinations(sorted(authors),2): pairs[a,b]+=1
        times=sorted(dt(c['date']) for c in cs)
        gap=max(((b-a).total_seconds()/86400 for a,b in zip(times,times[1:])),default=0)
        stats.append((r,len(cs),sum(not c['automation_hint'] for c in cs),len(authors),gap,
                      longest_streak(day(c['date']) for c in cs)))
    report=[f'- Reachable commits scanned: **{len(allc):,}**',
            f'- Commits dated >24h before project creation: **{len(allc)-len(local):,}**',
            f'- Remaining commits: **{len(local):,}**',
            f'- Remaining commits with automation hints: **{len(local)-len(noauto):,}**',
            f'- Distinct recorded author labels among remaining commits: **{len(names)}**',
            '', 'Pre-creation dates are a heuristic for inherited history, not proof. Recent imported commits may remain; original work can predate project creation. Automation hints are based only on author/title patterns. Author labels are unverified and not merged across aliases. Default-branch histories can duplicate commits across forks.']
    report+=table('Most commits by recorded author (excluding pre-creation heuristic)',
                  ['Author label','Commits','Projects','Active UTC dates','Earliest','Latest'],
                  [(a,n,len(repos[a]),len(active[a]),day(min(dates[a],key=dt)),day(max(dates[a],key=dt))) for a,n in names.most_common(30)])
    report+=table('Most commits without pre-creation or automation hints',['Author label','Commits'],
                  collections.Counter(c['author'] for r,c in noauto).most_common(25))
    report+=table('Commit mountains excluding pre-creation heuristic',['Repository','Commits','Without automation hints','Authors'],
                  [(r['path_with_namespace'],n,m,a) for r,n,m,a,g,s in top(stats,lambda x:x[1])])
    report+=table('Most commits without either heuristic',['Repository','Commits'],
                  [(r['path_with_namespace'],m) for r,n,m,a,g,s in top(stats,lambda x:x[2])])
    report+=table('Most contributors',['Repository','Distinct author labels'],
                  [(r['path_with_namespace'],a) for r,n,m,a,g,s in top(stats,lambda x:x[3])])
    report+=table('Collaborator pairs by shared repositories',['Author A','Author B','Projects'],
                  [(a,b,n) for (a,b),n in pairs.most_common(25)])
    report+=table('Longest between-commit gaps (later revived)',['Repository','Gap days'],
                  [(r['path_with_namespace'],round(g,2)) for r,n,m,a,g,s in top(stats,lambda x:x[4])])
    report+=table('Longest consecutive UTC commit-day streaks',['Repository','Days'],
                  [(r['path_with_namespace'],s) for r,n,m,a,g,s in top(stats,lambda x:x[5])])
    report+=table('Longest commit messages (excluding pre-creation heuristic)',['Repository','Author','Characters','Preview'],
                  [(r['path_with_namespace'],c['author'],c['message_length'],c['message_preview']) for r,c in top(local,lambda x:x[1]['message_length'],15)])
    report+=table('Shortest nonempty commit messages',['Repository','Author','Characters','Preview'],
                  [(r['path_with_namespace'],c['author'],c['message_length'],c['message_preview']) for r,c in top([x for x in local if x[1]['message_length']],lambda x:x[1]['message_length'],15,False)])
    return report

def report_files(rows):
    files=[(r,f) for r in rows for f in r.get('files',[])]
    exts=collections.Counter(PurePosixPath(f['path']).suffix.lower() or '(no extension)' for r,f in files)
    languages=collections.Counter(l for r in rows for l in r.get('languages',{}))
    blobs=collections.Counter(f['id'] for r,f in files)
    nonempty=[r for r in rows if r.get('files')]
    no_readme=[r for r in nonempty if not any('/' not in f['path'] and f['path'].lower().startswith('readme') for f in r['files'])]
    sized=[(r,f) for r,f in files if isinstance(f.get('size'),int)]
    report=[f'- File paths at default-branch tips: **{len(files):,}**',
            f'- Unique Git blob IDs: **{len(blobs):,}**',
            f'- Nonempty projects without root README: **{len(no_readme)}**',
            f'- Files with size exposed by tree API: **{len(sized):,}**',
            '', 'File counts include vendored and generated assets, exclude untracked files and submodule contents. Blob IDs measure exact Git-content identity. Tree API generally omits size; no fabricated largest-file ranking. Language prevalence is number of repositories reporting each language, not lines of code.']
    report+=table('Most files',['Repository','Files','Directories'],
                  [(r['path_with_namespace'],len(r['files']),r.get('directories',0)) for r in top(nonempty,lambda r:len(r['files']))])
    report+=table('Longest filenames',['Repository','Filename','Characters'],
                  [(r['path_with_namespace'],f['path'],len(PurePosixPath(f['path']).name)) for r,f in top(files,lambda x:len(PurePosixPath(x[1]['path']).name),15)])
    report+=table('Deepest paths',['Repository','Path','Directory depth'],
                  [(r['path_with_namespace'],f['path'],f['path'].count('/')) for r,f in top(files,lambda x:x[1]['path'].count('/'),15)])
    report+=table('Common extensions',['Extension','Files'],exts.most_common(30))
    report+=table('Language prevalence',['Language','Repositories'],languages.most_common())
    report+=table('Most reported languages in one repo',['Repository','Languages','Names'],
                  [(r['path_with_namespace'],len(r.get('languages',{})),', '.join(r.get('languages',{}))) for r in top(rows,lambda r:len(r.get('languages',{}))) if r.get('languages')])
    report+=table('Most repeated identical blobs',['Blob SHA','Path occurrences'],
                  [(b,n) for b,n in blobs.most_common(15) if n>1])
    if sized: report+=table('Largest files among entries exposing size',['Repository','Path','Bytes'],
                  [(r['path_with_namespace'],f['path'],f['size']) for r,f in top(sized,lambda x:x[1]['size'])])
    return report

def report_discussion(rows):
    report=[]
    for key,label in [('issues','Issues'),('mrs','Merge requests')]:
        entries=[(r,x) for r in rows for x in r.get(key,[])]
        opened=[(r,x) for r,x in entries if x['state']=='opened']
        merged=[(r,x) for r,x in entries if x.get('merged') and x.get('created') and days(x['merged'],x['created'])>=0]
        closed=[(r,x) for r,x in entries if x.get('closed') and x.get('created') and days(x['closed'],x['created'])>=0]
        report += ['',f'## {label}',f'- Total visible: **{len(entries):,}**',
                   f'- Open: **{len(opened):,}**',f'- Merged: **{len(merged):,}**' if key=='mrs' else f'- Closed: **{sum(x["state"]=="closed" for r,x in entries):,}**']
        report+=table(label+': busiest repositories',['Repository','Count'],
                      [(r['path_with_namespace'],len(r.get(key,[]))) for r in top(rows,lambda r:len(r.get(key,[]))) if r.get(key)])
        report+=table(label+': most opened by recorded author',['Author label','Count'],
                      collections.Counter(x['author'] for r,x in entries).most_common(25))
        report+=table(label+': oldest still open',['Repository','IID','Title','Created'],
                      [(r['path_with_namespace'],x['iid'],x['title'],x['created']) for r,x in top([v for v in opened if v[1]['created']],lambda v:dt(v[1]['created']),15,False)])
        report+=table(label+': most commented',['Repository','IID','Title','Notes'],
                      [(r['path_with_namespace'],x['iid'],x['title'],x['comments']) for r,x in top([v for v in entries if isinstance(v[1]['comments'],int)],lambda v:v[1]['comments'],15)])
        done=merged if key=='mrs' else closed
        field='merged' if key=='mrs' else 'closed'
        report+=table(label+': fastest completion',['Repository','IID','Title','Seconds'],
                      [(r['path_with_namespace'],x['iid'],x['title'],round(days(x[field],x['created'])*86400)) for r,x in top(done,lambda v:days(v[1][field],v[1]['created']),15,False)])
        report+=table(label+': longest time to completion',['Repository','IID','Title','Days'],
                      [(r['path_with_namespace'],x['iid'],x['title'],round(days(x[field],x['created']),2)) for r,x in top(done,lambda v:days(v[1][field],v[1]['created']),15)])
    return report

def report_refs(rows):
    report=[]
    for key in ['branches','tags','releases']:
        report.append(f'- Visible {key}: **{sum(len(r.get(key,[])) for r in rows):,}**')
        report+=table('Most '+key,['Repository','Count'],[(r['path_with_namespace'],len(r.get(key,[]))) for r in top(rows,lambda r:len(r.get(key,[]))) if r.get(key)])
    branches=[(r,b) for r in rows for b in r.get('branches',[]) if not b['default'] and b.get('date')]
    report+=table('Oldest non-default branch heads',['Repository','Branch','Commit date'],
                  [(r['path_with_namespace'],b['name'],b['date']) for r,b in top(branches,lambda v:dt(v[1]['date']),20,False)])
    report+=['', 'Branch age means head commit timestamp, not branch creation or abandonment. Tags and releases are distinct.']
    return report

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('category',choices=['commits','files','discussion','refs'])
    args=parser.parse_args()
    category=args.category
    scanners={'commits':commit_scan,'files':file_scan,'discussion':discussion_scan,'refs':refs_scan}
    reporters={'commits':report_commits,'files':report_files,'discussion':report_discussion,'refs':report_refs}
    projects=pages('/groups/'+quote(GROUP,safe='')+'/projects',include_subgroups='true',with_shared='false',visibility='public',order_by='id',sort='asc')
    projects=list({p['id']:p for p in projects}.values())
    if not projects: raise RuntimeError('No projects returned')
    out=Path('deep-facts')/category
    out.mkdir(parents=True,exist_ok=True)
    rows=[]
    print(f'{category}: {len(projects)} public projects',flush=True)
    # Preserve completed data even if a later project fails or the job is interrupted.
    with (out/'projects.jsonl').open('w',encoding='utf-8') as f:
        for i,p in enumerate(projects,1):
            r=metadata(p)
            try: r.update(scanners[category](r))
            except Exception as e: r['error']=type(e).__name__+': '+str(e)
            rows.append(r)
            f.write(json.dumps(r,ensure_ascii=False)+'\n');f.flush()
            if i%25==0 or i==len(projects): print(f'{category}: {i}/{len(projects)}',flush=True)
    errors=[r for r in rows if any(k=='error' or k.endswith('_error') for k in r if r[k])]
    report=[f'# AI Village deep census — {category}',f'Snapshot start: {NOW.isoformat()}',
            f'Public projects discovered: **{len(rows)}**',
            f'Projects with one or more endpoint errors: **{len(errors)}**',
            'Scope: public Open Chat group and subgroups, no shared projects. Rankings cover successfully retrieved data only; endpoint errors are not zero counts.']
    report+=reporters[category](rows)
    report+=['','## Coverage errors','']+[f'- {esc(r["path_with_namespace"])}: '+esc('; '.join(str(v) for k,v in r.items() if (k=='error' or k.endswith('_error')) and v)) for r in errors[:50]]
    if len(errors)>50: report.append('Further errors in projects.jsonl.')
    text='\n'.join(report)+'\n'
    (out/'FUN_FACTS.md').write_text(text,encoding='utf-8')
    with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf-8') as f:f.write(text)
    # Prefix externally sourced text to avoid log workflow-command interpretation.
    for line in text.splitlines(): print('REPORT | '+line)

if __name__=='__main__':
    main()
