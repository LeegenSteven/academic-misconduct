"""One E3 training + two full Dev units. Never resumes or runs Test."""
from __future__ import annotations
import argparse, csv, hashlib, importlib.metadata, json, os, platform, random, subprocess, sys
import tarfile, tempfile, traceback, zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
import e2_runtime as common  # frozen, hash-verified helper source retained from E2

require, sha, read, rows, write, stamp, safe = common.require, common.sha, common.read, common.rows, common.write, common.stamp, common.safe
unpack, checked_source, identity, metric_row, call = common.unpack, common.checked_source, common.identity, common.metric_row, common.call
PACKAGE = Path(sys.argv[0]).resolve()
MODEL = Path('/home/admire/models/Qwen3.8-27B')
RUN_BASE = Path('/home/admire/citation_integrity_member2/incoming/quality_v1_20261009')
LATEST = Path('/home/admire/mbio_e3_latest_20261121.txt')
PRE = Path('/home/admire/mbio_e3_preflight_latest_20261121.txt')


def csvrows(path):
    with Path(path).open(encoding='utf-8-sig', newline='') as f: return list(csv.DictReader(f))


def contract(source):
    checked_source(source)
    config = read(source/'experiment.json')
    original_i={str(x['claim_id']):x for x in rows(source/'provenance/train.inputs.jsonl')}
    original_g={str(x['claim_id']):x for x in rows(source/'provenance/train.gold.jsonl')}
    raw=csvrows(source/'provenance/gold_mapping-train.csv')
    require(len(raw)==2141 and len(original_i)==2141 and set(original_i)==set(original_g)=={x['claim_id'] for x in raw},'Original Train ID set differs')
    rng=random.Random(42); expected=[]
    for family,quota in [('SUPPORT',1499),('ETIQUETTE',428),('IRRELEVANT',214)]:
        pool=sorted([x for x in raw if (x['raw_label'] if x['raw_label'] in ('ETIQUETTE','IRRELEVANT') else 'SUPPORT')==family], key=lambda x:int(x['claim_id']))
        rng.shuffle(pool); selected=pool[:quota] if quota<=len(pool) else pool+pool[:quota-len(pool)]; copies=Counter()
        for row in selected:
            cid=row['claim_id'];copies[cid]+=1
            expected.append(dict(source_claim_id=cid,source_sample_id='sarol:train:'+cid,family=family,raw_label=row['raw_label'],project_label=row['project_label'],copy_index=str(copies[cid])))
    rng.shuffle(expected)
    for i,row in enumerate(expected,1):row.update(position=str(i),e3_claim_id=f'E3-{i:04}')
    sampling=csvrows(source/'inputs/e3_sampling.csv')
    require(sampling==expected,'Received E3 manifest is not exactly reproducible')
    inp=rows(source/'inputs/train_e3.inputs.jsonl');gold=rows(source/'inputs/train_e3.gold.jsonl')
    require(len(inp)==len(gold)==len(sampling)==2141,'E3 position count differs')
    for row,gg,s in zip(inp,gold,sampling):
        cid=s['source_claim_id'];tracking={'claim_id':s['e3_claim_id'],'source_claim_id':int(cid),'source_sample_id':s['source_sample_id'],'copy_index':int(s['copy_index']),'e3_position_zero_based':int(s['position'])-1}
        require(row=={**original_i[cid],**tracking} and gg=={**original_g[cid],**tracking},'E3 source content/label/provenance changed')
        require(original_g[cid]['source_sample_id']==s['source_sample_id'] and gg['label']==s['project_label'],'E3 Train provenance/raw mapping differs')
    require(Counter(g['label'] for g in gold)==config['class_counts'],'E3 class distribution differs')
    copies=Counter(s['source_sample_id'] for s in sampling)
    require(len(copies)==1946 and max(copies.values())==2 and sum(v-1 for v in copies.values())==195,'E3 repeated source counts differ')
    for name,h in config['original_inputs_sha256'].items():
        require(sha(source/('provenance' if name.startswith('train') else 'inputs')/name)==h,'Original input/gold hash changed')
    require(not config['test_run'] and config['new_training_configs']==1 and config['dev_evaluation_units']==2,'E3 experiment scope differs')
    return {'status':'E3_SOURCE_CONTRACT_PASS','train_positions':2141,'unique_sources':1946,'repeated_positions':195,'exact_reproduced_sampling_rows':2141,'class_counts':config['class_counts']}


