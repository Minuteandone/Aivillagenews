#!/usr/bin/env python3
"""Read-only Open Chat image collection from a pinned census.
Native-resolution BMP V4 files plus a separate 64x64 training-ready corpus.
No source scripts are executed; SVG external resource fetching is disabled.
"""
import argparse,base64,collections,hashlib,io,json,os,random,struct,subprocess,sys,tempfile,warnings
from pathlib import Path
from PIL import Image,ImageOps
from deep_repo_facts import get

EXTS={".png",".apng",".jpg",".jpeg",".jpe",".jfif",".webp",".gif",".bmp",".dib",".ico",".cur",".icns",".ppm",".pgm",".pbm",".pam",".pnm",".svg",".svgz",".tif",".tiff",".avif",".heic",".heif",".tga",".pcx",".jp2",".j2k",".jxl",".qoi",".dds",".exr",".hdr",".psd",".xcf",".xpm",".xbm"}
MAX_PIXELS=16_000_000
MAX_FRAMES=256
MAX_NATIVE_BYTES=6*1024**3
Image.MAX_IMAGE_PIXELS=MAX_PIXELS
warnings.simplefilter("error",Image.DecompressionBombWarning)

def git_hash(raw):
    return hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest()

def bmp(im):
    """Uncompressed 32-bit top-down BGRA, BITMAPV4HEADER with explicit alpha."""
    im=im.convert("RGBA")
    w,h=im.size; payload=im.tobytes("raw","BGRA")
    hdr=struct.pack("<2sIHHI",b"BM",122+len(payload),0,0,122)
    dib=struct.pack("<IiiHHIIiiII",108,w,-h,1,32,3,len(payload),2835,2835,0,0)
    dib+=struct.pack("<IIIII",0x00ff0000,0x0000ff00,0x000000ff,0xff000000,0x73524742)+bytes(48)
    assert len(hdr+dib)==122
    return hdr+dib+payload

def validate_bmp(raw,im):
    with Image.open(io.BytesIO(raw)) as decoded:
        assert decoded.format=="BMP" and decoded.size==im.size
        assert decoded.convert("RGBA").tobytes()==im.convert("RGBA").tobytes()

