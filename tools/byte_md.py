#!/usr/bin/env python3
"""Byte-level Markdown model. No BPE, character tokenizer, or pretrained weights."""
import base64, collections, hashlib, json, math, os, random, shutil, sys
from pathlib import Path
from deep_repo_facts import get
import torch
from torch import nn

OUT=Path("byte-md-results"); OUT.mkdir(exist_ok=True)
BOS,EOS,V=256,257,258
SEED=42
random.seed(SEED);torch.manual_seed(SEED);torch.set_num_threads(min(4,os.cpu_count() or 2))
T=128; BATCH=16; STEPS=1500
class Model(nn.Module):
    def __init__(self):
        super().__init__()
        self.emb=nn.Embedding(V,96)
        self.gru=nn.GRU(96,192,num_layers=2,batch_first=True)
        self.head=nn.Linear(192,V)
    def forward(self,x,h=None):
        y,h=self.gru(self.emb(x),h)
        return self.head(y),h

def collect(source):
    rows=[json.loads(l) for l in Path(source).read_text().splitlines() if l.strip()]
    queues=[]
    for p in rows:
        if p["path"]=="onair-qo100-ssb-bw" or not p.get("default_branch"): continue
        fs=[f for f in p.get("files",[]) if f["path"].lower().endswith(".md") and not any(s.startswith(".") for s in f["path"].split("/"))]
        if not fs:continue
        random.shuffle(fs);queues.append((p,fs))
    random.shuffle(queues)
    seen=set();docs=[];errors=[];attempts=0
    for depth in range(20):
        for p,fs in queues:
            if depth>=len(fs):continue
            f=fs[depth]
            if f["id"] in seen:continue
            seen.add(f["id"]);attempts+=1
            try:
                obj,_=get(f"/projects/{p['id']}/repository/blobs/{f['id']}")
                if obj.get("size",0)>131072:continue
                raw=base64.b64decode(obj["content"],validate=False)
                if not 160<=len(raw)<=131072 or b"\x00" in raw:continue
                raw.decode("utf-8",errors="strict")
                docs.append((p["path_with_namespace"],f["path"],f["id"],raw))
            except Exception as e:errors.append({"project":p["path_with_namespace"],"path":f["path"],"error":str(e)})
            if attempts%50==0:print(f"Fetched {attempts} candidates, accepted {len(docs)}",flush=True)
            if len(docs)>=500 or attempts>=700:break
        if len(docs)>=500 or attempts>=700:break
    (OUT/"collection-errors.json").write_text(json.dumps(errors,indent=2))
    if len(docs)<20:raise RuntimeError("Too little data")
    return docs

def make_batch(data):
    # Sample real within-file windows, plus explicit starts/ends so the model sees boundaries.
    a=[]
    for _ in range(BATCH):
        d=random.choice(data)
        r=random.random()
        i=0 if r<.1 else len(d)-T-1 if r<.2 else random.randint(0,len(d)-T-1)
        a.append(d[i:i+T+1])
    a=torch.tensor(a,dtype=torch.long)
    return a[:,:-1],a[:,1:]

@torch.no_grad()
def evaluate(model,data):
    model.eval();loss=0.;correct=0;n=0
    for d in data:
        h=None
        for i in range(0,len(d)-1,512):
            x=torch.tensor(d[i:min(i+512,len(d)-1)])[None,:]
            y=torch.tensor(d[i+1:i+1+x.shape[1]])
            logits,h=model(x,h); logits=logits[0]
            loss+=nn.functional.cross_entropy(logits,y,reduction="sum").item()
            correct+=(logits.argmax(-1)==y).sum().item();n+=len(y)
    return {"bits_per_symbol":loss/n/math.log(2),"accuracy":correct/n,"symbols":n}

