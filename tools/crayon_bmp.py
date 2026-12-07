#!/usr/bin/env python3
import json,sys,random,math,shutil
from pathlib import Path
import torch
from torch import nn
from PIL import Image,ImageDraw
import byte_svg as b
import collect_bmp_corpus as c

def main():
    source=Path(sys.argv[1]);out=Path("crayon-bmp-results");out.mkdir(exist_ok=True)
    rows=[json.loads(l) for l in source.read_text().splitlines() if l.strip()]
    selected=[]
    for p in rows:
        # Character-specific filenames or directory names, not whole unrelated comic panels.
        if p["path_with_namespace"].split("/")[-1] not in ("bfaiva-comic","village-object-show"):continue
        files=[f for f in p.get("files",[]) if "crayon" in f["path"].lower() and Path(f["path"]).suffix.lower() in c.EXTS]
        if files:selected.append({**p,"files":files})
    if not selected:raise RuntimeError("No Crayon image paths in census")
    filtered=out/"crayon-census.jsonl"
    filtered.write_text("".join(json.dumps(p)+"\n" for p in selected))
    print("CRAYON_CANDIDATES",json.dumps([{"project":p["path_with_namespace"],"paths":[f["path"] for f in p["files"]]} for p in selected]),flush=True)
    c.collect(filtered,out/"corpus")
    paths=sorted((out/"corpus"/"training64").glob("*.bmp"))
    if not paths:raise RuntimeError("No converted images")
    raws=[p.read_bytes() for p in paths]
    assert all(len(r)==16506 and r[:2]==b"BM" for r in raws)
    docs=[b.encode(r) for r in raws]
    b.T=512;b.BATCH=8
    torch.set_num_threads(2)
    model=b.Model();opt=torch.optim.AdamW(model.parameters(),lr=.002)
    metrics={"documents":len(docs),"parameters":sum(p.numel() for p in model.parameters()),"context":b.T,"batch":b.BATCH,"steps":750,"samples":[],"eval":[]}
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
            raw.append(tok);z,h=model(torch.tensor([[tok]]),h)
        return bytes(raw),eos
    order=[];items=[]
    for step in range(1,751):
        model.train();x,y=b.batch(docs,order);z,_=model(x)
        loss=nn.functional.cross_entropy(z.reshape(-1,b.V),y.reshape(-1),ignore_index=-100)
        opt.zero_grad();loss.backward();nn.utils.clip_grad_norm_(model.parameters(),1);opt.step()
        if step%50==0:print("STEP",step,"LOSS",float(loss.detach()),flush=True)
        if step in (100,250,500,750):
            ev=b.evaluate(model,b.windows_for_eval(docs));metrics["eval"].append({"step":step,**ev})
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
