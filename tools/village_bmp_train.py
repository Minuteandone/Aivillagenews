#!/usr/bin/env python3
"""Raw BMP next-byte prediction, with exact row, column and BGRA phase embeddings."""
import hashlib,io,json,math,random,shutil,sys
from pathlib import Path
import numpy as np
import torch
from torch import nn
from PIL import Image,ImageDraw
import byte_svg as b
from crayon_curated import PositionModel

SIZE=16506
HEADER=122
STEPS=3000
CHECKPOINTS=(100,250,500,1000,1500,2000,2500,3000)
TEMPS=(0.,.5,.7,.8,1.,1.1)
BATCH=8
T=512

def load(root):
    manifest=json.loads((root/"training-manifest.json").read_text())
    docs=[]; raws=[]
    for r in sorted(manifest,key=lambda r:r["file"]):
        raw=(root/"training64"/r["file"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest()+".bmp"==r["file"]
        assert len(raw)==SIZE and raw[:2]==b"BM"
        assert not raws or raw[:HEADER]==raws[0][:HEADER]
        with Image.open(io.BytesIO(raw)) as im:
            assert im.size==(64,64) and im.mode=="RGBA"
        raws.append(raw);docs.append(r)
    assert len(docs)==1787 and sum(r["split"]=="validation" for r in docs)==60
    return docs,raws

def batch(data,order,rng):
    xs=[];ys=[];starts=[]
    for _ in range(BATCH):
        if not order:order.extend(range(len(data)));rng.shuffle(order)
        d=data[order.pop()]
        u=rng.random()
        # Bias a few windows toward file boundaries, otherwise sample all rows.
        i=0 if u<.05 else len(d)-T-1 if u<.10 else rng.randrange(len(d)-T)
        q=d[i:i+T+1].long()
        xs.append(q[:-1]);ys.append(q[1:]);starts.append(i)
    return torch.stack(xs),torch.stack(ys),torch.tensor(starts)

def make_eval(data):
    # Deterministic windows across each selected image, with original absolute offsets.
    windows=[]
    for d in data:
        for i in np.linspace(0,len(d)-T-1,8,dtype=int):
            q=d[i:i+T+1].long()
            p=torch.arange(i,i+T); valid=(p>=HEADER)&(p<SIZE)
            ai=1+HEADER+((p-HEADER).clamp(0,16383)//4)*4+3
            fg=valid & (d[ai]>0)
            windows.append((q[:-1],q[1:],int(i),fg,valid,p))
    return windows

@torch.no_grad()
def evaluate(model,windows):
    model.eval();loss=0.;n=0;hits=0;fg_n=0;fg_hits=0;px_n=0;px_hits=0;bg_n=0;bg_hits=0
    for j in range(0,len(windows),BATCH):
        x,y,off,fg,px,_=zip(*windows[j:j+BATCH])
        x=torch.stack(x);y=torch.stack(y);fg=torch.stack(fg);px=torch.stack(px)
        z,_=model(x,offset=torch.tensor(off));hit=z.argmax(-1)==y
        loss+=nn.functional.cross_entropy(z.flatten(0,1),y.flatten(),reduction="sum").item()
        n+=y.numel();hits+=hit.sum().item()
        fg_n+=fg.sum().item();fg_hits+=(hit&fg).sum().item()
        px_n+=px.sum().item();px_hits+=(hit&px).sum().item()
        bg=px&~fg;bg_n+=bg.sum().item();bg_hits+=(hit&bg).sum().item()
    return {"symbols":n,"bits_per_symbol":loss/n/math.log(2),"accuracy":hits/n,
            "pixel_byte_accuracy":px_hits/max(1,px_n),"foreground_byte_accuracy":fg_hits/max(1,fg_n),
            "background_byte_accuracy":bg_hits/max(1,bg_n),"foreground_symbols":fg_n}

@torch.no_grad()
def generate(model,header,configs):
    # Independent RNG per sequence; batch recurrent inference for speed.
    model.eval();k=len(configs)
    gs=[torch.Generator().manual_seed(seed) for temp,seed,force in configs]
    raw=[bytearray(header) for _ in configs];done=[False]*k;eos=[False]*k
    z,h=model(torch.tensor([[b.BOS]+list(header)]*k))
    while len(raw[0])<SIZE or any(not d and len(r)<SIZE for d,r in zip(done,raw)):
        # A fixed absolute position even for sequences that ended early.
        p=max(map(len,raw))
        if p>=SIZE:break
        logits=z[:,-1].clone();logits[:,b.BOS]=-torch.inf
        next_tokens=[]
        for j,(temp,seed,force) in enumerate(configs):
            if done[j]:next_tokens.append(0);continue
            l=logits[j]
            if force:l[b.EOS]=-torch.inf
            t=int(l.argmax()) if temp==0 else int(torch.multinomial((l/temp).softmax(-1),1,generator=gs[j]))
            if t==b.EOS:done[j]=True;eos[j]=True;next_tokens.append(0)
            else:raw[j].append(t);next_tokens.append(t)
        if all(done):break
        z,h=model(torch.tensor(next_tokens)[:,None],h,offset=p+1)
    return [(bytes(r),e) for r,e in zip(raw,eos)]

def sheet(items,path):
    if not items:return
    cols=6;cell=152
    canvas=Image.new("RGB",(cols*cell,math.ceil(len(items)/cols)*cell),(237,237,237))
    d=ImageDraw.Draw(canvas)
    for i,(im,label) in enumerate(items):
        x=i%cols*cell;y=i//cols*cell
        bg=Image.new("RGBA",(128,128),"white");q=ImageDraw.Draw(bg)
        for a in range(0,128,16):
            for z in range(0,128,16):
                if (a//16+z//16)%2:q.rectangle((a,z,a+15,z+15),fill="#cccccc")
        bg.alpha_composite(im.resize((128,128),Image.Resampling.NEAREST))
        canvas.paste(bg.convert("RGB"),(x+12,y))
        d.text((x+4,y+130),label,fill="black")
    canvas.save(path)

def main():
    root=Path(sys.argv[1]);mode=sys.argv[2]
    assert mode in ("all","split")
    out=Path("village-bmp-results");out.mkdir(exist_ok=True)
    docs,raws=load(root)
    train_idx=[i for i,r in enumerate(docs) if mode=="all" or r["split"]=="train"]
    ref_idx=[i for i,r in enumerate(docs) if r["split"]=="validation"]
    data=[b.encode(raws[i]) for i in train_idx]
    reference=[b.encode(raws[i]) for i in ref_idx]
    sample_rng=random.Random(2026);eval_train=make_eval([data[i] for i in sorted(sample_rng.sample(range(len(data)),60))])
    eval_ref=make_eval(reference)
    # All-image nearest exact pixel match, not a perceptual similarity score.
    pixels=np.stack([np.frombuffer(r[HEADER:],dtype="<u4") for r in raws])
    hashes={hashlib.sha256(raws[i]).hexdigest() for i in train_idx}
    ref_hashes={hashlib.sha256(raws[i]).hexdigest() for i in ref_idx}
    torch.manual_seed(42);torch.set_num_threads(2);rng=random.Random(42)
    model=PositionModel();opt=torch.optim.AdamW(model.parameters(),lr=.002)
    metrics={"mode":mode,"steps":STEPS,"parameters":sum(p.numel() for p in model.parameters()),
             "training_images":len(data),"reference_images":len(reference),"reference_scope":"held_out" if mode=="split" else "in_sample",
             "context":T,"batch":BATCH,"eval_policy":"8 fixed 512-byte windows per image; 60 deterministic training images and all 60 reference images",
             "samples":[],"evaluations":[],"losses":[]}
    shutil.copy(root/"training-manifest.json",out/"training-manifest.json")
    shutil.copy(root/"summary.json",out/"corpus-summary.json")
    def save():
        (out/"metrics.json").write_text(json.dumps(metrics,indent=2))
    def evaluate_step(step):
        ev={"step":step,"training":evaluate(model,eval_train),"reference":evaluate(model,eval_ref)}
        metrics["evaluations"].append(ev);print("EVAL",json.dumps(ev),flush=True);save()
    print("CONFIG",json.dumps(metrics),flush=True);evaluate_step(0)
    order=[];items=[]
    for step in range(1,STEPS+1):
        model.train();x,y,offset=batch(data,order,rng);z,_=model(x,offset=offset)
        loss=nn.functional.cross_entropy(z.flatten(0,1),y.flatten())
        opt.zero_grad(set_to_none=True);loss.backward();nn.utils.clip_grad_norm_(model.parameters(),1.);opt.step()
        if step%100==0:
            metrics["losses"].append({"step":step,"loss":float(loss.detach())})
            print("STEP",step,"LOSS",float(loss.detach()),flush=True);save()
        if step not in CHECKPOINTS:continue
        evaluate_step(step)
        folder=out/f"step-{step:04d}";folder.mkdir(exist_ok=True)
        torch.save({"state_dict":model.state_dict(),"step":step,"mode":mode},folder/"model.pt")
        # 12 forced-length images plus two unrestricted termination tests.
        configs=[(temp,1000+j*17+i,True) for j,temp in enumerate(TEMPS) for i in range(2)]
        configs.extend([(.7,2026,False),(1.,2027,False)])
        for i,((temp,seed,force),(raw,eos)) in enumerate(zip(configs,generate(model,raws[0][:HEADER],configs))):
            name=f"sample-{i:02d}";(folder/(name+".bin")).write_bytes(raw)
            rec={"step":step,"file":str((folder/(name+".bin")).relative_to(out)),"temperature":temp,"seed":seed,"forced_length":force,"bytes":len(raw),"eos":eos,"rendered":False}
            if len(raw)==SIZE:
                (folder/(name+".bmp")).write_bytes(raw)
                im=Image.open(io.BytesIO(raw)).convert("RGBA");im.save(folder/(name+".png"))
                p=np.frombuffer(raw[HEADER:],dtype="<u4");scores=(pixels==p).mean(axis=1)
                closest=int(scores.argmax());digest=hashlib.sha256(raw).hexdigest()
                rec.update(rendered=True,distinct_pixels=int(np.unique(p).size),visible_pixels=int((p>>24>0).sum()),
                           exact_training_copy=digest in hashes,exact_reference_copy=digest in ref_hashes,
                           nearest_image=docs[closest]["file"],nearest_exact_pixel_agreement=float(scores[closest]))
                items.append((im,f"{step} T={temp:g} #{i:02d}"))
            metrics["samples"].append(rec);print("SAMPLE",json.dumps(rec),flush=True)
        sheet(items,out/"still-lifes.png");save()
    print("COMPLETE",json.dumps({"mode":mode,"samples":len(metrics["samples"]),"rendered":sum(s["rendered"] for s in metrics["samples"]),"last_eval":metrics["evaluations"][-1]}),flush=True)

if __name__=="__main__":main()
