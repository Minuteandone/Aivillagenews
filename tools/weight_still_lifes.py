#!/usr/bin/env python3
"""Reconstruct one tiny language model's weights, never deserialize generated code."""
import json, math, random, shutil
from pathlib import Path
import numpy as np
import torch
from torch import nn
from safetensors.torch import save_file

torch.set_num_threads(2)
torch.manual_seed(42)
random.seed(42)
OUT=Path("weight-still-life-results")
OUT.mkdir(exist_ok=True)
FACTS={
    "star says ":"hello.",
    "crayon says ":"hi.",
    "slusk says ":"beep.",
    "algow says ":"boop.",
    "star likes ":"cake.",
    "crayon likes ":"art.",
    "slusk likes ":"rain.",
    "algow likes ":"music.",
}
LINES=[k+v+"\n" for k,v in FACTS.items()]
CHARS=sorted(set("".join(LINES)))
VOCAB=len(CHARS)
IDX={c:i for i,c in enumerate(CHARS)}
def tokens(s):return torch.tensor([IDX[c] for c in s],dtype=torch.long)
def corpus(seed,n):
    rng=random.Random(seed)
    return tokens("".join(rng.choice(LINES) for _ in range(n)))
TRAIN=corpus(101,1200)
TEST=corpus(202,240)
class TinyLM(nn.Module):
    def __init__(self):
        super().__init__()
        self.emb=nn.Embedding(VOCAB,8)
        self.rnn=nn.GRU(8,12,batch_first=True)
        self.head=nn.Linear(12,VOCAB)
    def forward(self,x,h=None):
        z,h=self.rnn(self.emb(x),h)
        return self.head(z),h

@torch.no_grad()
def continuation(model,prompt,temperature=0,seed=123,limit=48):
    model.eval()
    g=torch.Generator().manual_seed(seed)
    z,h=model(tokens(prompt)[None,:])
    ans=""
    for _ in range(limit):
        logits=z[0,-1]
        i=int(logits.argmax()) if temperature==0 else int(torch.multinomial((logits/temperature).softmax(0),1,generator=g))
        ans+=CHARS[i]
        if CHARS[i]=="\n":break
        z,h=model(torch.tensor([[i]]),h)
    return ans

@torch.no_grad()
def evaluate(model):
    model.eval()
    loss=0.;hits=0;n=0;h=None
    for i in range(0,len(TEST)-1,256):
        x=TEST[i:i+256]
        y=TEST[i+1:i+257]
        x=x[:len(y)]
        z,h=model(x[None,:],h)
        z=z[0]
        loss+=nn.functional.cross_entropy(z,y,reduction="sum").item()
        hits+=int((z.argmax(-1)==y).sum());n+=len(y)
    results={k:{"expected":v,"greedy":continuation(model,k),"sampled_t08":continuation(model,k,.8,seed=123+i)} for i,(k,v) in enumerate(FACTS.items())}
    return {"bits_per_character":loss/n/math.log(2),"next_character_accuracy":hits/n,
            "exact_fact_completions":sum(r["greedy"].rstrip("\n")==r["expected"] for r in results.values()),"fact_count":len(FACTS),"prompts":results}

def train_target():
    model=TinyLM();opt=torch.optim.AdamW(model.parameters(),lr=.012)
    g=torch.Generator().manual_seed(321)
    for step in range(1,1001):
        starts=torch.randint(0,len(TRAIN)-49,(32,),generator=g)
        d=TRAIN[starts[:,None]+torch.arange(49)]
        z,_=model(d[:,:-1]);loss=nn.functional.cross_entropy(z.flatten(0,1),d[:,1:].flatten())
        opt.zero_grad();loss.backward();nn.utils.clip_grad_norm_(model.parameters(),1.);opt.step()
        if step%250==0: print("Target step",step,"loss",round(loss.item(),4),flush=True)
    return model

def save_model(path,state):
    save_file({k:v.detach().cpu().contiguous() for k,v in state.items()},str(path))
def flat_state(state):
    return torch.cat([v.detach().reshape(-1).float() for v in state.values()])
def state_from_flat(flat,layout):
    return {r["name"]:flat[r["offset"]:r["offset"]+r["count"]].reshape(r["shape"]).clone() for r in layout}
def raw_bytes(flat):
    return flat.detach().cpu().numpy().astype("<f4",copy=False).tobytes()