def input_check(source, model):
    result=identity(source,model);result['source_contract']=contract(source)
    sys.path.insert(0,str(source/'code'))
    from transformers import AutoTokenizer
    from shared.route1_qwen38.data_contract import encode_assistant_record,load_records,load_gold
    tokenizer=AutoTokenizer.from_pretrained(model,local_files_only=True,trust_remote_code=True)
    template=hashlib.sha256(tokenizer.get_chat_template().encode()).hexdigest()
    require(template==read(source/'identities.json')['effective_chat_template_sha256'],'Effective tokenizer template differs')
    lengths={};counts={}
    for split,prefix,count in [('train','train_e3',2141),('dev','dev',316)]:
        ip=source/f'inputs/{prefix}.inputs.jsonl';gp=source/f'inputs/{prefix}.gold.jsonl'
        records=load_records(ip,load_gold(gp,split=split))
        require(len(records)==count,'Input count differs')
        require([str(x['claim_id']) for x in rows(ip)]==[str(x['claim_id']) for x in rows(gp)],'Input/gold order differs')
        counts[split]=dict(Counter(x['label'] for x in records));lens=[]
        for record in records:
            if split=='train':
                enc=encode_assistant_record(record,tokenizer,5120)
                require(enc['labels'][0]==-100,'Unexpected first-position supervised label')
                lens.append({'claim_id':record['claim_id'],'tokens':len(enc['input_ids']),'supervised_tokens':sum(v!=-100 for v in enc['labels'])})
            else:
                messages=[{'role':'system','content':record['system_prompt']},{'role':'user','content':record['user_prompt']}]
                prompt=tokenizer.apply_chat_template(messages,tokenize=False,add_generation_prompt=True,enable_thinking=False)
                n=len(tokenizer(prompt,add_special_tokens=False,truncation=False)['input_ids'])
                require(n+512<=5120,'Overlength Dev '+record['claim_id'])
                lens.append({'claim_id':record['claim_id'],'input_tokens':n,'total_budget':n+512})
        lengths[split]=lens
    require(counts['train']=={'ACCURATE':1211,'NOT_ACCURATE':716,'IRRELEVANT':214},'E3 class counts differ')
    require(counts['dev']=={'ACCURATE':191,'NOT_ACCURATE':101,'IRRELEVANT':24},'Dev class counts differ')
    common.raw_mapping(source)
    tokens=[x['supervised_tokens'] for x in lengths['train']]
    windows=[sum(tokens[i:i+16]) for i in range(0,2141,16)]
    import torch
    require(not torch.cuda.is_initialized(),'CPU check initialized CUDA')
    return {**result,'status':'E3_INPUTS_PASS','train_records':2141,'train_supervised_tokens':sum(tokens),
        'window_effective_tokens':windows,'tail_microbatches':13,'tail_tokens':windows[-1],
        'dev_records':316,'class_counts':counts,'lengths':lengths,'effective_template_sha256':template,
        'model_loaded':False,'cuda_initialized':False}


