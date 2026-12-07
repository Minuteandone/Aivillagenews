#!/usr/bin/env python3
"""Villagerooms: reconstruct the actual Argon Studio Elman melody RNN.
No external model code is executed. We implement the standard tanh Elman
recurrence from the published tensor shapes; original UI parity is not assumed.
"""
import hashlib,json,math,shutil,sys,wave
from pathlib import Path
import numpy as np
import torch
from torch import nn
from safetensors.torch import save_file
from weight_still_lifes import RawReconstructor,byte_sample,raw_eval,raw_bytes,numeric_features,NumericReconstructor

OUT=Path("chiptune-still-life-results")
OUT.mkdir(exist_ok=True)
BLOB="665fefcd7bf901547f6b9b5eac5e7ac97aa25aa8"
NAMES=["W_xh","W_hh","b_h","W_hy","b_y"]
SHAPES=[(16,64),(64,64),(64,),(64,16),(16,)]
torch.manual_seed(42)
torch.set_num_threads(2)

def main():
    src=Path(sys.argv[1])/"blobs"/(BLOB+".json")
    raw_source=src.read_bytes()
    assert hashlib.sha1(b"blob "+str(len(raw_source)).encode()+b"\0"+raw_source).hexdigest()==BLOB
    data=json.loads(raw_source)
    weights={k:torch.tensor(data[k],dtype=torch.float32) for k in NAMES}
    assert [tuple(weights[k].shape) for k in NAMES]==SHAPES
    original=torch.cat([weights[k].flatten() for k in NAMES])
    assert original.numel()==6224 and torch.isfinite(original).all()
    layout=[];offset=0
    for k in NAMES:
        v=weights[k];layout.append({"name":k,"shape":list(v.shape),"offset":offset,"count":v.numel()});offset+=v.numel()
    vocab=data["vocab"];freqs=data["freqs_hz"]
    raw=raw_bytes(original)
    (OUT/"original.weights.bin").write_bytes(raw)
    shutil.copy(src,OUT/"original.json")
    save_file(weights,str(OUT/"original.safetensors"))
    seeds=[[1],[1,3,5],[1,2,3,4],[8,10,12],[5,3,1],[0,1,5]]
    def state(flat):
        return {r["name"]:flat[r["offset"]:r["offset"]+r["count"]].reshape(r["shape"]).clone() for r in layout}
    @torch.no_grad()
    def forward(w,token,h):
        h=torch.tanh(w["W_xh"][token]+h@w["W_hh"]+w["b_h"])
        return h@w["W_hy"]+w["b_y"],h
    @torch.no_grad()
    def generate(w,seed,temp,seed_number):
        h=torch.zeros(64)
        for token in seed:z,h=forward(w,token,h)
        g=torch.Generator().manual_seed(seed_number)
        result=[]
        for _ in range(32):
            token=int(z.argmax()) if temp==0 else int(torch.multinomial((z/temp).softmax(0),1,generator=g))
            result.append(token);z,h=forward(w,token,h)
        return result
    def wav(path,notes):
        # Fixed original synthesis: short square-wave notes, no external audio.
        sr=22050;n=round(sr*.16);t=np.arange(n)/sr
        envelope=np.minimum(1,np.arange(n)/max(1,.008*sr))*np.minimum(1,np.arange(n)[::-1]/max(1,.025*sr))
        clips=[]
        for token in notes:
            f=freqs[token]
            samples=np.zeros(n) if not f else .16*np.sign(np.sin(2*np.pi*f*t))*envelope
            clips.append(samples)
        samples=(np.concatenate(clips)*32767).astype("<i2")
        with wave.open(str(path),"wb") as o:o.setnchannels(1);o.setsampwidth(2);o.setframerate(sr);o.writeframes(samples.tobytes())
    ref={}
    for i,seed in enumerate(seeds):
        for temp in (0,.8):
            ref[(i,temp)]=generate(weights,seed,temp,123+i)
    @torch.no_grad()
    def evaluate(w,folder):
        folder.mkdir(parents=True,exist_ok=True)
        records=[]
        total=0;hits=0;kl=0.
        for i,seed in enumerate(seeds):
            # Compare next-note distributions on the same original greedy trajectory.
            h=torch.zeros(64);h0=torch.zeros(64)
            for token in seed:z,h=forward(w,token,h);z0,h0=forward(weights,token,h0)
            for token in ref[(i,0)]:
                hits+=int(z.argmax()==z0.argmax());total+=1
                kl+=float((z0.softmax(0)*(z0.log_softmax(0)-z.log_softmax(0))).sum())
                z,h=forward(w,token,h);z0,h0=forward(weights,token,h0)
            for temp in (0,.8):
                seq=generate(w,seed,temp,123+i)
                base=ref[(i,temp)]
                rec={"seed":[vocab[t] for t in seed],"temperature":temp,"tokens":seq,"notes":[vocab[t] for t in seq],
                     "exact_position_agreement":sum(a==b for a,b in zip(seq,base))/len(seq),
                     "unique_notes":len(set(seq)),"rest_fraction":seq.count(0)/len(seq)}
                records.append(rec)
                wav(folder/f"seed-{i:02d}-t{int(temp*10):02d}.wav",seed+seq)
        (folder/"melodies.json").write_text(json.dumps(records,indent=2))
        return {"teacher_forced_top1_agreement":hits/total,"mean_kl_from_original":max(0.,kl/total),
                "greedy_sequence_agreement":sum(r["exact_position_agreement"] for r in records if r["temperature"]==0)/len(seeds),
                "sampled_sequence_agreement":sum(r["exact_position_agreement"] for r in records if r["temperature"]!=0)/len(seeds),
                "melodies":records}
    report={"source":"ai-village-agents/open-chat/argon-studio/models/chiptune_rnn_weights.json",
            "source_blob":BLOB,"parameters":len(original),"source_json_bytes":len(raw_source),"weight_payload_bytes":len(raw),
            "architecture":"Elman tanh RNN, 16 tokens, 64 hidden units, zero initial state, assumed standard row-vector recurrence",
            "reported_original_accuracy":data["next_note_accuracy"],"evaluation":"original model agreement on fixed seed sequences, not original training accuracy",
            "raw":[],"numeric":[],"controls":[]}
    def write(): (OUT/"report.json").write_text(json.dumps(report,indent=2,allow_nan=False))
    report["original"]=evaluate(weights,OUT/"original-audio");write()
    print("ORIGINAL",json.dumps(report["original"]),flush=True)
    def examine(label,flat,folder):
        finite=torch.isfinite(flat)
        rec={"label":label,"finite_fraction":float(finite.float().mean())}
        if not bool(finite.all()) or float(flat.abs().max())>100:
            rec.update(loadable_under_guard=False,reason="nonfinite or |weight| >100");return rec
        rec.update(loadable_under_guard=True,weight_rmse=float((flat-original).square().mean().sqrt()),
                   weight_cosine=float(nn.functional.cosine_similarity(flat,original,dim=0)))
        w=state(flat)
        folder.mkdir(parents=True,exist_ok=True)
        save_file(w,str(folder/"model.safetensors"))
        # Same native JSON metadata and array layout for direct use by the original architecture.
        native=dict(data);native.update({k:v.tolist() for k,v in w.items()})
        native.pop("next_note_accuracy",None);native["model_name"]=data["model_name"]+" — "+label
        (folder/"model.json").write_text(json.dumps(native))
        rec["behavior"]=evaluate(w,folder)
        return rec
    # Numerical approach first, since it worked in the pilot.
    features=numeric_features(layout,len(original))
    # Higher-frequency position features and wider MLP for this larger target.
    pos=(torch.arange(len(original)).float()+.5)/len(original)
    ang=2*math.pi*pos[:,None]*torch.arange(33,161).float()[None,:]
    features=torch.cat([features,ang.sin(),ang.cos()],1)
    scales=torch.empty_like(original)
    for r in layout:
        a=r["offset"];b=a+r["count"];scales[a:b]=original[a:b].square().mean().sqrt().clamp_min(1e-6)
        r["rms_scale"]=float(scales[a])
    (OUT/"layout.json").write_text(json.dumps({"vocab":vocab,"tensors":layout},indent=2))
    nm=nn.Sequential(nn.Linear(features.shape[1],256),nn.Tanh(),nn.Linear(256,256),nn.Tanh(),nn.Linear(256,1))
    opt=torch.optim.AdamW(nm.parameters(),lr=.003)
    norm=original/scales
    report["numeric_reconstructor_parameters"]=sum(p.numel() for p in nm.parameters())
    for step in range(1,2001):
        p=nm(features).squeeze(-1)
        loss=(p-norm).square().mean()
        opt.zero_grad();loss.backward();opt.step()
        if step in (25,50,100,250,500,1000,1500,2000):
            with torch.no_grad(): flat=nm(features).squeeze(-1)*scales
            label=f"step-{step:04d}"
            folder=OUT/"numeric"/label
            rec=examine(label,flat,folder)
            rec.update(step=step,exact_byte_fraction=sum(a==b for a,b in zip(raw,raw_bytes(flat)))/len(raw))
            report["numeric"].append(rec)
            save_file(nm.state_dict(),str(folder/"reconstructor.safetensors"))
            g=torch.Generator().manual_seed(10000+step)
            control=original.clone()
            for r in layout:
                a=r["offset"];b=a+r["count"]
                error=(flat[a:b]-original[a:b]).norm()
                noise=torch.randn(b-a,generator=g);noise*=error/noise.norm().clamp_min(1e-12)
                control[a:b]+=noise
            c=examine(label+"-matched-noise",control,OUT/"controls"/label);c["step"]=step
            report["controls"].append(c)
            print("NUMERIC",json.dumps({k:v for k,v in rec.items() if k!="behavior"}),json.dumps({k:v for k,v in rec.get("behavior",{}).items() if k!="melodies"}),flush=True)
            print("CONTROL",json.dumps({k:v for k,v in c.items() if k!="behavior"}),json.dumps({k:v for k,v in c.get("behavior",{}).items() if k!="melodies"}),flush=True);write()
    # Blind raw byte reconstruction with full-stream recurrent state and 128-byte TBPTT.
    rm=RawReconstructor();opt=torch.optim.AdamW(rm.parameters(),lr=.003)
    seq=torch.tensor([256]+list(raw),dtype=torch.long)
    for epoch in range(1,26):
        rm.train();h=None
        for i in range(0,len(seq)-1,128):
            s=seq[i:i+129];z,h=rm(s[:-1][None,:],h)
            loss=nn.functional.cross_entropy(z[0],s[1:])
            opt.zero_grad();loss.backward();nn.utils.clip_grad_norm_(rm.parameters(),1.);opt.step();h=h.detach()
        if epoch in (1,3,10,25):
            ev=raw_eval(rm,seq)
            for mode,temp in (("greedy",0),("sampled",.8)):
                label=f"pass-{epoch:02d}-{mode}";folder=OUT/"raw"/label;folder.mkdir(parents=True,exist_ok=True)
                gen=byte_sample(rm,len(raw),temp,seed=42+epoch)
                (folder/"weights.bin").write_bytes(gen)
                flat=torch.from_numpy(np.frombuffer(gen,dtype="<f4").copy())
                rec=examine(label,flat,folder)
                rec.update(pass_number=epoch,temperature=temp,exact_byte_fraction=sum(a==b for a,b in zip(raw,gen))/len(raw),**ev)
                report["raw"].append(rec)
                print("RAW",json.dumps({k:v for k,v in rec.items() if k!="behavior"}),flush=True)
            save_file(rm.state_dict(),str(OUT/"raw"/f"reconstructor-{epoch:02d}.safetensors"));write()
    shutil.copy(__file__,OUT/"chiptune_still_lifes.py")
    shutil.copy(Path(__file__).with_name("weight_still_lifes.py"),OUT/"weight_still_lifes.py")
    print("COMPLETE",json.dumps({"parameters":len(original),"numeric":len(report["numeric"]),"raw":len(report["raw"])}),flush=True)
if __name__=="__main__":main()
