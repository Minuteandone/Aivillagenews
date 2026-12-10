#!/usr/bin/env python3
"""GPT-2 Small coordinate Still Life: learned weights only, no text training."""
import argparse, hashlib, json, math, os, random, re, shutil
from pathlib import Path
import torch
from torch import nn
from safetensors.torch import save_file, load_file
from huggingface_hub import snapshot_download
from transformers import AutoModelForCausalLM, AutoTokenizer
REPO="openai-community/gpt2"
REV="607a30d783dfa663caf39e06633721c8d4cfcd7e"
BLOCK=128
STEPS=6000
BATCH=512
CHECKPOINTS=(0,100,500,1500,3000,6000)
PROMPTS=["Once upon a time, a small frog","The capital of France is","A musical instrument made of glass","The little village by the river","One plus one equals","The colors of the rainbow are","A robot decided to make a painting","The sun rises in the"]
EVAL=["A frog sat on a leaf near the pond. The water was quiet and clear.","The capital of France is Paris. The capital of Italy is Rome.","A piano has keys that produce musical notes.","The sun rises in the east and sets in the west.","Two plus two equals four. Three plus three equals six.","A small robot built a colorful house from wooden blocks.","In spring, the flowers bloom and the birds sing.","The village library has shelves filled with books."]
def dump(p,x):p.write_text(json.dumps(x,indent=2,allow_nan=False),encoding="utf8")
def finite(x):return float(x) if math.isfinite(float(x)) else None
class Coord(nn.Module):
    def __init__(self,n):
        super().__init__()
        self.identity=nn.Embedding(n,24)
        self.register_buffer("freq",2.**torch.arange(10,dtype=torch.float32))
        self.net=nn.Sequential(nn.Linear(24+3+60,192),nn.GELU(),nn.Linear(192,192),nn.GELU(),nn.Linear(192,BLOCK))
    def forward(self,ids,c):
        a=2*math.pi*c[:,:,None]*self.freq
        return self.net(torch.cat([self.identity(ids),c,a.sin().flatten(1),a.cos().flatten(1)],1))
