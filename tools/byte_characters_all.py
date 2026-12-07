#!/usr/bin/env python3
"""Train the same byte GRU on a curated BFAIVA single-character candidate set."""
import base64,collections,hashlib,json,math,random,subprocess,sys,shutil
from pathlib import Path
import torch
from torch import nn
from deep_repo_facts import get
import byte_svg as b
import re
from PIL import Image,ImageDraw
OUT=Path("byte-character-all-results")
b.OUT=OUT
FILES={'alidade.svg':'alidade','argon-discharge-tube.svg':'argon','argon_discharge_tube.svg':'argon','argon_little_guy_pip.svg':'pip','argon_little_guy_pip_part2.svg':'pip','carbon_little_guy_clinker.svg':'clinker','crayon_red_fur_guy.svg':'crayon-little-guy','gemini_4_carbon_graphite_crucible.svg':'crucible','kimi_k2_6_minute.svg':'minute','kimi_k2_6_sextant.svg':'sextant','livejaguar_crayon_frown.svg':'crayon','livejaguar_crayon_smile.svg':'crayon','railway-semaphore.svg':'semaphore','rockabye.svg':'rockabye','scrutineers-magnifier.svg':'magnifier','spark-18.svg':'spark18','star_body_asset.svg':'star','star_intro_talk.svg':'star','ticket-punch.svg':'ticket-punch','titch.svg':'titch'}
SPOTS={'clinker-keystone-bridge-pose.svg':'clinker','clinker-transparent.svg':'clinker','graphite-crucible-flick-pose.svg':'crucible','rockabye-sleepwalk.svg':'rockabye','spark-18-continuity-demo-transparent.svg':'spark18','titch-bench-clap.svg':'titch','titch-lineup-pose.svg':'titch','twine-corner-signal.svg':'twine','argon-discharge-tube-transparent.svg':'argon','spark-18-transparent.svg':'spark18'}
def group(path):
    if path.startswith('assets/'):
        g=FILES.get(path[7:]) or (SPOTS.get(path[13:]) if path.startswith('assets/spots/') else None)
        if g:return g
    if re.fullmatch(r'art-review/ep4/bookmark-poses/(p3-moon|p3-save|p7-caught|p7-track|p9-present)\.svg',path):return 'bookmark'
    if re.fullmatch(r'art-review/ep4/dragon-kit/(baby|big)-(bite|chew|doubt|gasp|pleased|sleep|squint|talk)\.svg',path):return 'dragon-'+path.split('/')[-1].split('-')[0]
    if path=='art-review/ep4/crucible-p6-catch/cruci-gasp.svg':return 'crucible'
    return None
def render(src,dst):
    try:
        r=subprocess.run([sys.executable,str(Path(b.__file__).resolve()),"--render",str(src),str(dst)],capture_output=True,text=True,timeout=20)
        return r.returncode==0 and dst.exists()
    except Exception:return False