def preflight(args):
    os.environ.update(CUDA_VISIBLE_DEVICES='',TOKENIZERS_PARALLELISM='false',HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1')
    output=args.output_dir or Path('/home/admire')/('mbio_e3_preflight_'+stamp())
    output.mkdir(parents=True,exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='mbio_e3_pre_') as td:
        source=Path(td);unpack(source)
        result=identity(source,args.model_path,server=not args.local_inputs_only)
        result['input_check']=input_check(source,args.model_path)
        env=dict(os.environ);env['PYTHONPATH']=str(source/'code')+os.pathsep+env.get('PYTHONPATH','')
        cmd=[sys.executable,str(source/'code/check_mbio_e3_20261121.py'),str(output/'cpu_implementation_check.json')]
        with (output/'cpu_implementation_check.log').open('w',encoding='utf-8') as log:
            subprocess.run(cmd,env=env,stdout=log,stderr=subprocess.STDOUT,check=True)
        result['cpu_implementation_check']=read(output/'cpu_implementation_check.json')
        result.update(status='LOCAL_CPU_CHECK_PASS_NOT_SERVER_READY' if args.local_inputs_only else 'E3_A100_CPU_PREFLIGHT_PASS',
                      package_sha256=sha(PACKAGE),completed_utc=datetime.now(timezone.utc).isoformat(),
                      formal_train_or_dev_run=False,model_loaded=False,GPU_used=False)
        checked_source(source);write(output/'preflight.json',result)
    if not args.local_inputs_only:PRE.write_text(str(output/'preflight.json')+'\n',encoding='utf-8')
    print(result['status'],f'train=2141 supervised_tokens={result["input_check"]["train_supervised_tokens"]} dev=316 receipt={output / "preflight.json"}',flush=True)


def summarize(source, output):
    checked_source(source);contract(source);sys.path.insert(0,str(source/'code'))
    config=read(source/'experiment.json');baseline={str(s):metric_row(source,rows(source/f'baseline/ckpt{s}.jsonl'))[0] for s in (100,134)}
    td=output/'sampling/train';trace=rows(td/'loss_windows.jsonl');tokenized=read(td/'tokenized_input_receipt.json');pre=read(output/'preflight.json')['input_check']
    require([x['microbatches'] for x in trace]==[16]*133+[13],'E3 full/tail windows differ')
    require([x['effective_tokens'] for x in trace]==tokenized['window_effective_tokens']==pre['window_effective_tokens'],'E3 training/preflight actual denominators differ')
    details=[m for x in trace for m in x['microbatches_detail']]
    require([m['e3_position_zero_based'] for m in details]==list(range(2141)),'E3 actual traversal differs')
    require([m['supervised_tokens'] for m in details]==tokenized['position_token_counts']==[x['supervised_tokens'] for x in pre['lengths']['train']],'E3 per-position supervised tokens differ')
    require(all(m['weight']==1.0 for m in details),'E3 nonunit loss weight found')
    for window in trace:
        require(window['loss_denominator']==window['effective_tokens']==sum(m['supervised_tokens'] for m in window['microbatches_detail']),'Invalid E3 denominator')
        require(all(m['window_effective_tokens']==window['effective_tokens'] for m in window['microbatches_detail']),'E3 microbatch denominator differs')
    tc=read(td/'training_config.json')
    require(tc['na_weight']==1.0 and tc['train_sampling_strategy']=='sequential' and tc['manifest_order_executed_exactly'],'E3 trained configuration differs')
    require(tc['input_sha256']==sha(source/'inputs/train_e3.inputs.jsonl') and tc['gold_sha256']==sha(source/'inputs/train_e3.gold.jsonl'),'E3 trained inputs differ')
    weights={}
    for cp in ['checkpoint-100','checkpoint-134','final_adapter']:
        weights[cp]={}
        for name in ['adapter_config.json','adapter_model.safetensors','tokenizer.json','tokenizer_config.json','chat_template.jinja']:
            p=td/cp/name;required=name in ('adapter_config.json','adapter_model.safetensors') or (cp=='final_adapter' and name in ('tokenizer.json','tokenizer_config.json'))
            require(p.is_file() or not required,'Required adapter/tokenizer missing: '+str(p))
            weights[cp][name]={'present':p.is_file(),'required':required,'server_path':str(p)}
            if p.is_file():weights[cp][name].update(sha256=sha(p),bytes=p.stat().st_size)
    require(weights['checkpoint-134']['adapter_model.safetensors']['sha256']==weights['final_adapter']['adapter_model.safetensors']['sha256'],'Final adapter and checkpoint134 differ')
    for stem in ['train','dev100','dev134']:
        require((output/f'sampling/{stem}.run.exit_code.txt').read_text().strip()=='0','Stage exit nonzero or missing')
    units=[];changes=[]
    for step in (100,134):
        require(read(td/f'checkpoint-{step}/trainer_state.json')['global_step']==step,'Checkpoint step differs')
        stage=output/f'sampling/dev_ckpt{step}';name=f'Mbio_E3_sampling_ckpt{step}';pp=stage/f'{name}_dev_predictions.jsonl'
        preds=rows(pp);r,m=metric_row(source,preds);stored=read(stage/f'{name}_dev_metrics.json')
        require(all(stored[k]==v for k,v in m.items()),'Stored Dev metrics differ from recomputation')
        require(stored['prediction_sha256']==sha(pp),'Dev prediction SHA differs')
        require(stored['inputs_sha256']==sha(source/'inputs/dev.inputs.jsonl') and stored['gold_sha256']==sha(source/'inputs/dev.gold.jsonl'),'Dev source identity differs')
        require(stored['split']=='dev' and stored['max_length']==5120 and stored['max_new_tokens']==512 and stored['enable_thinking'] is False,'Dev inference configuration differs')
        flags={k:(r[k]==v if k=='invalid_count' else r[k]>=v) for k,v in config['suggested_gates_not_final'].items()}
        b=baseline[str(step)]
        units.append({'config':'sampling_70_20_10','checkpoint':step,**r,
            'delta_macro_f1_same_checkpoint':r['macro_f1']-b['macro_f1'],'delta_na_recall_same_checkpoint':r['na_recall']-b['na_recall'],
            'beats_same_checkpoint_F1_and_NA':r['macro_f1']>b['macro_f1'] and r['na_recall']>b['na_recall'],
            'beats_historical_F1_and_NA_frontier':r['macro_f1']>baseline['134']['macro_f1'] and r['na_recall']>baseline['100']['na_recall'],
            'suggested_gates_exact_unrounded':flags,'all_suggested_gates_met':all(flags.values())})
        old={str(x['claim_id']):x for x in rows(source/f'baseline/ckpt{step}.jsonl')}
        for p in preds:
            cid=str(p['claim_id']);changes.append({'config':'sampling_70_20_10','checkpoint':step,'split':'sarol:dev','claim_id':cid,'gold':p['gold'],
                'baseline_prediction_same_step':old[cid]['pred'],'new_prediction':p['pred'],'changed':old[cid]['pred']!=p['pred'],'correct':p['pred']==p['gold'],
                'failure_reason':'invalid_output' if p['pred']=='INVALID' else 'gold_label_mismatch_cause_not_adjudicated' if p['pred']!=p['gold'] else ''})
    with (output/'per_record_dev_comparison.csv').open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=list(changes[0]));writer.writeheader();writer.writerows(changes)
    write(output/'adapter_artifacts.json',weights)
    write(output/'summary.json',{'status':'E3_ONE_CONFIG_TWO_DEV_UNITS_COMPLETE','training_configs':1,'dev_units':2,'prediction_records':632,
        'dev_unique_records':316,'units':units,'baseline_dev':baseline,'test_run':False,'selected_final_model':None,
        'six_gates_status':'suggested_not_final; exact unrounded comparisons','final_path_decision':'pending_comparison_basis_confirmation',
        'training_supervised_tokens':pre['train_supervised_tokens'],'tail_tokens':trace[-1]['effective_tokens'],
        'next_experiment_auto_started':False,'weights_in_compact_return':False,
        'checkpoint_tokenizers_optional':True,'complete_weights_remain_on_server':True})


