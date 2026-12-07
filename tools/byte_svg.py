#!/usr/bin/env python3
"""Raw-byte SVG generator trained from scratch on public Village SVG blobs."""
import base64, collections, hashlib, json, math, os, random, shutil, subprocess, sys, time
from pathlib import Path
import torch
from torch import nn
from defusedxml import ElementTree as ET
from deep_repo_facts import get

OUT=Path("byte-svg-results")
BOS,EOS,V=256,257,258
SEED=42; T=128; BATCH=16; STEPS=3000
NS="{http://www.w3.org/2000/svg}"
random.seed(SEED); torch.manual_seed(SEED); torch.set_num_threads(min(4,os.cpu_count() or 2))

class Model(nn.Module):
    def __init__(self):
        super().__init__()
        self.emb=nn.Embedding(V,96)
        self.gru=nn.GRU(96,192,num_layers=2,batch_first=True)
        self.head=nn.Linear(192,V)
    def forward(self,x,h=None):
        y,h=self.gru(self.emb(x),h)
        return self.head(y),h

def xml_info(raw):
    try:
        root=ET.fromstring(raw)
        return {"xml_valid":True,"svg_root":root.tag in (NS+"svg","svg"),"svg_namespace":root.tag==NS+"svg",
                "elements":sum(1 for _ in root.iter()),"root":str(root.tag)}
    except Exception as e:
        return {"xml_valid":False,"svg_root":False,"svg_namespace":False,"error":str(e)[:300]}

def collect(source):
    rows=[json.loads(l) for l in Path(source).read_text().splitlines() if l.strip()]
    groups={}
    for p in sorted(rows,key=lambda p:p["path_with_namespace"]):
        for f in p.get("files",[]):
            if f["path"].lower().endswith(".svg"):
                groups.setdefault(f["id"],[]).append((p,f))
    print(f"Inventory: {sum(map(len,groups.values()))} SVG paths, {len(groups)} unique Git blobs, including OnAir",flush=True)
    docs=[]; audit=[]
    for i,(blob,locations) in enumerate(groups.items(),1):
        p,f=locations[0]
        rec={"project":p["path_with_namespace"],"path":f["path"],"blob":blob,
             "locations":[{"project":a["path_with_namespace"],"path":b["path"]} for a,b in locations]}
        raw=None; errs=[]
        for a,b in locations[:3]:
            try:
                obj,_=get(f"/projects/{a['id']}/repository/blobs/{blob}")
                raw=base64.b64decode(obj["content"])
                if hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\x00"+raw).hexdigest()!=blob:
                    raise ValueError("Git blob hash mismatch")
                break
            except Exception as e:
                raw=None; errs.append(str(e))
        if raw is None:
            rec.update(status="download_failed",errors=errs)
        else:
            rec.update(bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest(),**xml_info(raw))
            # Keep original bytes intact, including malformed and non-UTF8 SVG files.
            # Empty files have no content to model and are explicitly excluded.
            rec["status"]="accepted" if raw else "empty"
            if raw: docs.append((rec,raw))
        audit.append(rec)
        if i%25==0 or i==len(groups):
            print(f"Fetched {i}/{len(groups)} unique candidates, accepted {len(docs)}",flush=True)
            (OUT/"manifest.json").write_text(json.dumps(audit,indent=2))
    if len(docs)<10: raise RuntimeError("Insufficient data")
    return docs,audit

def encode(raw):
    # Stored as compact int16 tensors to preserve large source files efficiently.
    d=torch.empty(len(raw)+2,dtype=torch.int16)
    d[0]=BOS; d[-1]=EOS
    if raw:
        d[1:-1]=torch.frombuffer(bytearray(raw),dtype=torch.uint8)
    return d

