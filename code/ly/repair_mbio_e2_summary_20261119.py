"""Recover only E2 CPU summary/archive after optional checkpoint tokenizer lookup.

Frozen trainer, evaluator, weights, inputs and responses are never edited.
The failed status and traceback remain in the return archive. No model imports.
"""
from __future__ import annotations
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import types
import zipfile

EXPECTED_PACKAGE = '25434c009fd47d65d0db84bda4e51c1f53c09c8d88940d130d51e7eeb16218cf'
STAGES = ['w15_train','w15_dev100','w15_dev134','w20_train','w20_dev100','w20_dev134']
ORIGINAL_NAMES = "for n in ['adapter_config.json','adapter_model.safetensors','tokenizer.json']}"
RECOVERED_NAMES = "for n in (['adapter_config.json','adapter_model.safetensors'] + (['tokenizer.json'] if (td/cp/'tokenizer.json').is_file() else []))}"

def require(ok, msg):
    if not ok: raise ValueError(msg)

def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for b in iter(lambda:f.read(1024*1024),b''):h.update(b)
    return h.hexdigest()

def read(path):return json.loads(Path(path).read_text(encoding='utf-8'))
def rows(path):return [json.loads(x) for x in Path(path).read_text(encoding='utf-8').splitlines() if x.strip()]
def write_new(path, obj):
    with Path(path).open('x',encoding='utf-8') as f:json.dump(obj,f,ensure_ascii=False,indent=2);f.write('\n')

def inspect(run, package):
    require(sha(package)==EXPECTED_PACKAGE,'Frozen package differs; do not replace the original pyz')
    with zipfile.ZipFile(package) as z:
        manifest=json.loads(z.read('package_manifest.json'))
        require(len(z.namelist())==len(set(z.namelist())) and set(z.namelist())==set(manifest)|{'package_manifest.json'},'Package members differ')
        for name,digest in manifest.items():
            require(hashlib.sha256(z.read(name)).hexdigest()==digest,'Package member hash differs: '+name)
            require(sha(run/'source'/name)==digest,'Executed source/input changed: '+name)
        source=z.read('__main__.py').decode('utf-8')
    require(source.count(ORIGINAL_NAMES)==1,'Expected original summary statement not found')
    status=read(run/'status.json')
    require(status['status']=='failed' and status['completed_stages']==STAGES and status['test_run'] is False,
            'Expected exactly six completed stages and failed postprocessing; inspect original status')
    require('FileNotFoundError' in status.get('error',''),'Failure type differs; inspect original traceback')
    traceback=(run/'launcher.log').read_text(encoding='utf-8',errors='replace')
    missing=[str(run/key/'train'/cp/'tokenizer.json') for key in ['w15','w20']
             for cp in ['checkpoint-100','checkpoint-134'] if not (run/key/'train'/cp/'tokenizer.json').is_file()]
    require(missing,'No absent checkpoint tokenizer; this recovery is not applicable')
    require(any(p in traceback for p in missing),'Original traceback does not identify a missing checkpoint tokenizer; do not guess the cause')
    print('CAUSE_CONFIRMED=optional_checkpoint_tokenizer_lookup',flush=True)
    print('CHECKPOINT_TOKENIZERS_ABSENT='+json.dumps(missing),flush=True)
    require(not Path(str(run)+'.tar.gz').exists() and not Path(str(run)+'.tar.gz.sha256').exists(),'Return archive already exists; refusing overwrite')
    for name in ['summary.json','adapter_artifacts.json','per_record_dev_comparison.csv','status.failed_before_summary_recovery_20261119.json','summary_recovery_20261119.json','summary_recovery_20261119.py']:
        require(not (run/name).exists(),'Recovery output already exists; inspect before retry: '+name)
    protected={}
    def protect(path):
        require(path.is_file(),'Required artifact missing: '+str(path))
        protected[path.relative_to(run).as_posix()]=sha(path)
    protect(run/'launcher.log');protect(run/'launch_request.json');protect(run/'preflight.json');protect(run/'experiment.json')
    require(read(run/'launch_request.json')['package_sha256']==EXPECTED_PACKAGE,'Launch package hash differs')
    require(read(run/'preflight.json')['package_sha256']==EXPECTED_PACKAGE,'Preflight package hash differs')
    for name in manifest:protect(run/'source'/name)
    for key,weight in [('w15',1.5),('w20',2.0)]:
        td=run/key/'train';conf=read(td/'training_config.json')
        for field,value in {'na_weight':weight,'other_class_weight':1.0,'seed':42,'train_samples':2141,'micro_batch':1,'grad_accum':16,'epochs':1,'max_length':5120,'learning_rate':1e-4,'enable_thinking':False,'outer_extra_division':False}.items():
            require(conf[field]==value,'Training config differs: '+key+'/'+field)
        require(conf['input_sha256']==sha(run/'source/inputs/train.inputs.jsonl') and conf['gold_sha256']==sha(run/'source/inputs/train.gold.jsonl'),'Training input/gold hash differs')
        require(conf['derived_script_sha256']==sha(run/'source/code/cmj/train_mbio_e2_20261118.py'),'Training source identity differs')
        trace=rows(td/'loss_windows.jsonl')
        require(conf['loss_windows_sha256']==sha(td/'loss_windows.jsonl'),'Window trace hash differs')
        require(len(trace)==134 and [r['microbatches'] for r in trace]==[16]*133+[13],'Window sizes differ')
        for i,row in enumerate(trace,1):
            micros=row['microbatches_detail'];n=sum(r['supervised_tokens'] for r in micros)
            require(row['step']==i and len(micros)==row['microbatches'] and n==row['effective_tokens']==row['loss_denominator'],'Window denominator differs')
            require(all(r['window_effective_tokens']==n and r['global_step_before_update']==i-1 and r['weight'] in (1.0,weight) for r in micros),'Microbatch denominator/weight differs')
        require(sum(r['effective_tokens'] for r in trace)==20042,'Train token count differs')
        require(sum(m['weight']==weight for r in trace for m in r['microbatches_detail'])==630,'Weighted sample count differs')
        for name in ['training_config.json','loss_windows.jsonl']:protect(td/name)
        for cp in ['checkpoint-100','checkpoint-134','final_adapter']:
            for name in ['adapter_config.json','adapter_model.safetensors']:protect(td/cp/name)
            if cp!='final_adapter':
                protect(td/cp/'trainer_state.json')
                require(read(td/cp/'trainer_state.json')['global_step']==int(cp.split('-')[-1]),'Checkpoint step differs')
            if (td/cp/'tokenizer.json').exists():protect(td/cp/'tokenizer.json')
        require((td/'final_adapter/tokenizer.json').is_file(),'Final saved tokenizer missing; investigate rather than fabricate it')
        for stage in ['train','dev100','dev134']:
            ec=run/key/(stage+'.run.exit_code.txt');protect(ec);protect(run/key/(stage+'.run.log'))
            require(ec.read_text().strip()=='0','Nonzero subprocess exit: '+str(ec))
        for step in [100,134]:
            name=f'Mbio_E2_{key}_ckpt{step}'
            for kind,ext in [('predictions','jsonl'),('metrics','json')]:protect(run/key/f'dev_ckpt{step}/{name}_dev_{kind}.{ext}')
        for name in ['training_request.json','dev100_request.json','dev134_request.json']:protect(run/key/name)
    module=types.ModuleType('frozen_e2_summary_recovered')
    module.__file__=str(run/'source/__main__.py')
    exec(compile(source.replace(ORIGINAL_NAMES,RECOVERED_NAMES),module.__file__,'exec'),module.__dict__)
    module.PACKAGE=package
    return module,status,protected,missing

