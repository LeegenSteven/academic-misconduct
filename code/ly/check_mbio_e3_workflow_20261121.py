"""Synthetic filesystem regression: full return packaging, missing-tokenizer case,
and rejection of changed provenance/denominators/missing required weights.
No model is loaded. Synthetic outputs live only in a temporary test directory.
"""
import argparse, copy, hashlib, json, sys, tempfile, types, zipfile
from pathlib import Path
from types import SimpleNamespace


def check(package, output):
    package=package.resolve();sys.path.insert(0,str(package))
    previous=sys.argv[0];sys.argv[0]=str(package)
    module=types.ModuleType('e3_workflow_test')
    with zipfile.ZipFile(package) as z:exec(compile(z.read('__main__.py'),'packaged_E3_main','exec'),module.__dict__)
    sys.argv[0]=previous
    results={}
    def rejected(action):
        try:action()
        except (ValueError,FileNotFoundError):return True
        return False
    with tempfile.TemporaryDirectory(prefix='e3_workflow_') as td:
        root=Path(td)/'mbio_e3_synthetic';root.mkdir();source=root/'source';source.mkdir()
        module.unpack(source);module.contract(source);results['source_contract']=True
        ip=source/'inputs/train_e3.inputs.jsonl';original=ip.read_bytes()
        changed=module.rows(ip);changed[0]['user_prompt']+=' modified'
        ip.write_text(''.join(json.dumps(x,ensure_ascii=False)+'\n' for x in changed),encoding='utf-8')
        results['changed_input_rejected']=rejected(lambda:module.contract(source));ip.write_bytes(original)
        config=module.read(source/'experiment.json');g=module.rows(source/'inputs/train_e3.gold.jsonl')
        counts=[9 if x['label']=='ACCURATE' else 10 for x in g]
        windows=[sum(counts[i:i+16]) for i in range(0,2141,16)]
        # These synthetic counts exercise plumbing only; real tokenizer checks run separately.
        pre={'input_check':{'window_effective_tokens':windows,'train_supervised_tokens':sum(counts),
                          'lengths':{'train':[{'supervised_tokens':n} for n in counts]}}}
        module.write(root/'preflight.json',pre)
        train=root/'sampling/train';train.mkdir(parents=True)
        module.write(train/'tokenized_input_receipt.json',{'window_effective_tokens':windows,'position_token_counts':counts})
        module.write(train/'training_config.json',{'na_weight':1.0,'train_sampling_strategy':'sequential','manifest_order_executed_exactly':True,
            'input_sha256':module.sha(source/'inputs/train_e3.inputs.jsonl'),'gold_sha256':module.sha(source/'inputs/train_e3.gold.jsonl')})
        trace=[]
        for i,n in enumerate(windows):
            indices=range(i*16,min((i+1)*16,2141))
            micros=[{'e3_position_zero_based':j,'supervised_tokens':counts[j],'window_effective_tokens':n,'weight':1.0,'global_step_before_update':i,'unweighted_ce_sum':1.0,'weighted_contribution':1/n} for j in indices]
            trace.append({'step':i+1,'microbatches':len(micros),'effective_tokens':n,'loss_denominator':n,'weighted_token_sum':n,'weighted_loss':sum(x['weighted_contribution'] for x in micros),'microbatches_detail':micros})
        tracepath=train/'loss_windows.jsonl'
        tracepath.write_text(''.join(json.dumps(x)+'\n' for x in trace),encoding='utf-8')
        for cp in ['checkpoint-100','checkpoint-134','final_adapter']:
            path=train/cp;path.mkdir();(path/'adapter_config.json').write_text('{}',encoding='utf-8')
            (path/'adapter_model.safetensors').write_bytes(b'SYNTHETIC_NOT_A_WEIGHT_FILE')
            if cp!='final_adapter':module.write(path/'trainer_state.json',{'global_step':int(cp.split('-')[1])})
            else:
                (path/'tokenizer.json').write_text('{}',encoding='utf-8')
                (path/'tokenizer_config.json').write_text('{}',encoding='utf-8')
        for stem in ['train','dev100','dev134']:(root/f'sampling/{stem}.run.exit_code.txt').write_text('0\n',encoding='ascii')
        sys.path.insert(0,str(source/'code'))
        for step in (100,134):
            stage=root/f'sampling/dev_ckpt{step}';stage.mkdir();name=f'Mbio_E3_sampling_ckpt{step}'
            pp=stage/f'{name}_dev_predictions.jsonl';pp.write_bytes((source/f'baseline/ckpt{step}.jsonl').read_bytes())
            _,metrics=module.metric_row(source,module.rows(pp))
            metrics.update(prediction_sha256=module.sha(pp),inputs_sha256=module.sha(source/'inputs/dev.inputs.jsonl'),gold_sha256=module.sha(source/'inputs/dev.gold.jsonl'),split='dev',max_length=5120,max_new_tokens=512,enable_thinking=False)
            module.write(stage/f'{name}_dev_metrics.json',metrics)
        module.summarize(source,root)
        weights=module.read(root/'adapter_artifacts.json')
        results['missing_optional_checkpoint_tokenizers_accepted']=all(not weights[f'checkpoint-{s}']['tokenizer.json']['present'] for s in (100,134))
        required=train/'checkpoint-100/adapter_model.safetensors';b=required.read_bytes();required.unlink()
        results['missing_required_weight_rejected']=rejected(lambda:module.summarize(source,root));required.write_bytes(b)
        saved=tracepath.read_bytes();bad=copy.deepcopy(trace);bad[-1]['loss_denominator']+=1
        tracepath.write_text(''.join(json.dumps(x)+'\n' for x in bad),encoding='utf-8')
        results['wrong_tail_denominator_rejected']=rejected(lambda:module.summarize(source,root));tracepath.write_bytes(saved)
        module.summarize(source,root)
        module.write(root/'status.json',{'status':'completed','test_run':False,'synthetic_test_only':True})
        module.common.archive_output(root)
        archive=Path(str(root)+'.tar.gz');module.verify_return(SimpleNamespace(archive=archive))
        results['compact_archive_roundtrip']=True
        (source/'inputs/dev.gold.jsonl').write_text('{}\n',encoding='utf-8')
        results['changed_frozen_dev_rejected']=rejected(lambda:module.summarize(source,root))
        # A corrupt archive must fail the outer checksum before tar processing.
        data=archive.read_bytes();archive.write_bytes(data[:-1]+bytes([data[-1]^1]))
        results['corrupt_archive_rejected']=rejected(lambda:module.verify_return(SimpleNamespace(archive=archive)))
    assert all(results.values()),results
    result={'status':'E3_SYNTHETIC_WORKFLOW_REGRESSION_PASS','package_sha256':hashlib.sha256(package.read_bytes()).hexdigest(),
            'checks':results,'real_training_or_inference':False,'scope':'Synthetic files and reused baseline predictions only in temporary test directory; no actual model artifacts or experiment results created.'}
    output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('package',type=Path);p.add_argument('output',type=Path);a=p.parse_args();check(a.package,a.output)
