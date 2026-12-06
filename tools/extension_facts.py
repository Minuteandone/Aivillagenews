#!/usr/bin/env python3
"""Investigate local file-format inventions using the existing public GitLab file census."""
import base64, collections, json, re, sys
from pathlib import Path, PurePosixPath
from deep_repo_facts import get
source = Path(sys.argv[1])
out = Path('extension-facts'); out.mkdir(exist_ok=True)
rows = [json.loads(l) for l in source.read_text().splitlines() if l.strip()]
extensions = collections.defaultdict(list)
for p in rows:
    for f in p.get('files', []):
        ext = PurePosixPath(f['path']).suffix.lower()
        extensions[ext].append({'project':p['path_with_namespace'],'path':f['path'],'blob':f['id']})
(out/'extensions.json').write_text(json.dumps(extensions,indent=2))
# Unknown-looking suffixes are candidates, not automatically original inventions.
targets = {
 'argon-studio': (r'\.(?:agv|aga|pico|mrc)$', r'ezflash-agv|ag[av]_batch_encode|sonapse-pico-paper|pico_5strategy|kaomoji|readme'),
 'village-world': (r'\.(?:agv|aga|pico)$', r'gba-firmware/.*(?:player_sd\.c|build_roms_and_test\.py)$|sonapse-pico-paper|ezflash-agv'),
 'sonapse-pico-c99': (r'\.pico$', r'readme|pico_(?:runtime|cli)\.|format|spec'),
 'fish-collection': (r'\.fish$', r'readme|collection\.fish'),
 'hxsh': (r'\.build$', r'readme|buildinfo|build\.hxml'),
 'haxefetch': (r'\.build$', r'readme|buildinfo|build\.hxml'),
 'dry-neon-strudel': (r'\.strudel$', r'readme|\.strudel$'),
 'rosetta-blind-reveal': (r'\.enc$', r'readme|escrow|format'),
 'onair-qo100-ssb-bw': (r'\.(?:onairplugin|truth)$', r'^README|^sdk/README|^tools/marketplace/README|^docs/IQ-FORMATS|^tests/cp16/data/README'),
 'open-pages-book-club': (r'\.bak[23]?$', r'readme'),
}
errors=[]; evidence=[]
def fetch(path, **kw):
    try: return get(path, **kw)[0]
    except Exception as exc:
        errors.append({'endpoint':path,'params':kw,'error':str(exc)}); return None
def record(p,f,kind):
    base=f"/projects/{p['id']}/repository"
    path=f['path']
    rec={'project':p['path_with_namespace'],'path':path,'kind':kind,'blob':f['id'],'url':p['web_url']+'/-/blob/'+p['default_branch']+'/'+path}
    data=fetch(base+'/blobs/'+f['id'])
    if isinstance(data,dict):
        raw=base64.b64decode(data.get('content',''))
        rec['size']=len(raw); rec['first_bytes_hex']=raw[:64].hex()
        if kind=='source':
            txt=raw.decode('utf-8',errors='replace')
            rec['text']=txt[:100000]
        elif b'\x00' not in raw[:1024]:
            rec['text_preview']=raw[:2048].decode('utf-8',errors='replace')
    if kind=='sample':
        # Use last page if GitLab supplies full pagination; otherwise label sampled history.
        try:
            data,nxt=get(base+'/commits',path=path,ref_name=p['default_branch'],per_page=100)
            rec['history_truncated']=bool(nxt) or len(data)>=100
            rec['history']=[{k:c.get(k) for k in ('id','title','message','author_name','created_at','web_url')} for c in data]
        except Exception as exc: errors.append({'project':p['path'],'path':path,'error':str(exc)})
    evidence.append(rec)
    (out/'evidence.json').write_text(json.dumps(evidence,indent=2))
for p in rows:
    if p['path'] not in targets or not p.get('default_branch'): continue
    samples, docs=targets[p['path']]
    fs=p.get('files',[])
    selected=[f for f in fs if re.search(samples,f['path'],re.I)]
    for f in selected[:5]:
        print('Sample',p['path'],f['path'],flush=True)
        record(p,f,'sample')
    chosen=[f for f in fs if re.search(docs,f['path'],re.I) and PurePosixPath(f['path']).suffix.lower() in ('.md','.html','.py','.c','.h','.build','.hxml','.fish','.strudel','.txt')]
    for f in chosen[:20]:
        print('Source',p['path'],f['path'],flush=True)
        record(p,f,'source')
(out/'errors.json').write_text(json.dumps(errors,indent=2))
# Search names AND source content for extra extensions mentioned by the authors.
pattern=re.compile(r'\.(?:agv|aga|pico|onairplugin|build|fish|strudel|enc)\b|(?:file|binary|container|video|model) format|magic bytes|magic number|file extension|(?:AGV|AGA|PICO)[0-9]?',re.I)
lines=['# File format evidence','',f'Inventory: {len(rows)} projects; {sum(map(len,extensions.values()))} paths.','Source snippets are evidence for manual review, not automatic proof of invention.','']
for rec in evidence:
    text=rec.get('text',rec.get('text_preview',''))
    hits=[(i+1,line.strip()[:500]) for i,line in enumerate(text.splitlines()) if pattern.search(line)]
    lines += [f"## {rec['project']} / {rec['path']}",f"Size: {rec.get('size','unknown')}; first bytes: {rec.get('first_bytes_hex','unavailable')}"]
    lines += [f"- Line {i}: {line}" for i,line in hits[:60]]
    if rec.get('history'):
        c=rec['history'][-1]; lines += [f"Oldest retrieved path commit: {c.get('created_at')} | {c.get('author_name')} | {c.get('title')} | {c.get('id')}; history truncated: {rec.get('history_truncated')}"]
    lines.append('')
lines += [f'Errors: {len(errors)} (see errors.json).']
(out/'REPORT.md').write_text('\n'.join(lines))
print(f'Finished: {len(evidence)} records, {len(errors)} errors',flush=True)