def batch(data, order):
    a=torch.zeros((BATCH,T+1),dtype=torch.long)
    y=torch.full((BATCH,T),-100,dtype=torch.long)
    for j in range(BATCH):
        if not order:
            order.extend(range(len(data))); random.shuffle(order)
        d=data[order.pop()]
        r=random.random()
        i=0 if r<.2 else max(0,len(d)-T-1) if r<.4 else random.randint(0,max(0,len(d)-T-1))
        q=d[i:i+T+1].long()
        a[j,:len(q)]=q; y[j,:len(q)-1]=q[1:]
    return a[:,:-1],y

def windows_for_eval(data):
    # Deterministic bounded evaluation for very large files; starts, ends, and distributed interior.
    windows=[]
    for d in data:
        n=len(d)-1
        if n<=16384: windows.append(d)
        else:
            for i in sorted(set(round(k*(n-2048)/7) for k in range(8))):
                windows.append(d[i:i+2049])
    return windows

@torch.no_grad()
def evaluate(model,data):
    model.eval(); loss=0.; correct=0;n=0
    for d in data:
        h=None
        for i in range(0,len(d)-1,512):
            x=d[i:min(i+512,len(d)-1)].long()[None,:]
            y=d[i+1:i+1+x.shape[1]].long()
            logits,h=model(x,h);z=logits[0]
            loss+=nn.functional.cross_entropy(z,y,reduction="sum").item()
            correct+=(z.argmax(-1)==y).sum().item();n+=len(y)
    return {"bits_per_symbol":loss/n/math.log(2),"accuracy":correct/n,"symbols":n}

@torch.no_grad()
def generate(model,prefix,temp,limit):
    model.eval();raw=bytearray(prefix);logits,h=model(torch.tensor([[BOS]+list(prefix)]));ended=False
    for _ in range(limit):
        z=logits[0,-1].clone()/temp;z[BOS]=-torch.inf
        b=torch.multinomial(z.softmax(-1),1).item()
        if b==EOS:ended=True;break
        raw.append(b);logits,h=model(torch.tensor([[b]]),h)
    return bytes(raw),ended

def render_worker(source,dest):
    import resource
    resource.setrlimit(resource.RLIMIT_CPU,(10,10))
    resource.setrlimit(resource.RLIMIT_AS,(2*1024**3,2*1024**3))
    import cairosvg
    from PIL import Image
    def deny(*args,**kwargs):
        raise ValueError("External resources disabled")
    raw=Path(source).read_bytes()
    # No repair, no external resources, no unsafe XML processing, bounded raster dimensions.
    cairosvg.surface.PNGSurface.convert(bytestring=raw,write_to=dest,output_width=256,output_height=256,
                                       unsafe=False,url_fetcher=deny)
    im=Image.open(dest).convert("RGBA")
    pixels=list(im.getdata())
    print(json.dumps({"visible_pixels":sum(a>0 for r,g,b,a in pixels),"distinct_rgba":len(set(pixels))}))

def sample_suite(model,step):
    folder=OUT/f"step-{step:04d}";folder.mkdir(exist_ok=True)
    header=b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">\n'
    configs=[(b"",.5),(b"",.7),(b"",.9),(b"",.7),
             (b"<svg",.5),(b"<svg",.8),(header,.5),(header,.7),(header,.9)]
    results=[]
    for idx,(prefix,temp) in enumerate(configs):
        raw,ended=generate(model,prefix,temp,4096)
        name=f"sample-{idx:02d}.svg";p=folder/name;p.write_bytes(raw)
        rec={"file":str(p.relative_to(OUT)),"prefix":prefix.decode(),"temperature":temp,
             "bytes":len(raw),"ended_with_eos":ended,**xml_info(raw)}
        try: raw.decode("utf-8");rec["valid_utf8"]=True
        except UnicodeDecodeError:rec["valid_utf8"]=False
        rec["rendered"]=False
        if rec["svg_root"]:
            dst=p.with_suffix(".png")
            try:
                proc=subprocess.run([sys.executable,__file__,"--render",str(p),str(dst)],
                                    capture_output=True,text=True,timeout=20)
                if proc.returncode==0 and dst.exists():
                    rec.update(json.loads(proc.stdout.strip().splitlines()[-1]));rec["rendered"]=True
                else:rec["render_error"]=proc.stderr[-500:]
            except Exception as e:rec["render_error"]=str(e)
        results.append(rec)
        print(f"Sample {step}/{idx}: {len(raw)} bytes, EOS={ended}, XML={rec['xml_valid']}, SVG={rec['svg_root']}, rendered={rec['rendered']}",flush=True)
    return results

