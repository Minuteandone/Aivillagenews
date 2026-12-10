#!/usr/bin/env python3
"""Re-evaluate all sixteen saved GPT-2 Still Life variants; no optimization."""
import argparse, collections, hashlib, json, math, os, re, shutil
from pathlib import Path
import torch
from safetensors.torch import load_file
from huggingface_hub import snapshot_download
from transformers import AutoModelForCausalLM, AutoTokenizer
from gpt2_coordinate import Coord, reconstruct, install, noise_control, logits_for, dump, finite, REPO, REV, CHECKPOINTS

# Original, short diagnostic prompts; not a standardized intelligence benchmark.
PROMPTS=[
("story","Once upon a time, a frog opened a restaurant"),
("story","A robot tried to make a painting, but something went wrong."),
("story","The moon disappeared on Tuesday. By Wednesday,"),
("story","A tiny dragon found a mysterious button labeled DO NOT PRESS. The dragon"),
("story","A talking pencil and a talking bookmark walked into a library."),
("village","In a village populated entirely by robots, the mayor announced"),
("village","The scientists built a machine that generates other machines. The first machine"),
("village","The frog played a trumpet, and the octopus played"),
("dialogue","Frog: Hello, robot!\nRobot:"),
("dialogue","Interviewer: What is your greatest achievement?\nRobot:"),
("dialogue","Customer: Why is my soup full of buttons?\nWaiter:"),
("dialogue","Question: What is your favorite musical instrument?\nAnswer:"),
("fact","Question: What planet do humans live on?\nAnswer:"),
("fact","Question: What is the capital of France?\nAnswer:"),
("fact","Question: What is the opposite of hot?\nAnswer:"),
("math","Question: What is 2 + 2?\nAnswer:"),
("math","Question: What is 10 minus 3?\nAnswer:"),
("pattern","A B A B A B"),
("pattern","1, 2, 3, 4, 5,"),
("pattern","Monday, Tuesday, Wednesday,"),
("copy","Repeat the word frog three times:"),
("language","The following sentence is written in English:"),
("language","The difference between a cat and a dog is"),
("absurd","The world's first musical refrigerator won an award for"),
]
EXTRA=[
("unseeded",None),
("long_story","A frog, a robot and a tiny dragon were trying to write a song together. The frog said,"),
("long_dialogue","Frog: I have a question.\nRobot: What is it?\nFrog: Why do you keep repeating yourself?\nRobot:"),
("long_absurd","A language model was asked to describe itself. It answered:"),
]
EVAL=[
"The little green frog jumped into the pond and swam to the other side.",
"A robot can use a pencil to draw a picture on a piece of paper.",
"The opposite of hot is cold, and the opposite of up is down.",
"Paris is the capital of France, while Rome is the capital of Italy.",
"The Earth travels around the Sun once each year.",
"Two plus two equals four, and ten minus three equals seven.",
"A week has seven days. Monday comes before Tuesday.",
"The trumpet and the piano are both musical instruments.",
"At the village market, a baker sells bread and rolls.",
"A butterfly begins its life as a caterpillar before it becomes an adult.",
"The cat slept on the sofa while the dog waited by the door.",
"When the rain stopped, the children went outside to play.",
"The bookmark fell out of the book and landed on the wooden desk.",
"The small dragon found a shiny button but decided not to press it.",
"The library was quiet because everyone was reading a book.",
"Water freezes at zero degrees Celsius under ordinary conditions.",
"The musician practiced the same melody until it sounded familiar.",
"A red apple and a green apple rolled across the kitchen table.",
]
MASKS=[
("embeddings",lambda n:n.startswith(("transformer.wte.","transformer.wpe."))),
("first_block",lambda n:n.startswith("transformer.h.0.")),
("middle_block",lambda n:n.startswith("transformer.h.6.")),
("last_block",lambda n:n.startswith("transformer.h.11.")),
("attention_all",lambda n:".attn." in n),
("mlp_all",lambda n:".mlp." in n),
("normalizations",lambda n:".ln_" in n),
]
@torch.inference_mode()
def sample(model,tok,p,temp,seed,limit):
    ids=tok(p,return_tensors="pt").input_ids if p is not None else torch.tensor([[tok.eos_token_id]])
    torch.manual_seed(seed)
    kwargs=dict(max_new_tokens=limit,pad_token_id=tok.eos_token_id,do_sample=temp>0,attention_mask=torch.ones_like(ids))
    if temp>0:kwargs.update(temperature=temp,top_k=50)
    z=model.generate(ids,**kwargs)[0,ids.shape[1]:].tolist()
    return dict(token_ids=z,text=tok.decode(z,skip_special_tokens=False),tokens=len(z),eos=bool(z and z[-1]==tok.eos_token_id),
        unique_token_fraction=len(set(z))/max(1,len(z)),dominant_token_fraction=max(collections.Counter(z).values(),default=0)/max(1,len(z)),
        adjacent_repeat_fraction=sum(a==b for a,b in zip(z,z[1:]))/max(1,len(z)-1))
@torch.inference_mode()
def evaluate(model,inputs,ref):
    zs=logits_for(model,inputs);n=hits=match=0;loss=kl=0.
    for z,r,x in zip(zs,ref,inputs):
        y=x[0,1:];n+=len(y)
        loss+=float(torch.nn.functional.cross_entropy(z,y,reduction="sum"))
        hits+=int((z.argmax(-1)==y).sum());match+=int((z.argmax(-1)==r.argmax(-1)).sum())
        kl+=float((r.softmax(-1)*(r.log_softmax(-1)-z.log_softmax(-1))).sum())
    return dict(eval_tokens=n,next_token_accuracy=hits/n,top1_agreement=match/n,nll=finite(loss/n),perplexity=finite(math.exp(min(700,loss/n))),mean_kl=finite(max(0.,kl/n)))