class RawReconstructor(nn.Module):
    def __init__(self):
        super().__init__()
        self.emb=nn.Embedding(257,16)
        self.gru=nn.GRU(16,32,batch_first=True)
        self.head=nn.Linear(32,256)
    def forward(self,x,h=None):
        z,h=self.gru(self.emb(x),h)
        return self.head(z),h

@torch.no_grad()
def byte_sample(model,n,temperature,seed):
    model.eval();h=None;x=torch.tensor([[256]])
    g=torch.Generator().manual_seed(seed);res=bytearray()
    for _ in range(n):
        z,h=model(x,h);z=z[0,-1]
        i=int(z.argmax()) if temperature==0 else int(torch.multinomial((z/temperature).softmax(0),1,generator=g))
        res.append(i);x=torch.tensor([[i]])
    return bytes(res)

@torch.no_grad()
def raw_eval(model,sequence):
    h=None;loss=0.;n=0;correct=0
    model.eval()
    for i in range(0,len(sequence)-1,128):
        s=sequence[i:i+129]
        z,h=model(s[:-1][None,:],h);z=z[0];y=s[1:]
        loss+=nn.functional.cross_entropy(z,y,reduction="sum").item();correct+=int((z.argmax(-1)==y).sum());n+=len(y)
    return {"teacher_forced_bits_per_byte":loss/n/math.log(2),"teacher_forced_accuracy":correct/n}

class NumericReconstructor(nn.Module):
    def __init__(self,d):
        super().__init__()
        self.net=nn.Sequential(nn.Linear(d,128),nn.Tanh(),nn.Linear(128,128),nn.Tanh(),nn.Linear(128,1))
    def forward(self,x):return self.net(x).squeeze(-1)

def numeric_features(layout,n):
    # Coordinate-to-weight memory: global and local positions, tensor identity,
    # and fixed Fourier features. No original weights are part of the input.
    p=torch.arange(n).float()
    global_pos=(p+.5)/n
    local=torch.empty(n);ids=torch.empty(n,dtype=torch.long)
    for i,r in enumerate(layout):
        a=r["offset"];b=a+r["count"]
        local[a:b]=(torch.arange(r["count"])+.5)/r["count"];ids[a:b]=i
    freqs=torch.cat([torch.arange(1,33).float(),2.**torch.arange(6,11).float()])
    ang=2*math.pi*global_pos[:,None]*freqs[None,:]
    return torch.cat([global_pos[:,None],local[:,None],nn.functional.one_hot(ids,len(layout)).float(),ang.sin(),ang.cos()],dim=1)