def normalized(im):
    im=im.copy()
    im.thumbnail((64,64),Image.Resampling.LANCZOS)
    canvas=Image.new("RGBA",(64,64),(0,0,0,0))
    canvas.paste(im,((64-im.width)//2,(64-im.height)//2))
    return canvas

def svg_worker(source,dest):
    import resource
    resource.setrlimit(resource.RLIMIT_AS,(1024**3,1024**3))
    resource.setrlimit(resource.RLIMIT_CPU,(30,30))
    import cairosvg
    from cairosvg.surface import PNGSurface
    from cairosvg.url import fetch
    def local_only(url,resource_type):
        if url.startswith("data:"): return fetch(url,resource_type)
        raise ValueError("SVG external resource blocked")
    raw=Path(source).read_bytes()
    PNGSurface.convert(bytestring=raw,write_to=dest,unsafe=False,url_fetcher=local_only)

def decoded_frames(raw,exts):
    # Detect SVG by extension or common XML signature. Never execute scripts.
    if exts & {".svg",".svgz"}:
        import gzip
        if raw.startswith(b"\x1f\x8b"):
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as f:raw=f.read(64*1024**2+1)
            if len(raw)>64*1024**2:raise ValueError("SVGZ exceeds decoded size guard")
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/"in.svg";dst=Path(tmp)/"out.png";src.write_bytes(raw)
            proc=subprocess.run([sys.executable,__file__,"svg-worker",str(src),str(dst)],capture_output=True,timeout=45)
            if proc.returncode or not dst.exists():
                raise ValueError("SVG rendering failed: "+proc.stderr.decode(errors="replace")[-500:])
            with Image.open(dst) as im:
                im.load();yield im.convert("RGBA"),{"format":"SVG","frame":0,"frames_total":1}
        return
    with Image.open(io.BytesIO(raw)) as im:
        fmt=im.format
        count=getattr(im,"n_frames",1)
        for i in range(min(count,MAX_FRAMES)):
            im.seek(i)
            if im.width*im.height>MAX_PIXELS:raise ValueError("Image exceeds pixel guard")
            # EXIF orientation retained as displayed; animated frames composited by decoder.
            frame=ImageOps.exif_transpose(im).convert("RGBA")
            yield frame,{"format":fmt,"frame":i,"frames_total":count,"duration_ms":im.info.get("duration"),"frame_cap":count>MAX_FRAMES}

def collect(census,out):
    native_dir=out/"native";train_dir=out/"training64"
    native_dir.mkdir(parents=True,exist_ok=True);train_dir.mkdir(exist_ok=True)
    groups=collections.defaultdict(list)
    counts=collections.Counter()
    rows=[json.loads(l) for l in Path(census).read_text().splitlines() if l.strip()]
    for p in rows:
        for f in p.get("files",[]):
            ext=Path(f["path"]).suffix.lower()
            if ext in EXTS:
                counts[ext]+=1
                groups[f["id"]].append({"project":p["path_with_namespace"],"project_id":p["id"],"path":f["path"],"extension":ext})
    print("INVENTORY",json.dumps({"paths":sum(counts.values()),"blobs":len(groups),"formats":counts}),flush=True)
    audit=[];native_total=0;pixel_records={}
    def write():
        (out/"manifest.json").write_text(json.dumps(audit,indent=2))
    # Check alpha and uncompressed BMP header behavior before downloading the corpus.
    test=Image.new("RGBA",(2,2));test.putdata([(255,0,0,255),(0,255,0,128),(0,0,255,0),(13,37,91,64)])
    validate_bmp(bmp(test),test)
    for i,(blob,locs) in enumerate(sorted(groups.items()),1):
        rec={"blob":blob,"locations":locs,"status":"failed","outputs":[]};errors=[];raw=None
        for loc in locs[:3]:
            try:
                obj,_=get(f"/projects/{loc['project_id']}/repository/blobs/{blob}")
                candidate=base64.b64decode("".join(obj["content"].split()),validate=True)
                if git_hash(candidate)!=blob:raise ValueError("Git blob hash mismatch")
                raw=candidate;break
            except Exception as e:errors.append(str(e)[:250])
        if raw is not None:
            rec["source_bytes"]=len(raw)
            try:
                if raw.startswith(b"version https://git-lfs.github.com/spec/v1"):
                    raise ValueError("Git LFS pointer, not image content")
                for im,info in decoded_frames(raw,{l["extension"] for l in locs}):
                    native=bmp(im)
                    if native_total+len(native)>MAX_NATIVE_BYTES:raise ValueError("Native corpus disk budget reached")
                    validate_bmp(native,im)
                    ident=f"{blob}-{info['frame']:03d}"
                    path=native_dir/(ident+".bmp");path.write_bytes(native);native_total+=len(native)
                    small=normalized(im);sm=bmp(small);validate_bmp(sm,small)
                    digest=hashlib.sha256(sm).hexdigest()
                    if digest not in pixel_records:
                        (train_dir/(digest+".bmp")).write_bytes(sm)
                        pixel_records[digest]={"file":digest+".bmp","sources":[]}
                    pixel_records[digest]["sources"].append({"blob":blob,"frame":info["frame"],"projects":sorted({l["project"] for l in locs})})
                    rec["outputs"].append({**info,"native":str(path.relative_to(out)),"width":im.width,"height":im.height,
                        "native_bytes":len(native),"transparent":im.getchannel("A").getextrema()[0]<255,"training_sha256":digest})
                if rec["outputs"]:rec["status"]="accepted"
                else:raise ValueError("Decoder returned no image")
            except Exception as e:
                errors.append(type(e).__name__+": "+str(e)[:600])
                if rec["outputs"]:rec["status"]="partial"
        if errors:rec["errors"]=errors
        audit.append(rec)
        if i%25==0 or i==len(groups):
            print(f"Processed {i}/{len(groups)}, converted {sum(bool(r['outputs']) for r in audit)}, BMPs {sum(len(r['outputs']) for r in audit)}, native bytes {native_total}",flush=True)
            write()
    # All duplicate normalized images stay in one split. Shared images stay
    # in train whenever any source repository is not held out.
    projects=sorted({p for r in pixel_records.values() for s in r["sources"] for p in s["projects"]})
    random.Random(42).shuffle(projects);hold=set(projects[:max(1,round(len(projects)*.1))])
    for r in pixel_records.values():
        r["split"]="validation" if all(p in hold for s in r["sources"] for p in s["projects"]) else "train"
    (out/"training-manifest.json").write_text(json.dumps(list(pixel_records.values()),indent=2))
    write()
    summary={"census_paths":sum(counts.values()),"unique_source_blobs":len(groups),"source_extensions":dict(counts),
      "statuses":dict(collections.Counter(r["status"] for r in audit)),
      "converted_source_paths":sum(len(r["locations"]) for r in audit if r["outputs"]),
      "native_bmp_count":sum(len(r["outputs"]) for r in audit),"native_bytes":native_total,
      "decoded_formats":dict(collections.Counter(f["format"] for r in audit for f in r["outputs"])),
      "transparent_frames":sum(f["transparent"] for r in audit for f in r["outputs"]),
      "normalized_unique_bmps":len(pixel_records),"training_split":dict(collections.Counter(r["split"] for r in pixel_records.values())),
      "held_projects":sorted(hold),"frame_limit":MAX_FRAMES,"native_pixel_limit":MAX_PIXELS,"native_byte_limit":MAX_NATIVE_BYTES,
      "limitations":"Pinned default-branch census, known image extensions only; no embedded HTML/data URI discovery, LFS pointer retrieval or external SVG resources. All native BMPs use 32-bit uncompressed BGRA with explicit alpha."}
    (out/"summary.json").write_text(json.dumps(summary,indent=2))
    print("COMPLETE",json.dumps(summary),flush=True)

if __name__=="__main__":
    if sys.argv[1]=="svg-worker":svg_worker(sys.argv[2],sys.argv[3])
    else:collect(sys.argv[1],Path(sys.argv[2]))