def recover(run, package):
    os.environ['CUDA_VISIBLE_DEVICES']=''
    require('torch' not in sys.modules,'Recovery must start without torch')
    module,status,protected,missing=inspect(run,package)
    failed_bytes=(run/'status.json').read_bytes()
    module.summarize(run/'source',run)
    summary=read(run/'summary.json')
    require(summary['prediction_records']==1264 and len(summary['units'])==4 and summary['test_run'] is False,'Incomplete recovered summary')
    artifacts=read(run/'adapter_artifacts.json')
    for key in ['w15','w20']:
        for cp,info in artifacts[key].items():
            info['tokenizer_copy_status']='present_hashed' if 'tokenizer.json' in info else 'not_saved_in_checkpoint; optional copy, not used by evaluator'
    module.write(run/'adapter_artifacts.json',artifacts)
    after={name:sha(run/name) for name in protected}
    require(after==protected,'Protected run artifacts changed during recovery')
    require((run/'status.json').read_bytes()==failed_bytes,'Concurrent status change; refusing completion')
    require('torch' not in sys.modules and 'transformers' not in sys.modules,'Unexpected model-library import')
    receipt={'status':'CPU_SUMMARY_RECOVERY_PASS','version':'20261119','frozen_package_sha256':EXPECTED_PACKAGE,
        'recovery_script_sha256':sha(Path(__file__)),'confirmed_cause':'summary required optional tokenizer.json in each checkpoint, while Trainer had no processing_class and tokenizer was explicitly saved only in final_adapter',
        'patch_scope':'Only checkpoint tokenizer-copy requirement relaxed; adapter tensors/config, final tokenizer, original predictions, all metrics and all six exit codes remain mandatory',
        'missing_optional_tokenizer_copies':missing,'training_rerun':False,'inference_rerun':False,'test_run':False,
        'torch_imported':False,'model_loaded':False,'GPU_used':False,'protected_artifacts_sha256_before_and_after':protected,
        'original_failure_status_sha256':hashlib.sha256(failed_bytes).hexdigest(),
        'completed_utc':datetime.now(timezone.utc).isoformat()}
    with (run/'status.failed_before_summary_recovery_20261119.json').open('xb') as f:f.write(failed_bytes)
    with (run/'summary_recovery_20261119.py').open('xb') as f:f.write(Path(__file__).read_bytes())
    write_new(run/'summary_recovery_20261119.json',receipt)
    new_status={**status,'status':'completed','current_stage':'cpu_summary_recovery','training_configs':2,'dev_units':4,
        'prediction_records':1264,'finished_utc':receipt['completed_utc'],'postprocessing_recovered':True,
        'original_failure_preserved':'status.failed_before_summary_recovery_20261119.json'}
    new_status.pop('error',None)
    module.write(run/'status.json',new_status)
    try:module.archive_output(run)
    except Exception as e:
        module.write(run/'status.json',{**new_status,'status':'failed_archive_after_summary_recovery','error':repr(e)})
        raise
    print('E2_CPU_RECOVERY_COMPLETE training_rerun=false inference_rerun=false predictions=1264 RETURN_READY=True',flush=True)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--run-root',type=Path,required=True)
    p.add_argument('--package',type=Path,default=Path('/home/admire/mbio_e2_run_20261118.pyz'))
    p.add_argument('--recover',action='store_true')
    args=p.parse_args();run=args.run_root.resolve();package=args.package.resolve()
    if args.recover:recover(run,package)
    else:
        inspect(run,package)
        print('E2_CPU_RECOVERY_PREFLIGHT_PASS; no files changed; no model run')

if __name__=='__main__':main()