def features(spec,j):
    p=j*BLOCK
    width=spec["shape"][-1]
    return torch.stack(((p.float()+.5)/spec["count"],(p//width).float()/max(1,math.ceil(spec["count"]/width)),(p%width).float()/width),1)
def build_batch(specs,original,rng):
    # Half scalar-volume weighted, half tensor-balanced so tiny norm/bias tensors are seen.
    weights=[s["blocks"] for s in specs]
    picked=rng.choices(range(len(specs)),weights=weights,k=BATCH//2)+rng.choices(range(len(specs)),k=BATCH-BATCH//2)
    group={}
    for i in picked:group.setdefault(i,[]).append(rng.randrange(specs[i]["blocks"]))
    ids=[];coords=[];ys=[];masks=[]
    for i,js in group.items():
        s=specs[i];j=torch.tensor(js);p=j[:,None]*BLOCK+torch.arange(BLOCK)[None,:]
        mask=p<s["count"]
        y=original[i].flatten()[p.clamp(max=s["count"]-1)]
        ids.append(torch.full((len(js),),i));coords.append(features(s,j));ys.append((y-s["mean"])/s["scale"]);masks.append(mask)
    return torch.cat(ids),torch.cat(coords),torch.cat(ys),torch.cat(masks)
@torch.inference_mode()
def reconstruct(net,specs):
    net.eval();out=[]
    for i,s in enumerate(specs):
        flat=torch.empty(s["count"])
        for start in range(0,s["blocks"],4096):
            j=torch.arange(start,min(s["blocks"],start+4096))
            v=(net(torch.full_like(j,i),features(s,j))*s["scale"]+s["mean"]).flatten()
            a=start*BLOCK;b=min(s["count"],a+v.numel());flat[a:b]=v[:b-a]
        assert torch.isfinite(flat).all(),s["name"]
        out.append(flat.reshape(s["shape"]))
    return out
@torch.inference_mode()
def measure(original,generated,specs):
    rows=[];sq=xx=yy=dot=base=0.;n=0
    for a,b,s in zip(original,generated,specs):
        a=a.flatten();b=b.flatten()
        d=float((a-b).square().sum(dtype=torch.float64))
        aa=float(a.square().sum(dtype=torch.float64));bb=float(b.square().sum(dtype=torch.float64));ab=float((a*b).sum(dtype=torch.float64))
        baseline=float((a-s["mean"]).square().sum(dtype=torch.float64))
        rows.append(dict(name=s["name"],count=s["count"],rmse=math.sqrt(d/s["count"]),cosine=ab/max(1e-30,math.sqrt(aa*bb)),mean_baseline_rmse=math.sqrt(baseline/s["count"]),normalized_mse=d/max(1e-30,s["count"]*s["scale"]**2)))
        sq+=d;xx+=aa;yy+=bb;dot+=ab;base+=baseline;n+=a.numel()
    return dict(rmse=math.sqrt(sq/n),cosine=dot/max(1e-30,math.sqrt(xx*yy)),r2_vs_tensor_mean=1-sq/max(1e-30,base),tensor_metrics=rows)
@torch.inference_mode()
def install(params,weights):
    for p,w in zip(params,weights):p.copy_(w)
@torch.inference_mode()
def logits_for(model,inputs):
    return [model(x,use_cache=False).logits[0,:-1].float().cpu() for x in inputs]
@torch.inference_mode()
def behavior(model,tok,inputs,ref,sample=True):
    results=logits_for(model,inputs);n=hits=match=0;kl=loss=0.
    for z,r,x in zip(results,ref,inputs):
        y=x[0,1:];n+=len(y)
        loss+=float(nn.functional.cross_entropy(z,y,reduction="sum"))
        hits+=int((z.argmax(-1)==y).sum());match+=int((z.argmax(-1)==r.argmax(-1)).sum())
        kl+=float((r.softmax(-1)*(r.log_softmax(-1)-z.log_softmax(-1))).sum())
    rec=dict(eval_tokens=n,next_token_accuracy=hits/n,top1_agreement=match/n,mean_kl=finite(max(0.,kl/n)),nll=finite(loss/n),perplexity=finite(math.exp(min(700,loss/n))),samples=[])
    if sample:
        for pi,p in enumerate(PROMPTS):
            for temp in (0.,.8,1.):
                ids=tok(p,return_tensors="pt").input_ids
                torch.manual_seed(1234+pi)
                kwargs=dict(max_new_tokens=32,pad_token_id=tok.eos_token_id,do_sample=temp!=0)
                if temp:kwargs.update(temperature=temp,top_k=50)
                z=model.generate(ids,**kwargs)[0,ids.shape[1]:]
                rec["samples"].append(dict(prompt=p,temperature=temp,seed=1234+pi,token_ids=z.tolist(),text=tok.decode(z,skip_special_tokens=False)))
    return rec
@torch.inference_mode()
def noise_control(original,pred,specs,seed):
    g=torch.Generator().manual_seed(seed);out=[]
    for a,b in zip(original,pred):
        err=(a-b).square().mean().sqrt()
        z=torch.randn(a.shape,generator=g);z*=err/z.square().mean().sqrt().clamp_min(1e-20)
        out.append(a+z)
    return out
def self_test():
    torch.manual_seed(42)
    w=[torch.randn(3,137),torch.randn(7)]
    s=[dict(name=str(i),shape=list(a.shape),count=a.numel(),blocks=math.ceil(a.numel()/BLOCK),mean=float(a.mean()),scale=float(a.std(unbiased=False).clamp_min(1e-6))) for i,a in enumerate(w)]
    m=Coord(len(w));i,c,y,mask=build_batch(s,w,random.Random(1))
    loss=((m(i,c)-y).square()*mask).sum()/mask.sum();loss.backward()
    p=reconstruct(m,s);assert all(a.shape==b.shape for a,b in zip(w,p))
    n=noise_control(w,p,s,12)
    for a,b,d in zip(w,p,n):assert torch.allclose((a-b).square().mean(),(a-d).square().mean(),rtol=1e-5,atol=1e-7)
    print("SELF TEST OK",flush=True)
def main():
    ap=argparse.ArgumentParser();ap.add_argument("--self-test",action="store_true");ap.add_argument("--out",type=Path,default=Path("gpt2-still-life-results"));ap.add_argument("--steps",type=int,default=STEPS);a=ap.parse_args()
    torch.set_num_threads(min(4,os.cpu_count() or 1));torch.manual_seed(42)
    if a.self_test:return self_test()
    out=a.out;out.mkdir(parents=True,exist_ok=False)
    path=Path(snapshot_download(REPO,revision=REV,allow_patterns=["model.safetensors","config.json","generation_config.json","tokenizer.json","tokenizer_config.json","vocab.json","merges.txt","README.md"]))
    source=path/"model.safetensors"
    sha=hashlib.file_digest(source.open("rb"),"sha256").hexdigest()
    model=AutoModelForCausalLM.from_pretrained(str(path),use_safetensors=True,local_files_only=True,trust_remote_code=False).float().eval()
    tok=AutoTokenizer.from_pretrained(str(path),local_files_only=True,trust_remote_code=False)
    named=list(model.named_parameters());params=[p for _,p in named]
    original=[p.detach().clone() for p in params];specs=[]
    for (name,_),w in zip(named,original):
        assert torch.isfinite(w).all()
        specs.append(dict(name=name,shape=list(w.shape),count=w.numel(),blocks=math.ceil(w.numel()/BLOCK),mean=float(w.mean()),scale=float(w.std(unbiased=False).clamp_min(1e-6))))
    total=sum(s["count"] for s in specs)
    assert model.config.n_layer==12 and total==124439808,(model.config.n_layer,total)
    assert model.get_input_embeddings().weight.data_ptr()==model.get_output_embeddings().weight.data_ptr(),"Expected tied token embeddings"
    dump(out/"layout.json",dict(source=REPO,revision=REV,sha256=sha,block=BLOCK,tensors=specs))
    shutil.copyfile(__file__,out/"gpt2_coordinate.py")
    tok.save_pretrained(out/"tokenizer");model.config.save_pretrained(out/"tokenizer")
    if (path/"README.md").exists():shutil.copyfile(path/"README.md",out/"SOURCE-MODEL-CARD.md")
    inputs=[tok(t,return_tensors="pt").input_ids for t in EVAL];ref=logits_for(model,inputs)
    net=Coord(len(specs));opt=torch.optim.AdamW(net.parameters(),lr=.002);rng=random.Random(42)
    report=dict(source=REPO,revision=REV,source_sha256=sha,target_parameters=total,reconstructor_parameters=sum(p.numel() for p in net.parameters()),block=BLOCK,batch=BATCH,steps=a.steps,training="weight regression only; per-tensor mean and std supplied as side information; coordinates and tensor IDs only; no original model logits or text in optimization",evaluation="small fixed original-written benign sentences, diagnostic not general benchmark",original=behavior(model,tok,inputs,ref),checkpoints=[],controls=[],partial_replacements=[])
    def save():dump(out/"report.json",report)
    save();print("ORIGINAL",json.dumps({k:v for k,v in report["original"].items() if k!="samples"}),flush=True)
    for step in range(a.steps+1):
        if step:
            net.train();i,c,y,m=build_batch(specs,original,rng)
            loss=((net(i,c)-y).square()*m).sum()/m.sum()
            opt.zero_grad(set_to_none=True);loss.backward();nn.utils.clip_grad_norm_(net.parameters(),1.);opt.step()
            if step%100==0:print(f"STEP {step}/{a.steps} loss {loss.item():.6f}",flush=True)
        if step not in CHECKPOINTS and step!=a.steps:continue
        folder=out/f"step-{step:05d}";folder.mkdir()
        save_file({k:v.detach().contiguous() for k,v in net.state_dict().items()},str(folder/"reconstructor.safetensors"))
        pred=reconstruct(net,specs)
        metrics=measure(original,pred,specs);install(params,pred);ev=behavior(model,tok,inputs,ref)
        row=dict(step=step,**metrics,behavior=ev);report["checkpoints"].append(row);save()
        print("CHECKPOINT",step,json.dumps({k:v for k,v in row.items() if k not in ("tensor_metrics","behavior")}),"TOP1",ev["top1_agreement"],flush=True)
        if step==a.steps:
            model.save_pretrained(out/"final-gpt2",safe_serialization=True);tok.save_pretrained(out/"final-gpt2")
            # Reconstructed whole model above: no original trainable parameters are retained.
            control=noise_control(original,pred,specs,10000+step)
            install(params,control);report["controls"].append(dict(label="matched_tensor_rmse_noise",**measure(original,control,specs),behavior=behavior(model,tok,inputs,ref)));del control;save()
            means=[torch.full_like(w,s["mean"]) for w,s in zip(original,specs)]
            install(params,means);report["controls"].append(dict(label="tensor_mean_only",**measure(original,means,specs),behavior=behavior(model,tok,inputs,ref)));del means;save()
            for label,match in [("embeddings",lambda n:n.startswith(("transformer.wte.","transformer.wpe."))),("first_block",lambda n:n.startswith("transformer.h.0.")),("middle_block",lambda n:n.startswith("transformer.h.6.")),("last_block",lambda n:n.startswith("transformer.h.11.")),("attention_all",lambda n:".attn." in n),("mlp_all",lambda n:".mlp." in n),("normalizations",lambda n:".ln_" in n)]:
                mask=[match(s["name"]) for s in specs]
                assert any(mask),label
                install(params,[b if m else a for a,b,m in zip(original,pred,mask)])
                report["partial_replacements"].append(dict(label=label,replaced_parameters=sum(s["count"] for s,m in zip(specs,mask) if m),behavior=behavior(model,tok,inputs,ref)));save()
            print("FINAL CONTROLS COMPLETE",flush=True)
        del pred
if __name__=="__main__":main()
