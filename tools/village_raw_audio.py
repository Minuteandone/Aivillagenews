#!/usr/bin/env python3
"""Villagerooms Still Sounds: autoregressive unsigned 8-bit PCM at 16 kHz."""
import argparse, base64, collections, hashlib, json, math, os, random, shutil, subprocess, tempfile, wave
from pathlib import Path
import numpy as np
import torch
from torch import nn
from deep_repo_facts import get
RATE=16000; BOS=256; V=257; CTX=512; BATCH=16
CHECKPOINTS=(0,100,250,500,1000,1500,2000,2500,3000)
EXTS={".wav",".mp3",".ogg"}
# Exclude known external soundtrack imports, ambiguous stimulus/recorded voice,
# and radio codec test fixtures from this first Village-created-audio candidate set.
EXCLUDE={"onair-qo100-ssb-bw","village-object-show","bfaiva-comic","the-lost-and-found-object-show","audio-test-20260930","fish-collection"}
def write_json(p,obj):p.write_text(json.dumps(obj,indent=2),encoding="utf8")
def git_hash(b):return hashlib.sha1(b"blob "+str(len(b)).encode()+b"\0"+b).hexdigest()
def wav_out(path,b):
    with wave.open(str(path),"wb") as w:w.setparams((1,1,RATE,0,"NONE","not compressed"));w.writeframes(b)
def decode(raw,ext):
    if raw.startswith(b"version https://git-lfs.github.com/spec/v1"):raise ValueError("LFS pointer")
    with tempfile.TemporaryDirectory() as d:
        src=Path(d)/("source"+ext);src.write_bytes(raw);dest=Path(d)/"audio.pcm"
        p=subprocess.run(["ffmpeg","-nostdin","-v","error","-protocol_whitelist","file,pipe","-i",str(src),"-map","0:a:0","-vn","-ac","1","-ar",str(RATE),"-c:a","pcm_u8","-f","u8","-t","600",str(dest)],capture_output=True,timeout=150)
        if p.returncode or not dest.exists():raise ValueError(p.stderr.decode(errors="replace")[-300:])
        return dest.read_bytes()
def stats(b):
    a=np.frombuffer(b,np.uint8);x=a.astype(np.float64)-128
    counts=np.bincount(a,minlength=256);p=counts[counts>0]/max(1,len(a))
    return dict(samples=len(a),seconds=len(a)/RATE,rms=float(np.sqrt(np.mean(x*x))) if len(a) else 0.,near_silence_fraction=float(np.mean(np.abs(x)<=1)) if len(a) else 1.,unique_values=int(len(p)),entropy_bits=float(-np.sum(p*np.log2(p))),lag1_correlation=float(np.corrcoef(x[:-1],x[1:])[0,1]) if len(x)>2 and np.std(x[:-1])>0 and np.std(x[1:])>0 else None)
def inventory(census):
    groups=collections.defaultdict(list)
    for line in Path(census).read_text().splitlines():
        if not line.strip():continue
        p=json.loads(line)
        for f in p.get("files",[]):
            ext=Path(f["path"]).suffix.lower()
            if ext in EXTS:groups[f["id"]].append(dict(project=p["path_with_namespace"],project_id=p["id"],path=f["path"],ext=ext))
    return groups
