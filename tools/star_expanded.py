import json, re, shutil, subprocess, sys
from pathlib import Path
from xml.etree import ElementTree as X
from defusedxml import ElementTree as SafeX
from PIL import Image, ImageDraw
import torch
from torch import nn
import byte_svg as b

OUT=Path("star-expanded-results")
b.OUT=OUT
NS="http://www.w3.org/2000/svg"
X.register_namespace("",NS)
X.register_namespace("xlink","http://www.w3.org/1999/xlink")
SHAPES={"path","rect","circle","ellipse","line","polyline","polygon"}
ATTR={"d","x","y","x1","x2","y1","y2","cx","cy","r","rx","ry","width","height","points","fill","stroke","stroke-width","stroke-linecap","stroke-linejoin","fill-rule","opacity","fill-opacity","stroke-opacity","transform"}
def local(s): return s.rsplit("}",1)[-1]
def render(src,dst):
    try:
        p=subprocess.run([sys.executable,str(Path(b.__file__).resolve()),"--render",str(src),str(dst)],capture_output=True,text=True,timeout=20)
        if p.returncode==0 and dst.exists(): return json.loads(p.stdout.strip().splitlines()[-1])
        return {"render_error":p.stderr[-400:]}
    except Exception as e:return {"render_error":str(e)}
def recover(src,dst,viewbox):
    # Conservative extraction of complete quoted attributes on recognizable shape tags.
    # Discard groups, references, scripts and external resources. Never invent path data.
    raw=src.read_text(errors="replace")
    header=re.search(r'viewBox\s*=\s*["\']([^"\']+)["\']',raw)
    vb=header.group(1) if header and re.fullmatch(r'[\d.eE+\-\s,]+',header.group(1)) and len(header.group(1).replace(","," ").split())==4 else viewbox
    root=X.Element("{"+NS+"}svg",{"viewBox":vb,"width":"256","height":"256"})
    for m in re.finditer(r'<(path|rect|circle|ellipse|line|polyline|polygon)\b([^<>]*)',raw):
        attrs={}
        for a in re.finditer(r'([\w:-]+)\s*=\s*(["\'])(.*?)\2',m.group(2),re.S):
            k,v=a.group(1),a.group(3)
            if k in ATTR and not re.search(r'url\s*\(|[<>]|javascript:',v,re.I):attrs[k]=v
        if m.group(1)=="path" and not re.match(r'\s*[Mm]',attrs.get("d","")):continue
        if m.group(1) in {"polygon","polyline"} and not attrs.get("points"):continue
        # Retain only original complete attributes. No inferred geometry or colors.
        X.SubElement(root,"{"+NS+"}"+m.group(1),attrs)
    dst.write_bytes(X.tostring(root,encoding="utf-8"))
    return len(root)
def main():
    OUT.mkdir(exist_ok=True)
    for d in ("originals","training","sources"): (OUT/d).mkdir(exist_ok=True)
    docs=[]; manifest=[]; views=[]
    for p in sorted(Path(sys.argv[1]).rglob("*.svg")):
        raw=p.read_bytes(); shutil.copy(p,OUT/"originals"/p.name)
        root=SafeX.fromstring(raw); removed=0
        # Remove all embedded raster/image elements, preserve the rest of the XML tree.
        for parent in root.iter():
            for child in list(parent):
                if local(child.tag) in {"image","feImage"}:
                    parent.remove(child); removed+=1
        shapes=sum(local(e.tag) in SHAPES for e in root.iter())
        cleaned=X.tostring(root,encoding="utf-8")
        dst=OUT/"training"/p.name; dst.write_bytes(cleaned)
        preview=OUT/"sources"/(p.stem+".png")
        info=render(dst,preview) if shapes else {}
        accepted=shapes>0 and b.xml_info(cleaned)["svg_root"]
        rec=dict(name=p.name,original_bytes=len(raw),training_bytes=len(cleaned),images_removed=removed,vector_shapes=shapes,accepted=accepted,**info)
        manifest.append(rec); print(json.dumps(rec),flush=True)
        if accepted:
            docs.append(cleaned);views.append(root.get("viewBox","0 0 256 256"))
    (OUT/"manifest.json").write_text(json.dumps(manifest,indent=2))
    if len(docs)<3:raise RuntimeError("Fewer than three vector-bearing Star assets")
    train=[b.encode(raw) for raw in docs]
    val=b.windows_for_eval(train)
    model=b.Model(); opt=torch.optim.AdamW(model.parameters(),lr=.002); order=[]
    metrics={"parameters":sum(p.numel() for p in model.parameters()),"training_documents":len(docs),"training_bytes":sum(map(len,docs)),"evaluation_scope":"in_sample only; no validation","evaluations":[],"samples":{},"losses":[]}
    samples_all=[]
    def save(): (OUT/"metrics.json").write_text(json.dumps(metrics,indent=2))
    for step in range(1,751):
        model.train();x,y=b.batch(train,order);z,_=model(x)
        loss=nn.functional.cross_entropy(z.reshape(-1,b.V),y.reshape(-1),ignore_index=-100)
        opt.zero_grad(set_to_none=True);loss.backward();nn.utils.clip_grad_norm_(model.parameters(),1);opt.step()
        if step%50==0:
            metrics["losses"].append({"step":step,"loss":loss.item()});print(f"step {step}/750 loss {loss.item():.4f}",flush=True)
        if step in (150,250,500,750):
            ev={"step":step,**b.evaluate(model,val)};metrics["evaluations"].append(ev);print(json.dumps(ev),flush=True)
            torch.save({"state_dict":model.state_dict(),"step":step,"vocab":b.V},OUT/f"model-{step:04d}.pt")
            samples=b.sample_suite(model,step)
            for r in samples:
                src=OUT/r["file"];raw=src.read_bytes()
                dst=src.with_suffix(".recovered.svg");png=src.with_suffix(".recovered.png")
                r["recovered_shapes"]=recover(src,dst,views[0]);r["recovery_render"]=render(dst,png) if r["recovered_shapes"] else {}
                spans=[raw[i:i+64] for i in range(len(r["prefix"].encode()),len(raw)-63,64)]
                r["checked_spans"]=len(spans);r["exact_train_64byte_spans"]=sum(any(s in d for d in docs) for s in spans)
                samples_all.append((step,r))
            metrics["samples"][str(step)]=samples;save()
    gallery=Image.new("RGB",(9*176,4*202),"#eeeeee");draw=ImageDraw.Draw(gallery)
    for i,(step,r) in enumerate(samples_all):
        x=i%9*176;y=i//9*202;src=OUT/r["file"]
        png=src.with_suffix(".png") if r.get("visible_pixels",0)>0 else src.with_suffix(".recovered.png")
        if png.exists():
            im=Image.open(png).convert("RGBA");im.thumbnail((164,164));gallery.paste(im,(x+(176-im.width)//2,y+(170-im.height)//2),im)
        draw.text((x+4,y+170),f"{step} / {i%9:02d}",fill="black")
        draw.text((x+4,y+184),f"XML: {r['xml_valid']} | shapes: {r['recovered_shapes']}",fill="black")
    gallery.save(OUT/"gallery.png")
    shutil.copy(__file__,OUT/"star_expanded.py");shutil.copy(b.__file__,OUT/"byte_svg.py")
    print(json.dumps(metrics),flush=True)
if __name__=="__main__":main()
