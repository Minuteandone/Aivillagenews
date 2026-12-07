#!/usr/bin/env python3
"""Compare raw-byte Python generation with and without a repository holdout."""
import ast, base64, collections, hashlib, json, math, random, shutil, sys
from pathlib import Path
from urllib.parse import quote
import torch
from torch import nn
import byte_svg as b
from deep_repo_facts import get

def python_info(raw):
    # Parsing and compilation only. Never execute, import or evaluate generated programs.
    try:
        tree=ast.parse(raw,filename="<sample>",mode="exec")
        nodes=list(ast.walk(tree))
        rec={"valid_ast":True,"statements":sum(isinstance(n,ast.stmt) for n in nodes),
             "functions":sum(isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) for n in nodes),
             "classes":sum(isinstance(n,ast.ClassDef) for n in nodes),
             "imports":sum(isinstance(n,(ast.Import,ast.ImportFrom)) for n in nodes),
             "top_level_statements":len(tree.body)}
        try:
            compile(tree,"<sample>","exec")
            rec["valid_python"]=True
        except (SyntaxError,ValueError,TypeError,RecursionError,OverflowError) as e:
            rec.update(valid_python=False,error=str(e)[:200])
        return rec
    except (SyntaxError,ValueError,TypeError,UnicodeError,RecursionError,OverflowError) as e:
        return {"valid_ast":False,"valid_python":False,"error":str(e)[:200]}

def collect(source,out):
    out.mkdir(parents=True,exist_ok=True)
    (out/"blobs").mkdir(exist_ok=True)
    rows=[json.loads(l) for l in Path(source).read_text().splitlines() if l.strip()]
    groups=collections.defaultdict(list)
    for p in rows:
        for f in p.get("files",[]):
            if f["path"].lower().endswith(".py"):
                groups[f["id"]].append({"project":p["path_with_namespace"],"project_id":p["id"],"path":f["path"]})
    print(f"Inventory: {sum(map(len,groups.values()))} Python paths, {len(groups)} distinct blobs",flush=True)
    audit=[]
    for i,(blob,locs) in enumerate(sorted(groups.items()),1):
        r={"blob":blob,"locations":locs}; errors=[]
        for loc in locs[:3]:
            try:
                obj,_=get(f"/projects/{loc['project_id']}/repository/blobs/{blob}")
                raw=base64.b64decode("".join(obj["content"].split()),validate=True)
                if hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw).hexdigest()!=blob:
                    raise ValueError("Git blob hash mismatch")
                (out/"blobs"/(blob+".py")).write_bytes(raw)
                r.update(status="accepted",bytes=len(raw),**python_info(raw));break
            except Exception as e:errors.append(str(e)[:200])
        if r.get("status")!="accepted":r.update(status="failed",errors=errors)
        audit.append(r)
        if i%25==0 or i==len(groups):
            print(f"Collected {i}/{len(groups)}, accepted {sum(x['status']=='accepted' for x in audit)}",flush=True)
            (out/"manifest.json").write_text(json.dumps(audit,indent=2))
    accepted=[r for r in audit if r["status"]=="accepted"]
    projects=sorted({loc["project"] for r in accepted for loc in r["locations"]})
    random.Random(42).shuffle(projects)
    hold=set(projects[:max(1,round(len(projects)*.10))])
    # Shared blobs remain in train if any non-held repository contains them.
    for r in accepted:
        r["split"]="validation" if all(loc["project"] in hold for loc in r["locations"]) else "train"
    (out/"manifest.json").write_text(json.dumps(audit,indent=2))
    summary={"paths":sum(map(len,groups.values())),"unique_candidates":len(groups),"accepted":len(accepted),"failed":len(audit)-len(accepted),
        "bytes":sum(r["bytes"] for r in accepted),"valid_python":sum(r["valid_python"] for r in accepted),
        "projects":len(projects),"held_projects":sorted(hold),
        "split_counts":dict(collections.Counter(r["split"] for r in accepted)),
        "split_bytes":{s:sum(r["bytes"] for r in accepted if r["split"]==s) for s in ("train","validation")}}
    (out/"summary.json").write_text(json.dumps(summary,indent=2))
    print(json.dumps(summary),flush=True)
    if not all(summary["split_counts"].get(s) for s in ("train","validation")):
        raise RuntimeError("Need nonempty training and validation datasets")