def collect(census,cache,out):
    groups=inventory(census);audit=[];records={}
    cache.mkdir(parents=True,exist_ok=True)
    print("AUDIO INVENTORY",len(groups),"blobs",sum(map(len,groups.values())),"paths",flush=True)
    for i,(blob,locs) in enumerate(sorted(groups.items()),1):
        rec=dict(blob=blob,locations=locs,status="failed");audit.append(rec)
        eligible=[l for l in locs if l["project"].split("/")[-1] not in EXCLUDE and not any(s in l["path"].lower() for s in ("sneaky-snitch","spy-glass","new-friendly","monkeys-spinning-monkeys","ledger-assets/"))]
        if not eligible:rec["status"]="excluded";rec["reason"]="known external/ambiguous audio or radio fixture";continue
        errors=[]
        for l in eligible[:3]:
            try:
                obj,_=get(f"/projects/{l['project_id']}/repository/blobs/{blob}")
                raw=base64.b64decode("".join(obj["content"].split()),validate=True)
                if git_hash(raw)!=blob:raise ValueError("Git hash mismatch")
                if len(raw)>100*1024**2:raise ValueError("Source >100 MiB")
                b=decode(raw,l["ext"])
                if len(b)<CTX+1:raise ValueError("Too short")
                digest=hashlib.sha256(b).hexdigest()
                if digest not in records:
                    (cache/(digest+".pcm")).write_bytes(b)
                    records[digest]=dict(file=digest+".pcm",sha256=digest,sources=[],**stats(b))
                records[digest]["sources"].extend(eligible)
                rec.update(status="accepted",source_bytes=len(raw),pcm_sha256=digest,seconds=len(b)/RATE,at_duration_cap=len(b)>=600*RATE)
                break
            except Exception as e:errors.append(str(e)[:400])
        if errors:rec["errors"]=errors
        if i%10==0 or i==len(groups):
            print(f"Collected {i}/{len(groups)}: {len(records)} unique PCM clips",flush=True)
            write_json(out/"collection-manifest.json",audit)
    write_json(out/"collection-manifest.json",audit)
    # Whole-project split; aliases in the same normalized SHA always stay together.
    # Hold out projects not mirrored in training by selecting only exclusive records.
    rows=list(records.values())
    projects=sorted({s["project"] for r in rows for s in r["sources"]})
    rng=random.Random(42);rng.shuffle(projects)
    held=set()
    def val(r):return all(s["project"] in held for s in r["sources"])
    for p in projects:
        if sum(val(r) for r in rows)>=max(4,round(.15*len(rows))):break
        if len(projects)-len(held)<=2:break
        held.add(p)
    for r in rows:r["split"]="validation" if val(r) else "train"
    write_json(out/"pcm-manifest.json",rows)
    summary=dict(candidate_blobs=len(groups),candidate_paths=sum(map(len,groups.values())),statuses=dict(collections.Counter(r["status"] for r in audit)),normalized_unique=len(rows),total_seconds=sum(r["seconds"] for r in rows),split_counts=dict(collections.Counter(r["split"] for r in rows)),split_seconds={s:sum(r["seconds"] for r in rows if r["split"]==s) for s in ("train","validation")},held_projects=sorted(held),excluded_projects=sorted(EXCLUDE),sample_rate=RATE,format="mono linear unsigned 8-bit PCM",limit_seconds_per_file=600,limitations="Project/filename screening only, not a complete authorship/license audit. Exact decoded PCM deduplication only; lossy encodings or related stems may cross split. No original recordings uploaded.")
    write_json(out/"collection-summary.json",summary);print(json.dumps(summary),flush=True)
    return rows
class Model(nn.Module):
    def __init__(self):
        super().__init__();self.emb=nn.Embedding(V,96);self.gru=nn.GRU(96,192,2,batch_first=True);self.head=nn.Linear(192,256)
    def forward(self,x,h=None):
        y,h=self.gru(self.emb(x),h);return self.head(y),h
def load(rows,cache):
    return [(r,torch.from_numpy(np.fromfile(cache/r["file"],dtype=np.uint8))) for r in rows]
def make_batch(clips,rng,batch=BATCH):
    xs=[];ys=[]
    for _ in range(batch):
        r,d=rng.choice(clips)
        if rng.random()<.05:
            x=torch.cat((torch.tensor([BOS]),d[:CTX-1].long()));y=d[:CTX].long()
        else:
            s=rng.randrange(len(d)-CTX);q=d[s:s+CTX+1].long();x=q[:-1];y=q[1:]
        xs.append(x);ys.append(y)
    return torch.stack(xs),torch.stack(ys)
@torch.inference_mode()
def evaluate(model,clips):
    rng=random.Random(1729);loss=correct=n=prev=flat=0;active=active_correct=0
    model.eval()
    for _ in range(8):
        x,y=make_batch(clips,rng);z,_=model(x)
        pred=z.argmax(-1);loss+=nn.functional.cross_entropy(z.flatten(0,1),y.flatten(),reduction="sum").item()
        n+=y.numel();correct+=int((pred==y).sum());prev+=int((x==y).sum());flat+=int((y==128).sum())
        mask=(y-128).abs()>1;active+=int(mask.sum());active_correct+=int(((pred==y)&mask).sum())
    return dict(accuracy=correct/n,bits_per_sample=loss/n/math.log(2),previous_sample_baseline=prev/n,silence_baseline=flat/n,active_accuracy=active_correct/max(1,active),active_fraction=active/n,symbols=n)
@torch.inference_mode()
def sample_batch(model,prefix,configs,n):
    model.eval();k=len(configs);gs=[torch.Generator().manual_seed(s) for _,s in configs]
    z,h=model(torch.tensor([prefix]*k));out=np.empty((k,n),np.uint8)
    temps=torch.tensor([max(.001,t) for t,_ in configs])[:,None];greedy=torch.tensor([t==0 for t,_ in configs])
    for i in range(n):
        logits=z[:,-1,:];probs=(logits/temps).softmax(-1)
        # Independent reproducible seed per sample; vectorized recurrence.
        u=torch.stack([torch.rand((),generator=g) for g in gs])[:,None]
        next_token=(probs.cumsum(-1)<u).sum(-1).clamp(max=255)
        next_token=torch.where(greedy,logits.argmax(-1),next_token)
        out[:,i]=next_token.numpy();z,h=model(next_token[:,None],h)
    return [r.tobytes() for r in out]