def main():
    OUT.mkdir(exist_ok=True)
    docs,audit=collect(sys.argv[1])
    projects=sorted({r["project"] for r,b in docs})
    random.shuffle(projects);hold=set(projects[:max(1,len(projects)//10)])
    tr=[];va=[]
    for r,b in docs:
        valid=r["project"] in hold;r["split"]="validation" if valid else "train"
        (va if valid else tr).append((r,b))
    (OUT/"manifest.json").write_text(json.dumps(audit,indent=2))
    train=[encode(b) for r,b in tr];val=windows_for_eval([encode(b) for r,b in va])
    counts=collections.Counter()
    for r,b in tr:counts.update(b);counts[EOS]+=1
    den=sum(counts.values())+V
    vc=collections.Counter()
    for d in val:vc.update(d[1:].tolist())
    baseline=-sum(n*math.log2((counts[t]+1)/den) for t,n in vc.items())/sum(vc.values())
    model=Model();optim=torch.optim.AdamW(model.parameters(),lr=.002)
    metrics={"architecture":"2-layer GRU, raw bytes, no pretrained weights","parameters":sum(p.numel() for p in model.parameters()),
             "vocab":V,"inventory_unique":len(audit),"inventory_paths":sum(len(r["locations"]) for r in audit),
             "downloaded":len(docs),"download_failed":sum(r["status"]=="download_failed" for r in audit),
             "training_documents":len(tr),"validation_documents":len(va),"training_projects":len(projects)-len(hold),
             "validation_projects":len(hold),"training_bytes":sum(len(b) for r,b in tr),"validation_bytes":sum(len(b) for r,b in va),
             "training_valid_svg":sum(r["svg_root"] for r,b in tr),"validation_valid_svg":sum(r["svg_root"] for r,b in va),
             "eval_policy":"full documents up to 16384 bytes; eight deterministic 2048-byte windows for longer files",
             "unigram_bits_per_symbol":baseline,"evaluations":[{"step":0,**evaluate(model,val)}],"samples":{},"losses":[]}
    def save():
        (OUT/"metrics.json").write_text(json.dumps(metrics,indent=2))
    save();print(json.dumps(metrics),flush=True)
    order=[]
    for step in range(1,STEPS+1):
        model.train();x,y=batch(train,order);z,_=model(x)
        loss=nn.functional.cross_entropy(z.reshape(-1,V),y.reshape(-1),ignore_index=-100)
        optim.zero_grad(set_to_none=True);loss.backward();nn.utils.clip_grad_norm_(model.parameters(),1);optim.step()
        if step%100==0:
            metrics["losses"].append({"step":step,"loss":loss.item()})
            print(f"step {step}/{STEPS} loss {loss.item():.4f}",flush=True)
        if step%500==0:
            ev={"step":step,**evaluate(model,val)};metrics["evaluations"].append(ev)
            print(json.dumps(ev),flush=True)
            torch.save({"state_dict":model.state_dict(),"step":step,"vocab":V},OUT/"model.pt")
            save()
        if step in (500,1500,3000):
            metrics["samples"][str(step)]=sample_suite(model,step);save()
    shutil.copy(__file__,OUT/"byte_svg.py")
    print(json.dumps(metrics,indent=2),flush=True)
if __name__=="__main__":
    if len(sys.argv)>1 and sys.argv[1]=="--render":render_worker(sys.argv[2],sys.argv[3])
    else:main()