def samples(model,step,out,docs,hold_docs):
    folder=out/f"step-{step:04d}";folder.mkdir(exist_ok=True)
    configs=[(b"",.5),(b"",.7),(b"",.9),(b"",1.1),
             (b"import ",.5),(b"import ",.7),(b"from ",.9),(b"def ",.7),
             (b"def ",.5),(b"class ",.8),(b"#!/usr/bin/env python3\n",.9),(b"# ",.7)]
    records=[]
    for idx,(prefix,temp) in enumerate(configs):
        raw,eos=b.generate(model,prefix,temp,4096)
        path=folder/f"sample-{idx:02d}.py";path.write_bytes(raw)
        spans=[raw[i:i+64] for i in range(len(prefix),len(raw)-63,64)]
        rec={"file":str(path.relative_to(out)),"prefix":prefix.decode(),"temperature":temp,
             "bytes":len(raw),"ended_with_eos":eos,**python_info(raw),"checked_spans":len(spans),
             "exact_train_64byte_spans":sum(any(s in d for d in docs) for s in spans),
             "exact_training_document":any(raw==d for d in docs),
             "exact_held_document":any(raw==d for d in hold_docs)}
        records.append(rec)
        print(f"Sample {step}/{idx}: {len(raw)} bytes, EOS={eos}, Python={rec['valid_python']}, AST={rec['valid_ast']}, statements={rec.get('statements',0)}",flush=True)
    return records

def train(corpus,out,mode):
    out.mkdir(parents=True,exist_ok=True)
    manifest=json.loads((corpus/"manifest.json").read_text())
    accepted=[r for r in manifest if r["status"]=="accepted"]
    records=[(r,(corpus/"blobs"/(r["blob"]+".py")).read_bytes()) for r in accepted]
    docs=[raw for r,raw in records if mode=="all" or r["split"]=="train"]
    held=[raw for r,raw in records if r["split"]=="validation"]
    train_data=[b.encode(raw) for raw in docs]
    eval_train=b.windows_for_eval(train_data)
    eval_held=b.windows_for_eval([b.encode(raw) for raw in held])
    model=b.Model();opt=torch.optim.AdamW(model.parameters(),lr=.002);order=[]
    metrics={"mode":mode,"parameters":sum(p.numel() for p in model.parameters()),"vocab":b.V,
        "training_documents":len(docs),"training_bytes":sum(map(len,docs)),"training_valid_python":sum(python_info(raw)["valid_python"] for raw in docs),
        "validation_documents":len(held) if mode=="split" else 0,
        "reference_documents":len(held),"reference_scope":"held_out" if mode=="split" else "in_sample",
        "evaluation_policy":"same bounded evaluation windows as SVG experiment",
        "steps":3000,"evaluations":[],"losses":[],"samples":{}}
    shutil.copy(corpus/"manifest.json",out/"manifest.json");shutil.copy(corpus/"summary.json",out/"corpus-summary.json")
    shutil.copy(__file__,out/"byte_python.py");shutil.copy(b.__file__,out/"byte_svg.py")
    def save(): (out/"metrics.json").write_text(json.dumps(metrics,indent=2))
    def evaluate(step):
        # In-sample metrics plus the same reference documents in both experiments.
        ev={"step":step,"training":b.evaluate(model,eval_train),"reference":b.evaluate(model,eval_held),"reference_scope":metrics["reference_scope"]}
        metrics["evaluations"].append(ev);print(json.dumps(ev),flush=True);save()
    print(json.dumps(metrics),flush=True);evaluate(0)
    for step in range(1,3001):
        model.train();x,y=b.batch(train_data,order);z,_=model(x)
        loss=nn.functional.cross_entropy(z.reshape(-1,b.V),y.reshape(-1),ignore_index=-100)
        opt.zero_grad(set_to_none=True);loss.backward();nn.utils.clip_grad_norm_(model.parameters(),1);opt.step()
        if step%100==0:
            metrics["losses"].append({"step":step,"loss":loss.item()})
            print(f"step {step}/3000 loss {loss.item():.4f}",flush=True)
        if step%500==0:
            evaluate(step)
            torch.save({"state_dict":model.state_dict(),"step":step,"vocab":b.V},out/f"model-{step:04d}.pt")
        if step in (500,1500,3000):
            metrics["samples"][str(step)]=samples(model,step,out,docs,held);save()
    print(json.dumps(metrics),flush=True)

if __name__=="__main__":
    if sys.argv[1]=="collect":collect(sys.argv[2],Path(sys.argv[3]))
    elif sys.argv[1] in ("split","all"):train(Path(sys.argv[2]),Path(sys.argv[3]),sys.argv[1])
    else:raise ValueError("Use collect, split, or all")