def train(rows,cache,out,mode,steps=3000):
    torch.manual_seed(42);rng=random.Random(42)
    source_bytes=[(cache/r["file"]).read_bytes() for r in rows]
    all_clips=load(rows,cache);training=[c for c in all_clips if mode=="all" or c[0]["split"]=="train"]
    evaluation=[c for c in all_clips if mode=="all" or c[0]["split"]=="validation"]
    if not training or not evaluation:raise RuntimeError("Empty train/eval split")
    model=Model();opt=torch.optim.AdamW(model.parameters(),lr=.002)
    configs=[(0,101),(.6,101),(.6,202),(.9,101),(.9,202),(1.2,101),(1.2,202)]
    prompts=[("unseeded",[BOS],None)]
    for i in range(min(2,len(evaluation))):
        r,d=evaluation[round(i*(len(evaluation)-1)/max(1,min(2,len(evaluation))-1))]
        offset=max(0,(len(d)-CTX)//2)
        prompts.append((f"seeded{i}",d[offset:offset+CTX].long().tolist(),dict(sha256=r["sha256"],offset=offset,length=CTX)))
    metrics=dict(mode=mode,scope="in_sample" if mode=="all" else "project_held_out",architecture="2-layer GRU raw linear U8 PCM",parameters=sum(p.numel() for p in model.parameters()),sample_rate=RATE,context=CTX,batch=BATCH,steps=steps,train_clips=len(training),eval_clips=len(evaluation),checkpoints=[],samples=[])
    def save():write_json(out/"metrics.json",metrics)
    for step in range(steps+1):
        if step:
            model.train();x,y=make_batch(training,rng);z,_=model(x);loss=nn.functional.cross_entropy(z.flatten(0,1),y.flatten())
            opt.zero_grad(set_to_none=True);loss.backward();nn.utils.clip_grad_norm_(model.parameters(),1);opt.step()
            if step%100==0:print(f"step {step}/{steps}: loss {loss.item():.5f}",flush=True)
        if step not in CHECKPOINTS and step!=steps:continue
        ev=dict(step=step,**evaluate(model,evaluation));metrics["checkpoints"].append(ev);save();print(json.dumps(ev),flush=True)
        folder=out/f"step-{step:04d}";folder.mkdir()
        torch.save(dict(step=step,state_dict=model.state_dict(),optimizer=opt.state_dict(),rng=rng.getstate(),torch_rng=torch.get_rng_state()),folder/"model.pt")
        n=8000 if step<250 else 16000 if step<1000 else 32000
        for name,prefix,source in prompts:
            for (t,s),b in zip(configs,sample_batch(model,prefix,configs,n)):
                stem=f"{name}-t{t}-s{s}";rec=dict(step=step,mode=name,prefix=source,temperature=t,seed=s,**stats(b))
                # Check several long, nonconstant, exact generated spans against decoded source.
                # Withhold those raw generations from public artifacts if a long match occurs.
                spans=[b[i:i+2048] for i in range(0,len(b)-2047,2048) if len(set(b[i:i+2048]))>8]
                matches=0
                for span in spans:
                    if any(span in raw for raw in source_bytes):
                        matches+=1;break
                rec["checked_nonconstant_2048byte_spans"]=len(spans);rec["exact_source_match"]=bool(matches)
                if not matches:
                    (folder/(stem+".pcm")).write_bytes(b);wav_out(folder/(stem+".wav"),b);rec["file"]=str((folder/(stem+".wav")).relative_to(out))
                else:rec["withheld"]="Long exact source span"
                metrics["samples"].append(rec)
            save()
        print("Checkpoint",step,"samples saved",flush=True)
def self_test():
    torch.set_num_threads(1);torch.manual_seed(42)
    b=bytes((128+int(45*math.sin(2*math.pi*i/80))) for i in range(2048))
    with tempfile.TemporaryDirectory() as td:
        p=Path(td)/"test.wav";wav_out(p,b);assert decode(p.read_bytes(),".wav")==b
    d=torch.tensor(list(b),dtype=torch.uint8);clips=[({},d)]
    x,y=make_batch(clips,random.Random(1),2);m=Model();z,_=m(x);assert z.shape==(2,CTX,256)
    loss=nn.functional.cross_entropy(z.flatten(0,1),y.flatten());loss.backward()
    a=sample_batch(m,[BOS],[(.9,101),(.9,202)],32);assert len(a)==2 and len(a[0])==32
    print("SELF TEST OK",flush=True)
if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--self-test",action="store_true");p.add_argument("--census");p.add_argument("--mode",choices=["all","split"]);p.add_argument("--out",type=Path,default=Path("audio-results"));p.add_argument("--cache",type=Path,default=Path("audio-cache"));p.add_argument("--steps",type=int,default=3000);a=p.parse_args()
    torch.set_num_threads(min(2,os.cpu_count() or 1))
    if a.self_test:self_test()
    else:
        a.out.mkdir(parents=True,exist_ok=False)
        rows=collect(a.census,a.cache,a.out)
        train(rows,a.cache,a.out,a.mode,a.steps)
