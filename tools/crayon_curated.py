#!/usr/bin/env python3
import json,sys,random,math,shutil,hashlib
from pathlib import Path
import torch
from torch import nn
from PIL import Image,ImageDraw
import byte_svg as b
import collect_bmp_corpus as c

class PositionModel(b.Model):
    def __init__(self):
        super().__init__()
        self.rows=nn.Embedding(65,96)
        self.cols=nn.Embedding(65,96)
        self.channels=nn.Embedding(5,96)
        self.header=nn.Embedding(123,96)
    def forward(self,x,h=None,offset=0):
        # Input sequence index equals the raw byte index to be predicted next.
        pos=torch.arange(x.shape[1],device=x.device)[None,:]+torch.as_tensor(offset,device=x.device).reshape(-1,1)
        pixel=(pos-122).clamp(0,16383)
        before=pos<122
        row=torch.where(before,64,pixel//256)
        col=torch.where(before,64,(pixel//4)%64)
        channel=torch.where(before,4,pixel%4)
        emb=self.emb(x)+self.rows(row)+self.cols(col)+self.channels(channel)+self.header(pos.clamp(0,122))
        z,h=self.gru(emb,h)
        return self.head(z),h

def position_batch(data,order):
    xs=[];ys=[];starts=[]
    for _ in range(b.BATCH):
        if not order:order.extend(range(len(data)));random.shuffle(order)
        d=data[order.pop()];r=random.random()
        i=0 if r<.2 else len(d)-b.T-1 if r<.4 else random.randint(0,len(d)-b.T-1)
        q=d[i:i+b.T+1].long()
        xs.append(q[:-1]);ys.append(q[1:]);starts.append(i)
    return torch.stack(xs),torch.stack(ys),torch.tensor(starts)

@torch.no_grad()
def position_eval(model,docs):
    model.eval();loss=0.;correct=0;n=0;fgcorrect=0;fgn=0
    for d in docs:
        h=None
        for i in range(0,len(d)-1,512):
            x=d[i:min(i+512,len(d)-1)].long()[None,:]
            y=d[i+1:i+1+x.shape[1]].long();z,h=model(x,h,offset=i);z=z[0]
            loss+=nn.functional.cross_entropy(z,y,reduction="sum").item()
            hit=z.argmax(-1)==y;correct+=hit.sum().item();n+=len(y)
            p=torch.arange(i,i+len(y));pixels=(p>=122)&(p<16506)
            alphaidx=(1+122+((p-122).clamp(0,16383)//4)*4+3).long()
            fg=pixels & (d[alphaidx]>0)
            fgcorrect+=(hit&fg).sum().item();fgn+=fg.sum().item()
    return {"bits_per_symbol":loss/n/math.log(2),"accuracy":correct/n,"symbols":n,"foreground_byte_accuracy":fgcorrect/max(1,fgn),"foreground_symbols":fgn}

def main():
    source=Path(sys.argv[1]);out=Path("crayon-curated-results");out.mkdir(exist_ok=True)
    mode=sys.argv[2] if len(sys.argv)>2 else "position"
    corpus=source/"crayon-bmp-results"/"corpus"
    records={r["file"][:-4]:r for r in json.loads((corpus/"training-manifest.json").read_text())}
    manifest={r["blob"]:r for r in json.loads((corpus/"manifest.json").read_text())}
    approved=["00a60d032e735240c6e3f7b33d4a41e6085eb9a1c699cd60467d01258af8f4fb","058216e37c9b3a4c28ff72ab81b0484fd5c2bdfaadc070383a62924bc95e7d2e","13bfa3db1b6b4fcb978458eaa2d6ae3e95a101e9dd33a96f581d12a41f8a2f40","36d93e11cbbef66e033eeaf89ba7835c247f1e5e4dfc5f53c5667baba24519db","3737cac4b5cc76c366ef92fb4cd091ac14f728e1ef48dda67a0216747d54753e","3786b11158b9ee841495f9db76cb6fbcc8841fa404ba32898dae71f3c36bf926","4d36e4cf00906ad5898401ec1bc57cb6db1e3eb4507193229da9dd8e86d6a86a","4fb2fafd739a144304e335630529f32014a45186e9f2133d194bb4f987973f50","56ef0b29e2f9a2de46c3b6ae27ec2b1344116dd8d4c16a7e79c0eceeb2c66658","5c9de1ec91a8b9b35666797f4d9ca7cc908ec438becf1c977b3ee05e611e75c8","6259f58164bb158f9c5671119c8bbf9aac96cd666b33f93e0c834c80c93344fc","66f0895536390f636dd25f44b89d95908c27fd476740e7a7089be782c5f9a13f","68df975d6c81ade7b1a4bf665927793918ddb4756f16b1b7ebb94cdf496703d5","83361a95f3e0a469f9c702946f00b12669aa0d8399a623b246d13bc3cd90b1c7","884d231436b9f597e91e73c7599d615cbe1e6146637f63620a3cc208d4cc6293","91b61e51c6f8d9daceb56aeb67608cd81d58706d6809ab6c2de911914c9924af","a319cc99436dca6c454bec0801c4345cbf16598fe0f04ff99d9f6be3e589ad57","a704f682f12b6ed4f4aff18eadb89c800abc612fca0128b2894607bef0993ca0","b22926695d5c8c0299a0a193975e94120f7b4f729af625610407fa556ba34a53","baecd872b97a922e5050d776007d9336b32fda620a92c9c29ef12f7b1110d795","bff9c4bb7777f6762fd769abdb665af8423cab30cca7f3e8ecbca108cb9e2e87","d6504f17ec1347cfc8efa57477a106e45bb48cc39d21150ffb675e10baadfa1f","d6c474bb2d133ee480fd1182e5cb8f7999252b72b83711591117dae8a4a5a5b0","e6b14dd901cafda751576a6e4bb182dd0626d7baf92cded8d16267fc97ff16e1","e8a12b14ee9608bccdc7a0ea6199a70b18a39032fda8e1e280cde4de26cb16f0","ecbe9b14c78b2a4103f510f350cd422995364d0569b35be657acd10f587d53cf","f931ed6bcbbfe6fb12739f7f94ca6f66dfcdea4777dc114a7ed944df37b18ee5","fa9eddb53aeb55c771d9fb04455973eda464e0d5146a981809d689ff292f3f09","ff533cf8b0139a5d96a8959b26cc2390583068011ef52fefdc579f98fe3c055d"]
    assert len(approved)==29 and len(set(approved))==29
    dest=out/"approved-bmp";dest.mkdir(exist_ok=True)
    audit=[]
    for key in approved:
        original=corpus/"training64"/(key+".bmp")
        assert hashlib.sha256(original.read_bytes()).hexdigest()==key
        rec=records[key];src=rec["sources"][0];entry=manifest[src["blob"]]
        frame=next(f for f in entry["outputs"] if f["frame"]==src["frame"])
        im=Image.open(corpus/frame["native"]).convert("RGBA")
        bounds=im.getchannel("A").getbbox()
        assert bounds is not None
        if mode=="position":
            im=im.crop(bounds);w,h=im.size;scale=60/max(w,h)
            im=im.resize((max(1,round(w*scale)),max(1,round(h*scale))),Image.Resampling.LANCZOS)
            canvas=Image.new("RGBA",(64,64),(0,0,0,0))
            canvas.paste(im,((64-im.width)//2,(64-im.height)//2))
            raw=c.bmp(canvas);c.validate_bmp(raw,canvas)
        else:
            raw=original.read_bytes()
        (dest/(key+".bmp")).write_bytes(raw)
        audit.append({"approved_hash":key,"native":frame["native"],"locations":entry["locations"],"bounds":bounds,"training_hash":hashlib.sha256(raw).hexdigest()})
    (out/"approval-manifest.json").write_text(json.dumps(audit,indent=2))
    paths=sorted(dest.glob("*.bmp"));assert len(paths)==29
    print("APPROVED",len(paths),"MODE",mode,flush=True)
    raws=[p.read_bytes() for p in paths]
    assert all(len(r)==16506 and r[:2]==b"BM" for r in raws)
    docs=[b.encode(r) for r in raws]
    b.T=512;b.BATCH=8
    torch.set_num_threads(2)
    model=PositionModel() if mode=="position" else b.Model();opt=torch.optim.AdamW(model.parameters(),lr=.002)
    metrics={"mode":mode,"documents":len(docs),"parameters":sum(p.numel() for p in model.parameters()),"context":b.T,"batch":b.BATCH,"steps":750,"samples":[],"eval":[]}
    originals=[]
    for p in paths:
        im=Image.open(p).convert("RGBA");originals.append((im,p.stem[:8]))
    def sheet(items,path):
        cols=4;cell=152
        canvas=Image.new("RGB",(cols*cell,math.ceil(len(items)/cols)*cell),(235,235,235));d=ImageDraw.Draw(canvas)
        for i,(im,label) in enumerate(items):
            x=(i%cols)*cell;y=(i//cols)*cell
            bg=Image.new("RGBA",(128,128),"white")
            q=ImageDraw.Draw(bg)
            for a in range(0,128,16):
                for z in range(0,128,16):
                    if (a//16+z//16)%2:q.rectangle((a,z,a+15,z+15),fill="#cccccc")
            bg.alpha_composite(im.resize((128,128),Image.Resampling.NEAREST));canvas.paste(bg.convert("RGB"),(x+12,y))
            d.text((x+4,y+130),label,fill="black")
        canvas.save(path)
    sheet(originals,out/"originals.png")
    @torch.no_grad()
    def gen(prefix,temp,seed,force_length):
        g=torch.Generator().manual_seed(seed)
        model.eval();raw=bytearray(prefix);z,h=model(torch.tensor([[b.BOS]+list(prefix)]))
        eos=False
        while len(raw)<16506:
            logits=z[0,-1].clone();logits[b.BOS]=-torch.inf
            if force_length:logits[b.EOS]=-torch.inf
            tok=int(logits.argmax()) if temp==0 else int(torch.multinomial((logits/temp).softmax(-1),1,generator=g))
            if tok==b.EOS:eos=True;break
            raw.append(tok);z,h=(model(torch.tensor([[tok]]),h,offset=len(raw)) if mode=="position" else model(torch.tensor([[tok]]),h))
        return bytes(raw),eos
    order=[];items=[]
    for step in range(1,751):
        model.train()
        if mode=="position":
            x,y,offset=position_batch(docs,order);z,_=model(x,offset=offset)
        else:
            x,y=b.batch(docs,order);z,_=model(x)
        loss=nn.functional.cross_entropy(z.reshape(-1,b.V),y.reshape(-1),ignore_index=-100)
        opt.zero_grad();loss.backward();nn.utils.clip_grad_norm_(model.parameters(),1);opt.step()
        if step%50==0:print("STEP",step,"LOSS",float(loss.detach()),flush=True)
        if step in (100,250,500,750):
            ev=position_eval(model,docs) if mode=="position" else b.evaluate(model,b.windows_for_eval(docs));metrics["eval"].append({"step":step,**ev})
            print("EVAL",json.dumps(metrics["eval"][-1]),flush=True)
            folder=out/f"step-{step:04d}";folder.mkdir(exist_ok=True)
            # Fixed BMP header, zero image pixels supplied; length forced for primary samples.
            # A free EOS sample tests whether it can learn file boundaries naturally.
            for i,(temp,forced) in enumerate(((0,True),(.5,True),(.8,True),(1.,True),(.7,False))):
                raw,eos=gen(raws[0][:122],temp,42+i,forced)
                name=f"sample-{i:02d}";(folder/(name+".bin")).write_bytes(raw)
                rec={"step":step,"temperature":temp,"forced_length":forced,"bytes":len(raw),"eos":eos}
                if len(raw)==16506:
                    (folder/(name+".bmp")).write_bytes(raw)
                    im=Image.open(folder/(name+".bmp")).convert("RGBA")
                    im.save(folder/(name+".png"))
                    rec["distinct_pixels"]=len(set(im.getdata()))
                    rec["visible_pixels"]=sum(a>0 for _,_,_,a in im.getdata())
                    rec["exact_copy"]=any(raw==r for r in raws)
                    rec["max_exact_pixel_agreement"]=max(sum(a==bb for a,bb in zip(im.getdata(),Image.open(p).convert("RGBA").getdata()))/4096 for p in paths)
                    items.append((im,f"{step} T={temp:g}"))
                metrics["samples"].append(rec);print("SAMPLE",json.dumps(rec),flush=True)
            torch.save(model.state_dict(),folder/"model.pt")
            (out/"metrics.json").write_text(json.dumps(metrics,indent=2))
            if items:sheet(items,out/"still-lifes.png")
    print("COMPLETE",json.dumps(metrics),flush=True)

if __name__=="__main__":main()
