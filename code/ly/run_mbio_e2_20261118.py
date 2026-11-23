"""Self-contained E2: CPU preflight -> two fresh training runs -> full Dev only."""
from __future__ import annotations
import argparse, csv, hashlib, importlib.metadata, json, os, platform, subprocess, sys
import tarfile, tempfile, traceback, zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

PACKAGE=Path(sys.argv[0]).resolve()
MODEL=Path('/home/admire/models/Qwen3.8-27B')
RUN_BASE=Path('/home/admire/citation_integrity_member2/incoming/quality_v1_20261009')
LATEST=Path('/home/admire/mbio_e2_latest_20261118.txt')
PRE=Path('/home/admire/mbio_e2_preflight_latest_20261118.txt')

def require(ok,message):
    if not ok:raise ValueError(message)
def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
    return h.hexdigest()
def read(path):return json.loads(Path(path).read_text(encoding='utf-8'))
def rows(path):return [json.loads(x) for x in Path(path).read_text(encoding='utf-8').splitlines() if x.strip()]
def write(path,obj):
    path=Path(path); temp=path.with_suffix(path.suffix+'.tmp')
    temp.write_text(json.dumps(obj,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');temp.replace(path)
def stamp():return datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ')
def safe(name):
    p=PurePosixPath(name)
    require(not p.is_absolute() and '..' not in p.parts and '\\' not in name and ':' not in name,'Unsafe member path')
    return p
def unpack(dest=None):
    with zipfile.ZipFile(PACKAGE) as z:
        m=json.loads(z.read('package_manifest.json'))
        require(len(z.namelist())==len(set(z.namelist())),'Duplicate package members')
        require(set(z.namelist())==set(m)|{'package_manifest.json'},'Package members differ')
        for name,digest in m.items():
            safe(name); b=z.read(name)
            require(hashlib.sha256(b).hexdigest()==digest,'Package hash differs: '+name)
            if dest is not None:
                target=Path(dest)/name;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(b)
        if dest is not None:write(Path(dest)/'package_manifest.json',m)
    return m
def checked_source(source):
    for name,digest in read(source/'package_manifest.json').items():
        require(sha(source/name)==digest,'Extracted source changed: '+name)

def identity(source,model,server=False):
    ident=read(source/'identities.json');actual={}
    for name,digest in ident['model_metadata'].items():
        if name=='chat_template.jinja' and not (model/name).exists():continue
        actual[name]=sha(model/name);require(actual[name]==digest,'Model metadata differs: '+name)
    result={'model_metadata_sha256':actual,'model_path':str(model.resolve())}
    if server:
        require(platform.system()=='Linux' and platform.python_version()=='3.13.12','Expected A100 Python 3.13.12 on Linux')
        versions={k:importlib.metadata.version(k) for k in ident['versions']}
        for k,v in versions.items():require(v.split('+')[0]==ident['versions'][k],'Version differs: '+k+' '+v)
        index=read(model/'model.safetensors.index.json')
        names=set(index['weight_map'].values())
        require(names==set(ident['model_shards']) and len(names)==18,'Model shard set differs')
        sizes={n:(model/n).stat().st_size for n in names}
        require(sizes==ident['model_shards'],'Model shard size differs')
        require(sha(model/'generation_config.json')==ident['generation_config_sha256'],'Generation config differs from E4/E5')
        result.update(versions=versions,python=platform.python_version(),model_shards=sizes,
            generation_config_sha256=ident['generation_config_sha256'],
            shard_check='presence and byte sizes against prior E4/E5; full weight hashes not repeated')
    return result

def input_check(source,model):
    result=identity(source,model)
    sys.path.insert(0,str(source/'code'))
    from transformers import AutoTokenizer
    from shared.route1_qwen38.data_contract import encode_assistant_record, load_records, load_gold
    tokenizer=AutoTokenizer.from_pretrained(model,local_files_only=True,trust_remote_code=True)
    template=hashlib.sha256(tokenizer.get_chat_template().encode()).hexdigest()
    require(template==read(source/'identities.json')['effective_chat_template_sha256'],'Effective template differs')
    lengths={};distributions={}
    for split,count in [('train',2141),('dev',316)]:
        ip=source/f'inputs/{split}.inputs.jsonl';gp=source/f'inputs/{split}.gold.jsonl'
        original=rows(ip);gold=rows(gp)
        ids=[str(r['claim_id']) for r in original]
        require(len(ids)==count and len(set(ids))==count,'Split count/unique IDs differ')
        require(ids==[str(r['claim_id']) for r in gold],'Input/gold order differs')
        records=load_records(ip,load_gold(gp,split=split))
        counts={};lens=[]
        for record in records:
            label=record['label'];counts[label]=counts.get(label,0)+1
            if split=='train':
                encoded=encode_assistant_record(record,tokenizer,5120)
                require(encoded['labels'][0]==-100,'Position zero target')
                lens.append({'claim_id':str(record['claim_id']),'tokens':len(encoded['input_ids']),
                             'supervised_tokens':sum(x!=-100 for x in encoded['labels'])})
            else:
                messages=[{'role':'system','content':record['system_prompt']},{'role':'user','content':record['user_prompt']}]
                prompt=tokenizer.apply_chat_template(messages,tokenize=False,add_generation_prompt=True,enable_thinking=False)
                n=len(tokenizer(prompt,add_special_tokens=False,truncation=False)['input_ids'])
                require(n+512<=5120,'Overlength Dev: '+str(record['claim_id']))
                lens.append({'claim_id':str(record['claim_id']),'input_tokens':n,'total_budget':n+512})
        lengths[split]=lens;distributions[split]=counts
    require(distributions['train']=={'ACCURATE':1368,'NOT_ACCURATE':630,'IRRELEVANT':143},'Train labels differ')
    require(distributions['dev']=={'ACCURATE':191,'NOT_ACCURATE':101,'IRRELEVANT':24},'Dev labels differ')
    require(sum(r['supervised_tokens'] for r in lengths['train'])==20042,'Train supervised tokens differ')
    mapping=raw_mapping(source)
    require(sum(r['raw_label']=='ETIQUETTE' for r in mapping.values())==40,'ETIQUETTE Dev count differs')
    import torch
    require(not torch.cuda.is_initialized(),'CPU check initialized CUDA')
    return {**result,'status':'E2_INPUTS_PASS','effective_template_sha256':template,
        'train_records':2141,'train_supervised_tokens':20042,'dev_records':316,'class_counts':distributions,
        'lengths':lengths,'model_loaded':False,'cuda_initialized':False}

def raw_mapping(source):
    with (source/'inputs/gold_mapping-dev.csv').open(encoding='utf-8-sig',newline='') as f:m=list(csv.DictReader(f))
    require(len(m)==316 and len({r['claim_id'] for r in m})==316,'Raw mapping unique Dev IDs differ')
    result={r['claim_id']:r for r in m};gold=rows(source/'inputs/dev.gold.jsonl')
    require(set(result)=={str(r['claim_id']) for r in gold},'Raw mapping Dev ID set differs')
    require(all(result[str(r['claim_id'])]['project_label']==r['label'] for r in gold),'Raw mapping labels differ')
    return result

def preflight(args):
    os.environ['CUDA_VISIBLE_DEVICES']='';os.environ['TOKENIZERS_PARALLELISM']='false'
    output=args.output_dir or Path('/home/admire')/('mbio_e2_preflight_'+stamp())
    output.mkdir(parents=True,exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='mbio_e2_pre_') as temp:
        source=Path(temp);unpack(source)
        result=identity(source,args.model_path,server=not args.local_inputs_only)
        result['input_check']=input_check(source,args.model_path)
        env=dict(os.environ);env['PYTHONPATH']=str(source/'code')+os.pathsep+env.get('PYTHONPATH','')
        command=[sys.executable,str(source/'code/check_mbio_e2_loss_20261118.py'),str(output/'cpu_implementation_check.json')]
        with (output/'cpu_implementation_check.log').open('w',encoding='utf-8') as log:
            subprocess.run(command,env=env,stdout=log,stderr=subprocess.STDOUT,check=True)
        result['cpu_implementation_check']=read(output/'cpu_implementation_check.json')
        result.update(status='LOCAL_CPU_CHECK_PASS_NOT_SERVER_READY' if args.local_inputs_only else 'E2_A100_CPU_PREFLIGHT_PASS',
                      package_sha256=sha(PACKAGE),completed_utc=datetime.now(timezone.utc).isoformat(),
                      formal_train_or_dev_run=False,model_loaded=False,GPU_used=False)
        write(output/'preflight.json',result)
    if not args.local_inputs_only:PRE.write_text(str(output/'preflight.json')+'\n',encoding='utf-8')
    print(result['status'],f'train=2141 supervised_tokens=20042 dev=316 receipt={output / "preflight.json"}',flush=True)

def call(command,log_path,env):
    print('START',log_path,flush=True)
    with log_path.open('w',encoding='utf-8') as log:
        result=subprocess.run(command,env=env,stdout=log,stderr=subprocess.STDOUT)
    log_path.with_suffix('.exit_code.txt').write_text(str(result.returncode)+'\n',encoding='ascii')
    require(result.returncode==0,'Stage failed; preserved log: '+str(log_path))
    print('DONE',log_path,flush=True)

def metric_row(source,predictions):
    from shared.route1_qwen38.data_contract import compute_metrics,parse_label
    gold=rows(source/'inputs/dev.gold.jsonl');mapping=raw_mapping(source)
    require([str(r['claim_id']) for r in predictions]==[str(r['claim_id']) for r in gold],'Dev predictions incomplete or reordered')
    for p,g in zip(predictions,gold):
        require(p['gold']==g['label'] and p['pred']==parse_label(p['raw_output']),'Prediction parse/gold differs')
        require(p.get('retry_count',0)==0,'Unexpected retries')
    metrics=compute_metrics([p['pred'] for p in predictions],[g['label'] for g in gold])
    def subgroup(kind):
        subset=[p for p in predictions if p['gold']=='NOT_ACCURATE' and (mapping[str(p['claim_id'])]['raw_label']=='ETIQUETTE')==kind]
        return sum(p['pred']==p['gold'] for p in subset),len(subset)
    ec,en=subgroup(True);nc,nn=subgroup(False)
    require(en==40 and nn==61,'NA subgroups differ')
    result={'macro_f1':metrics['macro_f1'],'na_recall':metrics['per_class']['NOT_ACCURATE']['recall'],
        'etiquette_recall':ec/en,'etiquette_correct':ec,'etiquette_total':en,
        'non_etiquette_na_recall':nc/nn,'non_etiquette_na_correct':nc,'non_etiquette_na_total':nn,
        'accurate_recall':metrics['per_class']['ACCURATE']['recall'],'invalid_count':metrics['invalid_count'],
        'correct':metrics['correct'],'total':metrics['total']}
    return result,metrics

def summarize(source,output):
    sys.path.insert(0,str(source/'code'))
    config=read(source/'experiment.json');baseline={}
    for step in (100,134):baseline[str(step)]=metric_row(source,rows(source/f'baseline/ckpt{step}.jsonl'))[0]
    units=[];changes=[];weights={}
    for key in ['w15','w20']:
        td=output/key/'train';trace=rows(td/'loss_windows.jsonl')
        require(len(trace)==134 and [r['microbatches'] for r in trace]==[16]*133+[13],'Training window audit differs')
        require(sum(r['effective_tokens'] for r in trace)==20042,'Training target total differs')
        weights[key]={}
        for cp in ['checkpoint-100','checkpoint-134','final_adapter']:
            weights[key][cp]={n:{'sha256':sha(td/cp/n),'bytes':(td/cp/n).stat().st_size,'server_path':str(td/cp/n)}
                             for n in ['adapter_config.json','adapter_model.safetensors','tokenizer.json']}
        require(weights[key]['checkpoint-134']['adapter_model.safetensors']['sha256']==weights[key]['final_adapter']['adapter_model.safetensors']['sha256'],'Final adapter differs from checkpoint-134')
        for step in (100,134):
            stage=output/key/f'dev_ckpt{step}';name=f'Mbio_E2_{key}_ckpt{step}'
            pp=stage/f'{name}_dev_predictions.jsonl';preds=rows(pp)
            r,m=metric_row(source,preds);stored=read(stage/f'{name}_dev_metrics.json')
            require(all(stored[k]==v for k,v in m.items()),'Metrics recomputation differs')
            require(stored['prediction_sha256']==sha(pp),'Prediction hash differs')
            require(stored['inputs_sha256']==sha(source/'inputs/dev.inputs.jsonl') and stored['gold_sha256']==sha(source/'inputs/dev.gold.jsonl'),'Evaluated input/gold differs')
            require(stored['split']=='dev' and stored['max_length']==5120 and stored['max_new_tokens']==512 and stored['enable_thinking'] is False,'Evaluation settings differ')
            flags={k:(r[k]==v if k=='invalid_count' else r[k]>=v) for k,v in config['suggested_gates_not_final'].items()}
            units.append({'config':key,'na_weight':1.5 if key=='w15' else 2.0,'checkpoint':step,**r,
                'suggested_gates_exact_unrounded':flags,'all_suggested_gates_met':all(flags.values()),
                'beats_historical_F1_and_NA_frontier':r['macro_f1']>baseline['134']['macro_f1'] and r['na_recall']>baseline['100']['na_recall']})
            old={str(x['claim_id']):x for x in rows(source/f'baseline/ckpt{step}.jsonl')}
            for p in preds:
                cid=str(p['claim_id']);changes.append({'config':key,'checkpoint':step,'split':'sarol:dev','claim_id':cid,
                    'gold':p['gold'],'baseline_prediction_same_step':old[cid]['pred'],'new_prediction':p['pred'],
                    'changed':old[cid]['pred']!=p['pred'],'correct':p['pred']==p['gold'],
                    'failure_reason':'invalid_output' if p['pred']=='INVALID' else 'gold_label_mismatch_cause_not_adjudicated' if p['pred']!=p['gold'] else ''})
    with (output/'per_record_dev_comparison.csv').open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(changes[0]));w.writeheader();w.writerows(changes)
    write(output/'adapter_artifacts.json',weights)
    summary={'status':'E2_TWO_CONFIGS_FOUR_DEV_UNITS_COMPLETE','units':units,'baseline_dev':baseline,
        'training_configs':2,'prediction_records':len(changes),'dev_unique_records':316,'test_run':False,
        'selected_final_model':None,'six_gates_status':'suggested_not_final; comparisons use exact unrounded values',
        'rounding_note':'56/101 is below 0.5545 and historical F1 0.596966 is below 0.5970; no rounding-based acceptance.',
        'next_experiment_auto_started':False,'weights_in_compact_return':False,
        'compact_return_excludes':'adapter tensors, optimizer/scheduler/RNG binaries and duplicate saved tokenizer.json; originals remain in server training folders, adapter/tokenizer hashes recorded'}
    write(output/'summary.json',summary)

def archive_output(output):
    sys.stdout.flush();sys.stderr.flush()
    log=output/'launcher.log'
    if log.exists():(output/'launcher_snapshot.log').write_bytes(log.read_bytes())
    excluded={'.safetensors','.pt','.pth','.bin','.pyc'}
    selected=[p for p in output.rglob('*') if p.is_file() and p.suffix not in excluded and '__pycache__' not in p.parts and p.name not in ['launcher.log','return_manifest.json','tokenizer.json']]
    m={p.relative_to(output).as_posix():sha(p) for p in selected};write(output/'return_manifest.json',m)
    archive=Path(str(output)+'.tar.gz')
    with tarfile.open(archive,'x:gz') as t:
        for name in sorted(m):t.add(output/name,arcname=output.name+'/'+name,recursive=False)
        t.add(output/'return_manifest.json',arcname=output.name+'/return_manifest.json',recursive=False)
    Path(str(archive)+'.sha256').write_text(sha(archive)+'  '+archive.name+'\n',encoding='ascii')
    print('RETURN_ARCHIVE='+str(archive),flush=True)

def run(args):
    output=args.output_dir;source=output/'source';status={'status':'running','pid':os.getpid(),'completed_stages':[],'test_run':False}
    try:
        source.mkdir();unpack(source);identity(source,args.model_path,server=True)
        env=dict(os.environ);env.update(PYTHONPATH=str(source/'code'),CUDA_VISIBLE_DEVICES=str(args.gpu),TOKENIZERS_PARALLELISM='false',PYTHONUNBUFFERED='1',HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1')
        write(output/'experiment.json',read(source/'experiment.json'))
        for key,weight in [('w15','1.5'),('w20','2.0')]:
            folder=output/key;folder.mkdir();train=folder/'train'
            status['current_stage']=key+'_train';write(output/'status.json',status)
            cmd=[sys.executable,str(source/'code/cmj/train_mbio_e2_20261118.py'),'--model-path',str(args.model_path),
                 '--inputs',str(source/'inputs/train.inputs.jsonl'),'--gold',str(source/'inputs/train.gold.jsonl'),
                 '--max-length','5120','--epochs','1','--na-weight',weight,'--output-dir',str(train)]
            write(folder/'training_request.json',{'command':cmd,'initialization':'fresh_official_base','seed':42})
            call(cmd,folder/'train.run.log',env);status['completed_stages'].append(key+'_train')
            for step in [100,134]:
                adapter=train/f'checkpoint-{step}'
                require(read(adapter/'trainer_state.json')['global_step']==step,'Checkpoint step missing/different')
                stage=folder/f'dev_ckpt{step}';require(not stage.exists(),'Dev output already exists')
                name=f'Mbio_E2_{key}_ckpt{step}';status['current_stage']=key+'_dev'+str(step);write(output/'status.json',status)
                cmd=[sys.executable,str(source/'code/eval_seed42.py'),'--model-path',str(args.model_path),'--adapter',str(adapter),
                     '--inputs',str(source/'inputs/dev.inputs.jsonl'),'--gold',str(source/'inputs/dev.gold.jsonl'),
                     '--split','dev','--model-name',name,'--output-dir',str(stage),'--max-length','5120','--max-new-tokens','512']
                write(folder/f'dev{step}_request.json',{'command':cmd,'seed':42})
                call(cmd,folder/f'dev{step}.run.log',env);status['completed_stages'].append(key+'_dev'+str(step))
            checked_source(source)
        summarize(source,output)
        status.update(status='completed',finished_utc=datetime.now(timezone.utc).isoformat(),training_configs=2,dev_units=4,prediction_records=1264)
        write(output/'status.json',status);archive_output(output)
    except Exception as e:
        status.update(status='failed',error=repr(e));write(output/'status.json',status);traceback.print_exc()
        # No automatic retry, deletion, resume, or progression after failed stages.
        raise

def launch(args):
    require(platform.system()=='Linux','Launch is A100 Linux only')
    require(args.gpu is not None and args.gpu>=0,'Specify one physical GPU index')
    require(not LATEST.exists(),'An E2 run is already registered. Inspect status/logs; this launcher will not restart or overwrite it.')
    receipt=args.receipt or Path(PRE.read_text(encoding='utf-8').strip())
    p=read(receipt);require(p['status']=='E2_A100_CPU_PREFLIGHT_PASS' and p['package_sha256']==sha(PACKAGE),'CPU receipt/package differs')
    require(p['model_path']==str(args.model_path.resolve()),'Model path differs from preflight')
    with tempfile.TemporaryDirectory(prefix='e2_launch_') as temp:
        source=Path(temp);unpack(source);current=identity(source,args.model_path,server=True)
    require(current['versions']==p['versions'],'Runtime changed after preflight')
    inventory=subprocess.check_output(['nvidia-smi','--query-gpu=index,name,memory.used,memory.free,utilization.gpu','--format=csv'],text=True)
    require(any(line.strip().split(',')[0]==str(args.gpu) for line in inventory.splitlines()[1:]),'GPU index absent')
    output=RUN_BASE/('mbio_e2_'+stamp());output.mkdir(parents=True,exist_ok=False)
    write(output/'preflight.json',p)
    write(output/'launch_request.json',{'gpu':args.gpu,'gpu_inventory':inventory,'package_sha256':sha(PACKAGE),
        'model_path':str(args.model_path),'automatic_retry':False,'shared_gpu_isolation_guaranteed':False,
        'resource_guard':'no fixed 35000MiB guard; out-of-memory stops stage and preserves logs'})
    cmd=[sys.executable,'-u',str(PACKAGE),'_run','--gpu',str(args.gpu),'--model-path',str(args.model_path),'--output-dir',str(output)]
    write(output/'status.json',{'status':'launching','command':cmd})
    with (output/'launcher.log').open('w',encoding='utf-8') as log:
        process=subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
    LATEST.write_text(str(output)+'\n',encoding='utf-8')
    print(f'E2_PID={process.pid}\nOUTPUT_DIR={output}\nLOG={output / "launcher.log"}',flush=True)

def status(args):
    output=args.output_dir or Path(LATEST.read_text(encoding='utf-8').strip())
    print(json.dumps(read(output/'status.json'),ensure_ascii=False,indent=2))
    logs=sorted(output.glob('w*/*.run.log'),key=lambda p:p.stat().st_mtime)
    if logs:
        latest=logs[-1];print('STAGE_LOG='+str(latest));print('\n'.join(latest.read_text(encoding='utf-8',errors='replace').splitlines()[-8:]))
    print('OUTPUT_DIR='+str(output));print('RETURN_READY='+str(Path(str(output)+'.tar.gz.sha256').is_file()))

def verify_return(args):
    archive=args.archive;checksum=Path(str(archive)+'.sha256').read_text(encoding='ascii').split()[0]
    require(sha(archive)==checksum,'Archive download hash differs')
    with tarfile.open(archive,'r:gz') as t:
        members=t.getmembers();names=[m.name for m in members]
        require(len(names)==len(set(names)) and all(m.isfile() for m in members),'Duplicate/nonfile return member')
        for name in names:safe(name)
        roots={PurePosixPath(n).parts[0] for n in names};require(len(roots)==1,'Multiple return roots')
        root=roots.pop();manifest=json.load(t.extractfile(root+'/return_manifest.json'))
        require(set(names)=={root+'/'+n for n in manifest}|{root+'/return_manifest.json'},'Return member set differs')
        for name,digest in manifest.items():
            require(hashlib.sha256(t.extractfile(root+'/'+name).read()).hexdigest()==digest,'Return content hash differs: '+name)
        state=json.load(t.extractfile(root+'/status.json'));summary=json.load(t.extractfile(root+'/summary.json'))
        require(state['status']=='completed' and summary['prediction_records']==1264 and len(summary['units'])==4,'Incomplete E2 return')
    print(f'DOWNLOAD_AND_CONTENT_SHA256_OK files={len(manifest)} training_configs=2 dev_units=4 predictions=1264')

def main():
    p=argparse.ArgumentParser();p.add_argument('action',choices=['verify','preflight','launch','status','verify-return','_run'])
    p.add_argument('--model-path',type=Path,default=MODEL);p.add_argument('--output-dir',type=Path)
    p.add_argument('--receipt',type=Path);p.add_argument('--gpu',type=int);p.add_argument('--archive',type=Path)
    p.add_argument('--local-inputs-only',action='store_true');args=p.parse_args()
    if args.action=='verify':print(f'E2_PACKAGE_VERIFIED files={len(unpack())} model_loaded=false')
    elif args.action=='preflight':preflight(args)
    elif args.action=='launch':launch(args)
    elif args.action=='status':status(args)
    elif args.action=='verify-return':verify_return(args)
    else:run(args)
if __name__=='__main__':main()