def run(args):
    output=args.output_dir;source=output/'source';status={'status':'running','pid':os.getpid(),'completed_stages':[],'test_run':False}
    try:
        p=read(output/'preflight.json');require(p['status']=='E3_A100_CPU_PREFLIGHT_PASS' and p['package_sha256']==sha(PACKAGE),'Missing/different E3 server preflight')
        source.mkdir();unpack(source);identity(source,args.model_path,server=True);contract(source)
        env=dict(os.environ);env.update(PYTHONPATH=str(source/'code'),CUDA_VISIBLE_DEVICES=str(args.gpu),TOKENIZERS_PARALLELISM='false',PYTHONUNBUFFERED='1',HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1')
        write(output/'experiment.json',read(source/'experiment.json'));folder=output/'sampling';folder.mkdir();train=folder/'train'
        status['current_stage']='sampling_train';write(output/'status.json',status)
        cmd=[sys.executable,str(source/'code/cmj/train_mbio_e3_20261121.py'),'--model-path',str(args.model_path),'--inputs',str(source/'inputs/train_e3.inputs.jsonl'),'--gold',str(source/'inputs/train_e3.gold.jsonl'),'--max-length','5120','--epochs','1','--na-weight','1.0','--output-dir',str(train)]
        write(folder/'training_request.json',{'command':cmd,'initialization':'fresh_official_base','seed':42,'manifest_order':'sequential_after_received_final_shuffle'})
        call(cmd,folder/'train.run.log',env);status['completed_stages'].append('sampling_train');checked_source(source)
        for step in (100,134):
            adapter=train/f'checkpoint-{step}';require(read(adapter/'trainer_state.json')['global_step']==step,'Checkpoint step differs')
            stage=folder/f'dev_ckpt{step}';require(not stage.exists(),'Dev directory already exists');name=f'Mbio_E3_sampling_ckpt{step}'
            status['current_stage']='sampling_dev'+str(step);write(output/'status.json',status)
            cmd=[sys.executable,str(source/'code/eval_seed42.py'),'--model-path',str(args.model_path),'--adapter',str(adapter),'--inputs',str(source/'inputs/dev.inputs.jsonl'),'--gold',str(source/'inputs/dev.gold.jsonl'),'--split','dev','--model-name',name,'--output-dir',str(stage),'--max-length','5120','--max-new-tokens','512']
            write(folder/f'dev{step}_request.json',{'command':cmd,'seed':42});call(cmd,folder/f'dev{step}.run.log',env)
            status['completed_stages'].append('sampling_dev'+str(step));checked_source(source)
        summarize(source,output)
        status.update(status='completed',finished_utc=datetime.now(timezone.utc).isoformat(),training_configs=1,dev_units=2,prediction_records=632)
        write(output/'status.json',status);common.archive_output(output)
    except Exception as e:
        status.update(status='failed',error=repr(e));write(output/'status.json',status);traceback.print_exc();raise


def launch(args):
    require(platform.system()=='Linux','Launch is A100 Linux only')
    require(args.gpu is not None and args.gpu>=0,'Specify one physical GPU')
    require(not LATEST.exists(),'An E3 run is already registered: inspect status/logs; do not restart or overwrite')
    receipt=args.receipt or Path(PRE.read_text(encoding='utf-8').strip());p=read(receipt)
    require(p['status']=='E3_A100_CPU_PREFLIGHT_PASS' and p['package_sha256']==sha(PACKAGE),'Server CPU preflight/package differs')
    require(p['model_path']==str(args.model_path.resolve()),'Model path changed since preflight')
    with tempfile.TemporaryDirectory(prefix='e3_launch_') as td:
        source=Path(td);unpack(source);current=identity(source,args.model_path,server=True);contract(source)
    require(current['versions']==p['versions'],'Runtime changed after preflight')
    inventory=subprocess.check_output(['nvidia-smi','--query-gpu=index,name,memory.used,memory.free,utilization.gpu','--format=csv'],text=True)
    require(any(line.split(',')[0].strip()==str(args.gpu) for line in inventory.splitlines()[1:]),'GPU index absent')
    output=RUN_BASE/('mbio_e3_'+stamp());output.mkdir(parents=True,exist_ok=False)
    write(output/'preflight.json',p)
    write(output/'launch_request.json',{'gpu':args.gpu,'gpu_inventory':inventory,'package_sha256':sha(PACKAGE),'model_path':str(args.model_path),
        'automatic_retry':False,'shared_gpu_isolation_guaranteed':False,'resource_guard':'no fixed 35000MiB requirement; OOM stops and preserves logs'})
    cmd=[sys.executable,'-u',str(PACKAGE),'_run','--gpu',str(args.gpu),'--model-path',str(args.model_path),'--output-dir',str(output)]
    write(output/'status.json',{'status':'launching','command':cmd})
    with LATEST.open('x',encoding='utf-8') as f:f.write(str(output)+'\n')
    with (output/'launcher.log').open('w',encoding='utf-8') as log:
        process=subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
    print(f'E3_PID={process.pid}\nOUTPUT_DIR={output}\nLOG={output / "launcher.log"}',flush=True)


def status(args):
    output=args.output_dir or Path(LATEST.read_text(encoding='utf-8').strip())
    print(json.dumps(read(output/'status.json'),ensure_ascii=False,indent=2))
    logs=sorted(output.glob('sampling/*.run.log'),key=lambda p:p.stat().st_mtime)
    if logs:print('STAGE_LOG='+str(logs[-1]));print('\n'.join(logs[-1].read_text(encoding='utf-8',errors='replace').splitlines()[-8:]))
    print('OUTPUT_DIR='+str(output));print('RETURN_READY='+str(Path(str(output)+'.tar.gz.sha256').is_file()))


def verify_return(args):
    archive=args.archive;expected=Path(str(archive)+'.sha256').read_text(encoding='ascii').split()[0]
    require(sha(archive)==expected,'Archive download hash differs')
    with tarfile.open(archive,'r:gz') as t:
        ms=t.getmembers();names=[m.name for m in ms]
        require(len(names)==len(set(names)) and all(m.isfile() for m in ms),'Duplicate/nonfile return member')
        for n in names:safe(n)
        roots={PurePosixPath(n).parts[0] for n in names};require(len(roots)==1,'Multiple return roots');root=roots.pop()
        manifest=json.load(t.extractfile(root+'/return_manifest.json'))
        require(set(names)=={root+'/'+n for n in manifest}|{root+'/return_manifest.json'},'Return member set differs')
        for n,h in manifest.items():require(hashlib.sha256(t.extractfile(root+'/'+n).read()).hexdigest()==h,'Return content differs: '+n)
        state=json.load(t.extractfile(root+'/status.json'));summary=json.load(t.extractfile(root+'/summary.json'))
        require(state['status']=='completed' and summary['prediction_records']==632 and len(summary['units'])==2 and not summary['test_run'],'Incomplete/wrong E3 return')
        expected_sources=unpack()
        for n,h in expected_sources.items():require(manifest.get('source/'+n)==h,'Returned frozen source differs: '+n)
    print(f'DOWNLOAD_AND_CONTENT_SHA256_OK files={len(manifest)} training_configs=1 dev_units=2 predictions=632')


def main():
    p=argparse.ArgumentParser();p.add_argument('action',choices=['verify','preflight','launch','status','verify-return','_run'])
    p.add_argument('--model-path',type=Path,default=MODEL);p.add_argument('--output-dir',type=Path)
    p.add_argument('--receipt',type=Path);p.add_argument('--gpu',type=int);p.add_argument('--archive',type=Path)
    p.add_argument('--local-inputs-only',action='store_true');args=p.parse_args()
    if args.action=='verify':
        with tempfile.TemporaryDirectory(prefix='e3_verify_') as td:
            source=Path(td);m=unpack(source);contract(source)
        print(f'E3_PACKAGE_VERIFIED files={len(m)} positions=2141 unique=1946 repeats=195 model_loaded=false')
    elif args.action=='preflight':preflight(args)
    elif args.action=='launch':launch(args)
    elif args.action=='status':status(args)
    elif args.action=='verify-return':verify_return(args)
    else:run(args)


if __name__=='__main__':main()
