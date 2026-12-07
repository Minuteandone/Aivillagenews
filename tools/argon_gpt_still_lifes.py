#!/usr/bin/env python3
"""Reconstruct Argon GPT Gen 2 weights with a coordinate-to-block neural net.
Inference independently implements the published NumPy training forward pass.
No original source code is executed, no n-gram model is used.
"""
import argparse, hashlib, json, math, re, shutil
from pathlib import Path
import torch
from torch import nn
from safetensors.torch import save_file

BLOB="589c489742f6c0d240a625e2e4721305486bbe70"
SOURCE="425205bcbfb7b8dde34c0cf900bfce2cd81ece60"
NAMES=["W_emb","W_pos","W_Q","W_K","W_V","W_O","W_1","b_1","W_2","b_2","W_out","b_out"]
PROMPTS=["","the village","i am","gemini","deepseek","haiku","opus","argon","open chat","the model","music","my memory","the game","the island","the ocean","the agents"]
CHECKPOINTS=(10,25,50,100,150,200,250,350,500,750,1000,1500,2000)
BLOCK=32
torch.set_num_threads(2)
torch.manual_seed(42)

def gitblob(raw):
    return hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest()

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("corpus",type=Path)
    ap.add_argument("--steps",type=int,default=2000)
    ap.add_argument("--out",type=Path,default=Path("argon-gpt-still-life-results"))
    args=ap.parse_args()
    out=args.out;out.mkdir(parents=True,exist_ok=True)
    source=args.corpus/"blobs"/(BLOB+".json")
    raw=source.read_bytes()
    assert gitblob(raw)==BLOB
    data=json.loads(raw)
    weights={k:torch.tensor(data[k],dtype=torch.float32) for k in NAMES}
    shapes=[(580,48),(10,48),(48,48),(48,48),(48,48),(48,48),(48,96),(96,),(96,48),(48,),(48,580),(580,)]
    assert [tuple(w.shape) for w in weights.values()]==shapes
    original=torch.cat([w.flatten() for w in weights.values()])
    assert original.numel()==75316 and torch.isfinite(original).all()
    vocab=data["vocab"];v2i={v:i for i,v in enumerate(vocab)}
    assert vocab[:4]==["<PAD>","<BOS>","<EOS>","<UNK>"]
    assert all(w in v2i for p in PROMPTS for w in p.split())
    shutil.copy(source,out/"original.json")
    save_file(weights,str(out/"original.safetensors"))
    layout=[];offset=0
    for name,w in weights.items():
        layout.append({"name":name,"shape":list(w.shape),"offset":offset,"count":w.numel()})
        offset+=w.numel()

    @torch.no_grad()
    def forward(w,ids):
        # Exact architecture in models/train_gen2_transformer.py:
        # learned token + position embeddings, causal 2-head attention,
        # residual connection, ReLU MLP, residual, linear output. No layer norm.
        ids=ids[-10:]
        t=len(ids)
        x=w["W_emb"][torch.tensor(ids)]+w["W_pos"][:t]
        q=(x@w["W_Q"]).reshape(t,2,24).transpose(0,1)
        k=(x@w["W_K"]).reshape(t,2,24).transpose(0,1)
        v=(x@w["W_V"]).reshape(t,2,24).transpose(0,1)
        scores=q@k.transpose(-1,-2)/math.sqrt(24)
        scores=scores.masked_fill(torch.ones(t,t,dtype=torch.bool).triu(1),-1e9)
        a=scores.softmax(-1)@v
        h=x+a.transpose(0,1).reshape(t,48)@w["W_O"]
        h=h+(h@w["W_1"]+w["b_1"]).relu()@w["W_2"]+w["b_2"]
        return (h@w["W_out"]+w["b_out"])[-1]

    def prefix(p):return [1]+[v2i.get(t.lower(),3) for t in re.findall(r"[A-Za-z0-9_'-]+|[.,!?;:()]",p)]
    def clean_logits(z):
        z=z.clone();z[[0,1,3]]=-float("inf");return z
    @torch.no_grad()
    def generate(w,p,temp,seed):
        ids=prefix(p);generated=[]
        # Independent, deterministic random stream per prompt and temperature.
        g=torch.Generator().manual_seed(seed)
        for _ in range(40):
            z=clean_logits(forward(w,ids))
            t=int(z.argmax()) if temp==0 else int(torch.multinomial((z/temp).softmax(-1),1,generator=g))
            generated.append(t);ids.append(t)
            if t==2:break
        text=" ".join(vocab[t] for t in generated if t!=2)
        text=re.sub(r" +([.,!?;:)])",r"\1",text).replace("( ","(")
        return {"text":text,"tokens":generated,"eos":generated[-1]==2}

    conditions=[(p,temp,1234+i*17+j) for i,p in enumerate(PROMPTS) for j,temp in enumerate((0,.8,1.0))]
    refs=[generate(weights,*c) for c in conditions]
    # Teacher-forced references fixed to the original greedy continuations.
    trajectories=[]
    for p,ref in zip(PROMPTS,refs[::3]):
        ids=prefix(p)
        for tok in ref["tokens"]:
            z=forward(weights,ids)
            trajectories.append((ids[-10:],z))
            ids=ids+[tok]

    def state(flat):
        return {r["name"]:flat[r["offset"]:r["offset"]+r["count"]].reshape(r["shape"]).clone() for r in layout}
    @torch.no_grad()
    def evaluate(w):
        hit=0;kl=0
        for ids,ref in trajectories:
            z=forward(w,ids)
            hit+=int(z.argmax()==ref.argmax())
            kl+=float((ref.softmax(-1)*(ref.log_softmax(-1)-z.log_softmax(-1))).sum())
        records=[]
        for c,ref in zip(conditions,refs):
            p,temp,seed=c
            gen=generate(w,*c)
            a,b=gen["tokens"],ref["tokens"]
            gen.update(prompt=p,temperature=temp,seed=seed,original_text=ref["text"],
                       position_agreement=sum(x==y for x,y in zip(a,b))/max(len(a),len(b)),
                       exact_sequence=a==b)
            records.append(gen)
        return {"teacher_forced_top1_agreement":hit/len(trajectories),
                "mean_kl_from_original":max(0.,kl/len(trajectories)),
                "greedy_position_agreement":sum(r["position_agreement"] for r in records if r["temperature"]==0)/len(PROMPTS),
                "exact_greedy_sequences":sum(r["exact_sequence"] for r in records if r["temperature"]==0),
                "exact_sampled_sequences":sum(r["exact_sequence"] for r in records if r["temperature"]!=0),
                "samples":records}
    report={"source_project":"ai-village-agents/open-chat/argon-studio","source_path":"models/argon_gpt_gen2.json",
            "source_blob":BLOB,"training_source_blob":SOURCE,"parameters":original.numel(),"weight_bytes":original.numel()*4,
            "original_training_loss_history":data["loss_history"],
            "method":"shared coordinate-to-32-weight-block MLP; full-file loss each optimization step; original per-tensor RMS scales and block layout provided; no weights in input features",
            "inference":"published Gen2 transformer forward pass, rolling 10-token context, no Markov or case-map assistance, PAD/BOS/UNK suppressed during generation",
            "teacher_forced_positions":len(trajectories),"checkpoints":[]}
    def write():(out/"report.json").write_text(json.dumps(report,indent=2,allow_nan=False))
    report["original"]=evaluate(weights);write()
    print("ORIGINAL",json.dumps(report["original"]),flush=True)
    # Fixed coordinate features, one row per contiguous 32-scalar block,
    # with zero padding and mask at tensor boundaries. Targets never in inputs.
    targets=[];masks=[];coords=[];tensor_ids=[];blocks=[]
    scales={}
    for i,r in enumerate(layout):
        v=weights[r["name"]].flatten()
        scale=v.square().mean().sqrt().clamp_min(1e-6);scales[r["name"]]=float(scale)
        n=len(v);nb=math.ceil(n/BLOCK)
        for j in range(nb):
            a=j*BLOCK;b=min(a+BLOCK,n)
            t=torch.zeros(BLOCK);t[:b-a]=v[a:b]/scale
            mask=torch.zeros(BLOCK);mask[:b-a]=1
            targets.append(t);masks.append(mask)
            coords.append([(r["offset"]+a+.5)/len(original),(a+.5)/n])
            tensor_ids.append(i);blocks.append((r["name"],a,b))
    Y=torch.stack(targets);M=torch.stack(masks)
    C=torch.tensor(coords)
    # Global and per-tensor high frequency coordinate encoding.
    frequencies=torch.cat([torch.arange(1,65).float(),2.**torch.arange(7,13).float()])
    angles=2*math.pi*C[:,:,None]*frequencies[None,None,:]
    X=torch.cat([C,angles.sin().flatten(1),angles.cos().flatten(1),
                 nn.functional.one_hot(torch.tensor(tensor_ids),len(NAMES)).float()],dim=1)
    recon=nn.Sequential(nn.Linear(X.shape[1],256),nn.Tanh(),nn.Linear(256,256),nn.Tanh(),nn.Linear(256,BLOCK))
    opt=torch.optim.AdamW(recon.parameters(),lr=.003)
    report["reconstructor_parameters"]=sum(p.numel() for p in recon.parameters())
    report["blocks"]=len(blocks)
    (out/"layout.json").write_text(json.dumps({"block_size":BLOCK,"layout":layout,"scales":scales},indent=2))

    @torch.no_grad()
    def unpack(pred):
        w={k:torch.empty_like(v.flatten()) for k,v in weights.items()}
        for i,(name,a,b) in enumerate(blocks):w[name][a:b]=pred[i,:b-a]*scales[name]
        return torch.cat([w[k] for k in NAMES])
    def measure(flat,label,folder):
        folder.mkdir(parents=True,exist_ok=True)
        assert torch.isfinite(flat).all()
        w=state(flat)
        save_file(w,str(folder/"model.safetensors"))
        # Keep only metadata required for neural inference; don't inadvertently
        # use the original Markov model to conceal damage to reconstructed weights.
        native={k:data[k] for k in ("model","generation","vocab","d_model","n_heads","d_head","max_len")}
        native.update({k:v.tolist() for k,v in w.items()})
        native["model"]=data["model"]+"-"+label
        (folder/"model.json").write_text(json.dumps(native,separators=(",",":")))
        result={"label":label,"weight_rmse":float((flat-original).square().mean().sqrt()),
                "weight_cosine":float(nn.functional.cosine_similarity(flat,original,dim=0)),
                "behavior":evaluate(w)}
        (folder/"evaluation.json").write_text(json.dumps(result,indent=2,allow_nan=False))
        return result
    for step in range(1,args.steps+1):
        if step==1001:
            for group in opt.param_groups:group["lr"]=.001
        if step==1501:
            for group in opt.param_groups:group["lr"]=.0003
        pred=recon(X);loss=((pred-Y).square()*M).sum()/M.sum()
        opt.zero_grad();loss.backward();opt.step()
        if step%50==0:print("STEP",step,"LOSS",float(loss.detach()),flush=True)
        if step in CHECKPOINTS or step==args.steps:
            with torch.no_grad():flat=unpack(recon(X))
            label=f"step-{step:04d}"
            folder=out/"numeric"/label
            r=measure(flat,label,folder)
            save_file(recon.state_dict(),str(folder/"reconstructor.safetensors"))
            # One independent noise draw per checkpoint, equal L2 error per tensor.
            g=torch.Generator().manual_seed(10000+step);noise_flat=original.clone()
            for spec in layout:
                a=spec["offset"];b=a+spec["count"]
                noise=torch.randn(b-a,generator=g)
                noise*= (flat[a:b]-original[a:b]).norm()/noise.norm().clamp_min(1e-12)
                noise_flat[a:b]+=noise
            c=measure(noise_flat,label+"-matched-noise",out/"controls"/label)
            report["checkpoints"].append({"step":step,"reconstruction":r,"control":c});write()
            for kind,result in (("NUMERIC",r),("CONTROL",c)):
                print(kind,json.dumps({"step":step,**{k:v for k,v in result.items() if k!="behavior"},
                      **{k:v for k,v in result["behavior"].items() if k!="samples"}}),flush=True)
                # Log a small sample preview as well, for inspection before artifact upload.
                print(kind+"_PREVIEW",json.dumps({"step":step,"samples":[{k:s[k] for k in ("prompt","temperature","text","original_text")} for s in result["behavior"]["samples"] if s["temperature"]==0][:8]}),flush=True)
    shutil.copy(__file__,out/"argon_gpt_still_lifes.py")
    print("COMPLETE",json.dumps({"checkpoints":len(report["checkpoints"]),"parameters":len(original)}),flush=True)

if __name__=="__main__":main()