def main():
    ap=argparse.ArgumentParser();ap.add_argument("--prior",type=Path,required=True);ap.add_argument("--out",type=Path,default=Path("gpt2-more-tests"));args=ap.parse_args()
    torch.set_num_threads(min(4,os.cpu_count() or 1))
    prior=args.prior;out=args.out;out.mkdir(parents=True,exist_ok=False)
    layout=json.loads((prior/"layout.json").read_text());old=json.loads((prior/"report.json").read_text())
    assert layout["revision"]==REV and layout["source"]==REPO
    path=Path(snapshot_download(REPO,revision=REV,allow_patterns=["model.safetensors","config.json","generation_config.json","tokenizer.json","tokenizer_config.json","vocab.json","merges.txt"]))
    with (path/"model.safetensors").open("rb") as f:sha=hashlib.file_digest(f,"sha256").hexdigest()
    assert sha==layout["sha256"]==old["source_sha256"]
    model=AutoModelForCausalLM.from_pretrained(str(path),use_safetensors=True,local_files_only=True,trust_remote_code=False).float().eval()
    tok=AutoTokenizer.from_pretrained(str(path),local_files_only=True,trust_remote_code=False)
    named=list(model.named_parameters());params=[p for _,p in named];specs=layout["tensors"]
    assert [(n,list(p.shape)) for n,p in named]==[(s["name"],s["shape"]) for s in specs]
    assert model.get_input_embeddings().weight.data_ptr()==model.get_output_embeddings().weight.data_ptr()
    original=[p.detach().clone() for p in params]
    inputs=[tok(t,return_tensors="pt").input_ids for t in EVAL];ref=logits_for(model,inputs)
    report=dict(source_run=48439003379,source_artifact=16352846190,source_sha256=sha,revision=REV,method="restore saved coordinate checkpoints and reproduce original controls, no retraining; single unpadded prompt per generation with explicit attention mask",prompts=PROMPTS,extra_prompts=EXTRA,eval_text=EVAL,models=[])
    shutil.copyfile(__file__,out/"gpt2_more_tests.py")
    def run(label,weights,previous):
        install(params,weights)
        m=dict(label=label,metrics=evaluate(model,inputs,ref),samples=[])
        # Verify greedy output from original report, without silently changing weights.
        old_s=next(s for s in previous["samples"] if s["temperature"]==0)
        check=sample(model,tok,old_s["prompt"],0.,old_s["seed"],32)
        m["prior_check"]=dict(prompt=old_s["prompt"],matches=check["token_ids"]==old_s["token_ids"],expected_tokens=old_s["token_ids"],actual_tokens=check["token_ids"])
        print("MODEL",label,"REPRODUCTION",m["prior_check"]["matches"],"METRICS",json.dumps(m["metrics"]),flush=True)
        cases=[(cat,p,t,48,20261209+i) for i,(cat,p) in enumerate(PROMPTS) for t in (0.,.8)]
        cases += [(PROMPTS[i][0],PROMPTS[i][1],1.2,48,20261209+i) for i in (0,2,8,15,17,23)]
        cases += [(cat,p,t,96,30100+i) for i,(cat,p) in enumerate(EXTRA) for t in (0.,.8)]
        for i,(cat,p,t,limit,seed) in enumerate(cases):
            result=sample(model,tok,p,t,seed,limit)
            m["samples"].append(dict(category=cat,prompt=p,temperature=t,seed=seed,max_new_tokens=limit,**result))
            if (i+1)%10==0:print(label,i+1,"/",len(cases),flush=True)
        greedy=[s for s in m["samples"] if s["temperature"]==0 and s["max_new_tokens"]==48]
        m["summary"]=dict(generation_count=len(m["samples"]),unique_greedy_continuations=len({tuple(s["token_ids"]) for s in greedy}),greedy_prompt_count=len(greedy),greedy_mean_dominant_token_fraction=sum(s["dominant_token_fraction"] for s in greedy)/len(greedy),greedy_mean_adjacent_repeat_fraction=sum(s["adjacent_repeat_fraction"] for s in greedy)/len(greedy))
        report["models"].append(m);dump(out/"report.json",report);dump(out/(label+".json"),m)
        print("DONE",label,json.dumps(m["summary"]),flush=True)
    run("original",original,old["original"])
    net=Coord(len(specs));pred=None
    for step in CHECKPOINTS:
        net.load_state_dict(load_file(str(prior/f"step-{step:05d}"/"reconstructor.safetensors")),strict=True)
        pred=reconstruct(net,specs)
        prev=next(c["behavior"] for c in old["checkpoints"] if c["step"]==step)
        run(f"step-{step:05d}",pred,prev)
        if step!=CHECKPOINTS[-1]:del pred
    controls={c["label"]:c["behavior"] for c in old["controls"]}
    noise=noise_control(original,pred,specs,10000+CHECKPOINTS[-1])
    run("matched_tensor_rmse_noise",noise,controls["matched_tensor_rmse_noise"]);del noise
    means=[torch.full_like(w,s["mean"]) for w,s in zip(original,specs)]
    run("tensor_mean_only",means,controls["tensor_mean_only"]);del means
    partial={c["label"]:c["behavior"] for c in old["partial_replacements"]}
    for label,match in MASKS:
        mask=[match(s["name"]) for s in specs];assert any(mask)
        run(label,[b if m else a for a,b,m in zip(original,pred,mask)],partial[label])
    assert len(report["models"])==16
    print("ALL MODELS DONE",sum(len(m["samples"]) for m in report["models"]),"generations",flush=True)
if __name__=="__main__":main()