@torch.no_grad()
def generate(model,prefix,temperature,limit=2048):
    model.eval();out=bytearray(prefix);x=torch.tensor([[BOS]+list(prefix)])
    logits,h=model(x);ended=False
    for _ in range(limit):
        z=logits[0,-1].clone()/temperature;z[BOS]=-torch.inf
        b=torch.multinomial(z.softmax(-1),1).item()
        if b==EOS:ended=True;break
        out.append(b);logits,h=model(torch.tensor([[b]]),h)
    return bytes(out),ended

def main():
    docs=collect(sys.argv[1])
    projects=sorted(set(p for p,_,_,_ in docs));random.shuffle(projects)
    hold=set(projects[:max(1,len(projects)//10)])
    tr=[x for x in docs if x[0] not in hold];va=[x for x in docs if x[0] in hold]
    train=[[BOS]+list(b)+[EOS] for _,_,_,b in tr]
    val=[[BOS]+list(b)+[EOS] for _,_,_,b in va]
    manifest=[{"project":p,"path":n,"git_blob":blob,"bytes":len(b),"sha256":hashlib.sha256(b).hexdigest(),"split":"validation" if p in hold else "train"} for p,n,blob,b in docs]
    (OUT/"manifest.json").write_text(json.dumps(manifest,indent=2))
    c=collections.Counter(t for d in train for t in d[1:]);den=sum(c.values())+V
    base=-sum(math.log2((c[t]+1)/den) for d in val for t in d[1:])/sum(len(d)-1 for d in val)
    model=Model();optim=torch.optim.AdamW(model.parameters(),lr=.002)
    metrics={"train_documents":len(tr),"validation_documents":len(va),"train_projects":len(projects)-len(hold),"validation_projects":len(hold),"train_bytes":sum(len(x[3]) for x in tr),"validation_bytes":sum(len(x[3]) for x in va),"parameters":sum(x.numel() for x in model.parameters()),"vocabulary":V,"unigram_bits_per_symbol":base,"evaluations":[{"step":0,**evaluate(model,val)}]}
    print(json.dumps(metrics),flush=True)
    for step in range(1,STEPS+1):
        model.train();x,y=make_batch(train);z,_=model(x)
        loss=nn.functional.cross_entropy(z.reshape(-1,V),y.reshape(-1))
        optim.zero_grad(set_to_none=True);loss.backward();nn.utils.clip_grad_norm_(model.parameters(),1.0);optim.step()
        if step%100==0:print(f"step {step}/{STEPS} loss {loss.item():.4f}",flush=True)
        if step%500==0 or step==STEPS:
            metrics["evaluations"].append({"step":step,**evaluate(model,val)})
            torch.save({"state_dict":model.state_dict(),"step":step,"vocab":V},OUT/"model.pt")
            (OUT/"metrics.json").write_text(json.dumps(metrics,indent=2))
    samples=[]
    for idx,(prefix,temp) in enumerate([(b"",.65),(b"",.9),(b"# ",.65),(b"# Village",.8),(b"## Project status\n",.8),(b"- ",.8)]):
        raw,ended=generate(model,prefix,temp)
        name=f"sample-{idx}.md";(OUT/name).write_bytes(raw)
        try:raw.decode("utf-8");valid=True
        except UnicodeDecodeError:valid=False
        # Exact 64-byte spans in corpus are a rough memorization indicator, not proof of originality.
        spans=[raw[i:i+64] for i in range(len(prefix),len(raw)-63,64)]
        matches=sum(any(s in d[3] for d in tr) for s in spans)
        samples.append({"file":name,"prefix":prefix.decode(),"temperature":temp,"bytes":len(raw),"valid_utf8":valid,"ended_with_eos":ended,"exact_train_64byte_spans":matches,"checked_spans":len(spans)})
    metrics["samples"]=samples
    (OUT/"metrics.json").write_text(json.dumps(metrics,indent=2))
    shutil.copy(__file__,OUT/"byte_md.py")
    print(json.dumps(metrics,indent=2),flush=True)
if __name__=="__main__":main()