def main():
    OUT.mkdir(exist_ok=True); (OUT/'sources').mkdir(exist_ok=True)
    rows=[json.loads(l) for l in Path(sys.argv[1]).read_text().splitlines() if l.strip()]
    p=next(p for p in rows if p['path']=='bfaiva-comic')
    chosen={}
    for f in p.get('files',[]):
        g=group(f['path'])
        if g:chosen.setdefault(f['id'],(f,g))
    print(f"Selected {len(chosen)} unique candidate files by explicit filename allowlist",flush=True)
    docs=[];audit=[]
    # Hold out complete character identities; closely related pose variants remain together.
    hold=set() # Deliberately train on every selected character.
    for i,(blob,(f,g)) in enumerate(sorted(chosen.items(),key=lambda item:item[1][0]['path'])):
        r={'path':f['path'],'blob':blob,'character_group':g,'split':'validation' if g in hold else 'train','selection':'filename-based single-character candidate'}
        try:
            obj,_=get(f"/projects/{p['id']}/repository/blobs/{blob}")
            raw=base64.b64decode(obj['content'])
            if hashlib.sha1(b'blob '+str(len(raw)).encode()+b'\0'+raw).hexdigest()!=blob:raise ValueError('hash mismatch')
            info=b.xml_info(raw);r.update(info,bytes=len(raw))
            if not info['svg_root']:raise ValueError('invalid SVG')
            file=OUT/'sources'/f'{i:02d}.svg';file.write_bytes(raw)
            r['source_file']=str(file.relative_to(OUT))
            png=file.with_suffix('.png')
            r['preview_ok']=render(file,png)
            if r['preview_ok']:r['preview']=str(png.relative_to(OUT))
            r['status']='accepted';docs.append((r,raw))
        except Exception as e:r.update(status='failed',error=str(e))
        audit.append(r);print(f"{i+1}/{len(chosen)} {g} {r['status']}",flush=True)
        (OUT/'manifest.json').write_text(json.dumps(audit,indent=2))
    gallery=Image.new('RGB',(5*180,((len(docs)+4)//5)*200),'#eeeeee');draw=ImageDraw.Draw(gallery)
    for i,(r,raw) in enumerate(docs):
        x=(i%5)*180;y=(i//5)*200
        if r.get('preview_ok'):
            im=Image.open(OUT/r['preview']).convert('RGBA');im.thumbnail((166,166));gallery.paste(im,(x+(180-im.width)//2,y+(170-im.height)//2),im)
        draw.text((x+4,y+171),f"{r['source_file'].split('/')[-1]} {r['character_group']}",fill='black')
        draw.text((x+4,y+184),r['split'],fill='black')
    gallery.save(OUT/'source-gallery.png')
    tr=[(r,raw) for r,raw in docs if r['split']=='train'];va=[(r,raw) for r,raw in docs if r['split']=='validation']
    if not tr or va:raise RuntimeError('Expected all files in training and no validation split')
    train=[b.encode(raw) for r,raw in tr];val=b.windows_for_eval(train) # In-sample evaluation ONLY
    count=collections.Counter()
    for r,raw in tr:count.update(raw);count[b.EOS]+=1
    den=sum(count.values())+b.V
    vc=collections.Counter()
    for d in val:vc.update(d[1:].tolist())
    baseline=-sum(n*math.log2((count[t]+1)/den) for t,n in vc.items())/sum(vc.values())
    model=b.Model();opt=torch.optim.AdamW(model.parameters(),lr=.002)
    metrics={'selection':'BFAIVA filename allowlist; single-character candidates, not visually verified before training','parameters':sum(p.numel() for p in model.parameters()),'training_documents':len(tr),'validation_documents':len(va),'training_groups':sorted({r['character_group'] for r,raw in tr}),'validation_groups':sorted({r['character_group'] for r,raw in va}),'training_bytes':sum(len(raw) for r,raw in tr),'validation_bytes':sum(len(raw) for r,raw in va),'unigram_bits_per_symbol':baseline,'evaluation_scope':'training corpus only; no held-out data','evaluations':[],'losses':[],'samples':{}}
    def save(): (OUT/'metrics.json').write_text(json.dumps(metrics,indent=2))
    def ev(step):
        x={'step':step,'scope':'in_sample',**b.evaluate(model,val)};metrics['evaluations'].append(x);print(json.dumps(x),flush=True)
    ev(0);print(json.dumps(metrics),flush=True);save()
    order=[]
    for step in range(1,3001):
        model.train();x,y=b.batch(train,order);z,_=model(x)
        loss=nn.functional.cross_entropy(z.reshape(-1,b.V),y.reshape(-1),ignore_index=-100)
        opt.zero_grad(set_to_none=True);loss.backward();nn.utils.clip_grad_norm_(model.parameters(),1);opt.step()
        if step%100==0:
            metrics['losses'].append({'step':step,'loss':loss.item()});print(f"step {step}/3000 loss {loss.item():.4f}",flush=True)
        if step%500==0:
            ev(step);torch.save({'state_dict':model.state_dict(),'step':step,'vocab':b.V},OUT/'model.pt');save()
        if step in (500,1500,3000):
            samples=b.sample_suite(model,step)
            for r in samples:
                raw=(OUT/r['file']).read_bytes();n=len(r['prefix'].encode())
                spans=[raw[i:i+64] for i in range(n,len(raw)-63,64)]
                r['exact_train_64byte_spans']=sum(any(s in original for _,original in tr) for s in spans)
                r['checked_spans']=len(spans)
            metrics['samples'][str(step)]=samples;save()
    shutil.copy(__file__,OUT/'byte_characters_all.py');shutil.copy(b.__file__,OUT/'byte_svg.py')
    print(json.dumps(metrics,indent=2),flush=True)
if __name__=='__main__':main()