def main():
    target=train_target()
    state=target.state_dict()
    original=flat_state(state)
    layout=[];offset=0
    for name,t in state.items():
        layout.append({"name":name,"shape":list(t.shape),"offset":offset,"count":t.numel()})
        offset+=t.numel()
    raw=raw_bytes(original);(OUT/"original.weights.bin").write_bytes(raw)
    save_model(OUT/"original.safetensors",state)
    (OUT/"layout.json").write_text(json.dumps({"dtype":"little-endian float32","tensors":layout,"vocabulary":CHARS,"architecture":"embedding 8, GRU 12, linear output"},indent=2))
    (OUT/"toy_corpus.txt").write_text("".join(LINES))
    report={"target_parameters":len(original),"weight_payload_bytes":len(raw),"target":evaluate(target),
            "raw_context":"one complete weight stream, recurrent state carried across 128-byte chunks; gradients truncated at boundaries",
            "numeric_context":"full-file coordinate regression; all scalar positions included in each optimization step",
            "numeric_side_information":"fixed architecture, tensor shapes, order, and original per-tensor RMS scales",
            "raw_side_information":"exact output byte count, float32 layout and target architecture; no target byte prefix",
            "evaluation":"synthetic same-fact text with unseen line order; exact greedy completion and sampled continuations",
            "raw":[],"numeric":[],"controls":[]}
    def write(): (OUT/"report.json").write_text(json.dumps(report,indent=2,allow_nan=False))
    print("TARGET",json.dumps(report["target"]),flush=True);write()
    def examine(label,flat,folder):
        finite=torch.isfinite(flat)
        rec={"label":label,"finite_fraction":float(finite.float().mean()),"weight_count":len(flat)}
        # Reject nonfinite or absurd float magnitudes; do not silently repair raw bytes.
        if not bool(finite.all()) or float(flat.abs().max())>100:
            rec["loadable_under_guard"]=False
            rec["reason"]="nonfinite or |weight| > 100 safety/stability guard"
            return rec
        rec["loadable_under_guard"]=True
        rec["weight_rmse"]=float(((flat-original)**2).mean().sqrt())
        rec["weight_cosine"]=float(nn.functional.cosine_similarity(flat,original,dim=0))
        s=state_from_flat(flat,layout);model=TinyLM();model.load_state_dict(s)
        save_model(folder/(label+".safetensors"),s)
        rec["behavior"]=evaluate(model)
        return rec
    raw_dir=OUT/"raw";raw_dir.mkdir()
    seq=torch.tensor([256]+list(raw),dtype=torch.long)
    rm=RawReconstructor();ropt=torch.optim.AdamW(rm.parameters(),lr=.003)
    report["raw_reconstructor_parameters"]=sum(p.numel() for p in rm.parameters())
    for epoch in range(1,26):
        rm.train();h=None
        for i in range(0,len(seq)-1,128):
            s=seq[i:i+129]
            z,h=rm(s[:-1][None,:],h)
            loss=nn.functional.cross_entropy(z[0],s[1:])
            ropt.zero_grad();loss.backward();nn.utils.clip_grad_norm_(rm.parameters(),1.);ropt.step();h=h.detach()
        if epoch in (1,3,10,25):
            ev=raw_eval(rm,seq)
            for mode,temp in (("greedy",0),("sampled",.8)):
                label=f"pass-{epoch:02d}-{mode}"
                gen=byte_sample(rm,len(raw),temp,seed=42+epoch)
                (raw_dir/(label+".weights.bin")).write_bytes(gen)
                flat=torch.from_numpy(np.frombuffer(gen,dtype="<f4").copy())
                rec=examine(label,flat,raw_dir)
                rec.update(pass_number=epoch,temperature=temp,exact_byte_fraction=sum(a==b for a,b in zip(raw,gen))/len(raw),**ev)
                report["raw"].append(rec)
                print("RAW",json.dumps(rec),flush=True)
            save_model(raw_dir/f"reconstructor-{epoch:02d}.safetensors",rm.state_dict());write()
    num_dir=OUT/"numeric";num_dir.mkdir()
    control_dir=OUT/"controls";control_dir.mkdir()
    features=numeric_features(layout,len(original))
    scales=torch.empty_like(original)
    for r in layout:
        a=r["offset"];b=a+r["count"]
        scales[a:b]=original[a:b].square().mean().sqrt().clamp_min(1e-6)
        r["rms_scale"]=float(scales[a])
    (OUT/"numeric-scales.json").write_text(json.dumps(layout,indent=2))
    target_norm=original/scales
    nm=NumericReconstructor(features.shape[1]);nopt=torch.optim.AdamW(nm.parameters(),lr=.004)
    report["numeric_reconstructor_parameters"]=sum(p.numel() for p in nm.parameters())
    for step in range(1,1001):
        pred=nm(features);loss=(pred-target_norm).square().mean()
        nopt.zero_grad();loss.backward();nopt.step()
        if step in (25,50,100,250,500,1000):
            with torch.no_grad(): reconstructed=nm(features).detach()*scales
            label=f"step-{step:04d}"
            rec=examine(label,reconstructed,num_dir);rec["step"]=step
            rec["exact_byte_fraction"]=sum(a==b for a,b in zip(raw,raw_bytes(reconstructed)))/len(raw)
            report["numeric"].append(rec)
            save_model(num_dir/(label+"-reconstructor.safetensors"),nm.state_dict())
            (num_dir/(label+".weights.bin")).write_bytes(raw_bytes(reconstructed))
            # Random noise control with identical per-tensor L2 reconstruction error.
            g=torch.Generator().manual_seed(10000+step)
            control=original.clone()
            for r in layout:
                a=r["offset"];b=a+r["count"]
                error=(reconstructed[a:b]-original[a:b]).norm()
                noise=torch.randn(b-a,generator=g);noise*=error/noise.norm().clamp_min(1e-12)
                control[a:b]+=noise
            c=examine(label+"-matched-noise",control,control_dir);c["step"]=step
            report["controls"].append(c)
            print("NUMERIC",json.dumps(rec),flush=True);print("CONTROL",json.dumps(c),flush=True);write()
    shutil.copy(__file__,OUT/"weight_still_lifes.py")
    print("COMPLETE",json.dumps(report),flush=True)
if __name__=="__main__":main()
