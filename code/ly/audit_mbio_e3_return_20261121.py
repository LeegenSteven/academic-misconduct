"""Independent stdlib audit of E3 responses, training trace and archive.

No imported model/runtime code, no network and no changes to frozen payloads.
Safely extracts missing payloads; refuses conflicts; writes one local receipt.
"""
import csv
import hashlib
import json
import math
import tarfile
import zipfile
from collections import Counter
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
RUN = 'mbio_e3_20261121T083039_200182Z'
ROOT = HERE / 'A100_E3_回传' / RUN
ARCHIVE = ROOT.with_name(RUN + '.tar.gz')
PACKAGE = HERE / 'mbio_e3_run_20261121.pyz'
ARCHIVE_SHA = '9997b051f2fb6d34828b47cf5f119c6406cc3e72f3352119097e980030f066f2'
PACKAGE_SHA = '3fb6e49d6fbdcbfe7b5a2eea19ae8079385831910dcd67eec7b44ad60d9b0671'
LABELS = ['ACCURATE', 'NOT_ACCURATE', 'IRRELEVANT']


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def obj(name):
    return json.loads((ROOT / name).read_text(encoding='utf-8-sig'))


def lines(name):
    return [json.loads(s) for s in (ROOT / name).read_text(encoding='utf-8-sig').splitlines() if s.strip()]


def csv_rows(name):
    with (ROOT / name).open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def close(a, b, name, tol=1e-12):
    require(math.isfinite(a) and math.isfinite(b) and math.isclose(a, b, rel_tol=tol, abs_tol=tol), name)


def matches(actual, expected, name):
    for k, v in expected.items():
        if isinstance(v, dict):
            matches(actual[k], v, name + '.' + k)
        elif isinstance(v, float):
            close(actual[k], v, name + '.' + k)
        else:
            require(actual[k] == v, name + '.' + k)


def main():
    require(sha(ARCHIVE) == ARCHIVE_SHA == Path(str(ARCHIVE) + '.sha256').read_text().split()[0], 'archive SHA')
    require(sha(PACKAGE) == PACKAGE_SHA, 'package SHA')
    with tarfile.open(ARCHIVE) as tf:
        ms = tf.getmembers()
        require(len(ms) == len({m.name for m in ms}) == 63, 'member count/duplicates')
        blobs = {}
        for m in ms:
            p = PurePosixPath(m.name)
            require(m.isfile() and not p.is_absolute() and p.parts[0] == RUN and '..' not in p.parts and ':' not in m.name and '\\' not in m.name, 'unsafe member')
            blobs[str(p.relative_to(RUN))] = tf.extractfile(m).read()
        manifest = json.loads(blobs['return_manifest.json'])
        require(len(manifest) == 62 and set(blobs) == set(manifest) | {'return_manifest.json'}, 'payload members')
        for n, h in manifest.items():
            require(hashlib.sha256(blobs[n]).hexdigest() == h, 'payload SHA: ' + n)
        for n, data in blobs.items():
            dest = (ROOT / n).resolve()
            require(dest.is_relative_to(ROOT.resolve()), 'destination escapes root')
            if dest.exists():
                require(dest.read_bytes() == data, 'existing extraction changed: ' + n)
        for n, data in blobs.items():
            p = ROOT / n
            if not p.exists():
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
    source_manifest = obj('source/package_manifest.json')
    with zipfile.ZipFile(PACKAGE) as z:
        require(len(source_manifest) == 27 and source_manifest == json.loads(z.read('package_manifest.json')), 'source manifest')
        for n, h in source_manifest.items():
            require(sha(ROOT / 'source' / n) == hashlib.sha256(z.read(n)).hexdigest() == h, 'frozen source: ' + n)
    status = obj('status.json')
    matches(status, dict(status='completed', completed_stages=['sampling_train', 'sampling_dev100', 'sampling_dev134'], training_configs=1, dev_units=2, prediction_records=632, test_run=False), 'status')
    for stem in ('train', 'dev100', 'dev134'):
        require((ROOT / f'sampling/{stem}.run.exit_code.txt').read_text().strip() == '0', 'stage exit: ' + stem)
    pre = obj('preflight.json'); ids = obj('source/identities.json')
    require(pre['status'] == 'E3_A100_CPU_PREFLIGHT_PASS' and pre['package_sha256'] == PACKAGE_SHA, 'preflight')
    require(pre['model_metadata_sha256'] == ids['model_metadata'] and pre['versions'] == ids['versions'] and pre['model_shards'] == ids['model_shards'], 'identity')
    cpu = pre['cpu_implementation_check']
    matches(cpu, dict(status='E3_CPU_IMPLEMENTATION_CHECK_PASS_NOT_27B_EQUIVALENCE', manifest_order_matches=True, wrong_order_and_nonunit_weight_rejected=True, cuda_initialized=False), 'CPU receipt')
    require(cpu['max_gradient_abs'] <= 1e-6 and cpu['max_parameter_abs'] <= 1e-6, 'CPU tolerances')
    require(pre['input_check']['effective_template_sha256'] == ids['effective_chat_template_sha256'], 'template')
    experiment = obj('experiment.json'); require(experiment == obj('source/experiment.json'), 'experiment unchanged')
    cfg = obj('sampling/train/training_config.json')
    matches(cfg, dict(na_weight=1.0, other_class_weight=1.0, outer_extra_division=False, train_sampling_strategy='sequential', manifest_order_executed_exactly=True, seed=42, epochs=1, micro_batch=1, grad_accum=16, learning_rate=.0001, max_length=5120, lora_r=16, lora_alpha=32, lora_dropout=.05, train_samples=2141, enable_thinking=False), 'train config')
    require(cfg['derived_script_sha256'] == sha(ROOT / 'source/code/cmj/train_mbio_e3_20261121.py'), 'trainer identity')
    require(cfg['input_sha256'] == sha(ROOT / 'source/inputs/train_e3.inputs.jsonl') and cfg['gold_sha256'] == sha(ROOT / 'source/inputs/train_e3.gold.jsonl'), 'trained inputs')
    train_inputs = lines('source/inputs/train_e3.inputs.jsonl'); train_gold = lines('source/inputs/train_e3.gold.jsonl')
    train_order = [x['claim_id'] for x in train_inputs]
    require(train_order == [x['claim_id'] for x in train_gold] == [f'E3-{i:04d}' for i in range(1, 2142)], 'E3 positions')
    require(Counter(x['label'] for x in train_gold) == cfg['label_distribution'] == experiment['class_counts'], 'train labels')
    sample = csv_rows('source/inputs/e3_sampling.csv')
    require([x['e3_claim_id'] for x in sample] == train_order, 'manifest position IDs')
    counts = Counter(x['source_claim_id'] for x in sample)
    require(len(counts) == 1946 and max(counts.values()) == 2 and sum(v-1 for v in counts.values()) == 195, 'repeat audit')
    require(Counter(x['family'] for x in sample) == experiment['family_quotas'], 'family positions')
    # Frozen source contract was checked preflight; actual run order and N are independently reconciled here.
    tokenized = obj('sampling/train/tokenized_input_receipt.json'); windows = lines('sampling/train/loss_windows.jsonl')
    require(sha(ROOT / 'sampling/train/loss_windows.jsonl') == cfg['loss_windows_sha256'], 'trace SHA')
    require([w['step'] for w in windows] == list(range(1, 135)), 'optimizer steps')
    lengths = pre['input_check']['lengths']
    require([x['claim_id'] for x in lengths['train']] == train_order, 'tokenized order')
    details = [d for w in windows for d in w['microbatches_detail']]
    require([d['e3_position_zero_based'] for d in details] == list(range(2141)), 'actual sequential execution')
    require([d['supervised_tokens'] for d in details] == tokenized['position_token_counts'] == [x['supervised_tokens'] for x in lengths['train']], 'actual per-position token N')
    require([w['effective_tokens'] for w in windows] == tokenized['window_effective_tokens'] == pre['input_check']['window_effective_tokens'], 'window N')
    max_loss_error = 0.0
    for w in windows:
        ds = w['microbatches_detail']; n = sum(d['supervised_tokens'] for d in ds)
        require(len(ds) == w['microbatches'] == (16 if w['step'] < 134 else 13), 'window microbatches')
        require(n == w['loss_denominator'] == w['effective_tokens'] == w['weighted_token_sum'], 'unweighted denominator')
        close(w['weighted_loss'], sum(d['weighted_contribution'] for d in ds), 'window loss sum')
        for d in ds:
            require(d['weight'] == 1.0 and d['window_effective_tokens'] == n and d['global_step_before_update'] == w['step']-1, 'microbatch metadata')
            delta = abs(d['weighted_contribution'] - d['unweighted_ce_sum']/n)
            close(d['weighted_contribution'], d['unweighted_ce_sum']/n, 'CE / actual N', 2e-7)
            max_loss_error = max(max_loss_error, delta)
    require(sum(w['effective_tokens'] for w in windows) == cfg['supervised_tokens'] == tokenized['supervised_tokens'] == 20199 and windows[-1]['effective_tokens'] == cfg['tail_effective_tokens'] == 124, 'total/tail N')
    gold_rows = lines('source/inputs/dev.gold.jsonl'); order = [str(x['claim_id']) for x in gold_rows]; gold = {str(x['claim_id']):x['label'] for x in gold_rows}
    require(len(order) == len(gold) == 316 and Counter(gold.values()) == {'ACCURATE':191,'NOT_ACCURATE':101,'IRRELEVANT':24}, 'Dev denominator')
    require([str(x['claim_id']) for x in lines('source/inputs/dev.inputs.jsonl')] == order, 'Dev input order')
    mapping = csv_rows('source/inputs/gold_mapping-dev.csv'); mapping_by_id = {x['claim_id']:x for x in mapping}
    require(len(mapping) == len(mapping_by_id) == 316 and set(mapping_by_id) == set(gold) and all(mapping_by_id[c]['project_label'] == gold[c] for c in order), 'Dev raw-label mapping')
    et = {x['claim_id'] for x in mapping if x['raw_label'] == 'ETIQUETTE'}; other = {c for c in order if gold[c] == 'NOT_ACCURATE'} - et
    require(len(et) == 40 and len(other) == 61, 'NA subgroups')
    dev_lengths = {x['claim_id']:x['input_tokens'] for x in lengths['dev']}

    def metrics(path):
        rs = lines(path); require([x['claim_id'] for x in rs] == order, 'prediction count/order: ' + path)
        cm = [[0]*3 for _ in range(3)]; preds = {}
        for x in rs:
            c = x['claim_id']; raw = json.loads(x['raw_output'])
            require(x['gold'] == gold[c] and x['attempt'] == 1 and x['retry_count'] == 0, 'gold/attempt')
            require(set(raw) == {'label'} and raw['label'] == x['pred'] and x['pred'] in LABELS and x['invalid_reason'] is None, 'strict label output')
            require(x['input_tokens'] == dev_lengths[c] and x['input_tokens']+512 <= 5120 and 0 < x['output_tokens'] < 512 and not x['generation_at_token_limit'], 'token budget')
            preds[c] = x['pred']; cm[LABELS.index(gold[c])][LABELS.index(x['pred'])] += 1
        pcs = {}
        for i,label in enumerate(LABELS):
            tp=cm[i][i];support=sum(cm[i]);fp=sum(row[i] for row in cm)-tp;fn=support-tp
            pcs[label]=dict(tp=tp,fp=fp,fn=fn,support=support,invalid_count=0,precision=tp/(tp+fp) if tp+fp else 0.,recall=tp/support,f1=2*tp/(2*tp+fp+fn) if 2*tp+fp+fn else 0.)
        correct=sum(cm[i][i] for i in range(3));ec=sum(preds[c]==gold[c] for c in et);oc=sum(preds[c]==gold[c] for c in other)
        full=dict(accuracy=correct/316,macro_f1=sum(x['f1'] for x in pcs.values())/3,confusion_matrix=cm,per_class=pcs,total=316,correct=correct,invalid_count=0,invalid_by_gold=dict.fromkeys(LABELS,0),label_order=LABELS)
        short=dict(macro_f1=full['macro_f1'],na_recall=pcs['NOT_ACCURATE']['recall'],etiquette_recall=ec/40,etiquette_correct=ec,etiquette_total=40,non_etiquette_na_recall=oc/61,non_etiquette_na_correct=oc,non_etiquette_na_total=61,accurate_recall=pcs['ACCURATE']['recall'],invalid_count=0,correct=correct,total=316)
        return rs,preds,full,short

    summary=obj('summary.json');base={};units=[];compare=[]
    for cp in (100,134):
        rs,pred,full,short=metrics(f'source/baseline/ckpt{cp}.jsonl');matches(summary['baseline_dev'][str(cp)],short,'baseline')
        base[cp]={'predictions':pred,'metrics':full,'six_metrics':short}
    for cp in (100,134):
        rel=f'sampling/dev_ckpt{cp}/Mbio_E3_sampling_ckpt{cp}_dev_predictions.jsonl'
        rs,pred,full,short=metrics(rel);stored=obj(rel.replace('_predictions.jsonl','_metrics.json'))
        matches(stored,full,'Dev metrics')
        require(stored['prediction_sha256']==sha(ROOT/rel) and stored['inputs_sha256']==sha(ROOT/'source/inputs/dev.inputs.jsonl') and stored['gold_sha256']==sha(ROOT/'source/inputs/dev.gold.jsonl'),'Dev hashes')
        matches(stored,dict(split='dev',max_length=5120,max_new_tokens=512,enable_thinking=False,retry_count=0),'Dev config')
        require(stored['adapter'].endswith(f'/sampling/train/checkpoint-{cp}'),'Dev adapter')
        state=obj(f'sampling/train/checkpoint-{cp}/trainer_state.json');require(state['global_step']==cp and state['max_steps']==134,'checkpoint step')
        unit=next(x for x in summary['units'] if x['checkpoint']==cp);matches(unit,short,'summary')
        old=base[cp]['predictions'];b=base[cp]['six_metrics']
        flags={k:(short[k]==v if k=='invalid_count' else short[k]>=v) for k,v in experiment['suggested_gates_not_final'].items()}
        derived=dict(delta_macro_f1_same_checkpoint=short['macro_f1']-b['macro_f1'],delta_na_recall_same_checkpoint=short['na_recall']-b['na_recall'],beats_same_checkpoint_F1_and_NA=short['macro_f1']>b['macro_f1'] and short['na_recall']>b['na_recall'],beats_historical_F1_and_NA_frontier=short['macro_f1']>base[134]['six_metrics']['macro_f1'] and short['na_recall']>base[100]['six_metrics']['na_recall'],suggested_gates_exact_unrounded=flags,all_suggested_gates_met=all(flags.values()))
        matches(unit,derived,'gates/deltas')
        transitions={}
        for label in LABELS:
            ids_in_class=[c for c in order if gold[c]==label]
            transitions[label]={'fixed_ids':[c for c in ids_in_class if old[c]!=gold[c] and pred[c]==gold[c]],'regressed_ids':[c for c in ids_in_class if old[c]==gold[c] and pred[c]!=gold[c]]}
        for c in order:
            compare.append(dict(config='sampling_70_20_10',checkpoint=str(cp),split='sarol:dev',claim_id=c,gold=gold[c],baseline_prediction_same_step=old[c],new_prediction=pred[c],changed=str(old[c]!=pred[c]),correct=str(pred[c]==gold[c]),failure_reason='' if pred[c]==gold[c] else 'gold_label_mismatch_cause_not_adjudicated'))
        units.append({'checkpoint':cp,'metrics':full,'six_metrics':short,**derived,'changed_predictions':sum(old[c]!=pred[c] for c in order),'class_transitions':transitions,'inference_time_seconds':stored['inference_time_seconds'],'output_token_counts':dict(Counter(x['output_tokens'] for x in rs))})
    require(csv_rows('per_record_dev_comparison.csv')==compare,'632 per-record comparison rows')
    require(summary['test_run'] is False and summary['selected_final_model'] is None and summary['next_experiment_auto_started'] is False,'scope boundaries')
    weights=obj('adapter_artifacts.json');local_artifacts=0;metadata_only=[]
    for cp,files in weights.items():
        for name,record in files.items():
            q=ROOT/'sampling/train'/cp/name
            require(record['present'] or not record['required'],'missing required recorded artifact')
            if q.is_file():
                require(record['present'] and sha(q)==record['sha256'] and q.stat().st_size==record['bytes'],'local artifact hash')
                local_artifacts+=1
            elif record['present']:
                require(name in ('adapter_model.safetensors','tokenizer.json'),'unexpected absent payload')
                metadata_only.append(cp+'/'+name)
        adapter=obj(f'sampling/train/{cp}/adapter_config.json')
        require(adapter['r']==16 and adapter['lora_alpha']==32 and adapter['lora_dropout']==.05 and set(adapter['target_modules'])==set(cfg['target_modules']),'LoRA config')
    require(weights['checkpoint-134']['adapter_model.safetensors']['sha256']==weights['final_adapter']['adapter_model.safetensors']['sha256'],'final adapter reference SHA')
    for n,h in manifest.items():require(sha(ROOT/n)==h,'original payload changed: '+n)
    receipt={'status':'E3_LOCAL_RETURN_AUDIT_PASS','audit_date':'2026-11-21','archive_sha256':ARCHIVE_SHA,'package_sha256':PACKAGE_SHA,'audit_script_sha256':sha(Path(__file__)),'payload_files_verified':62,'frozen_source_files_verified':27,'stage_exits_zero':3,'training_configs':1,'dev_units':2,'prediction_records':632,'dev_unique_records':316,'raw_label_json_only':True,'per_record_comparisons_verified':632,'training':{'optimizer_steps':134,'actual_positions_verified':2141,'unique_source_ids':1946,'repeat_positions':195,'class_counts':dict(Counter(x['label'] for x in train_gold)),'supervised_tokens':20199,'tail_microbatches':13,'tail_tokens':124,'all_class_weights':1.0,'extra_outer_division':False,'maximum_microbatch_CE_div_N_error':max_loss_error,'training_time_minutes':cfg['training_time_minutes'],'max_training_tokens':max(x['tokens'] for x in lengths['train']),'max_Dev_input_plus_generation_budget':max(dev_lengths.values())+512},'baselines':{str(cp):{k:v for k,v in b.items() if k!='predictions'} for cp,b in base.items()},'units':units,'server_CPU_implementation_check':cpu,'local_adapter_metadata_hashes_verified':local_artifacts,'metadata_only_not_local_weight_byte_verification':metadata_only,'adapter_weight_server_records':{cp:files['adapter_model.safetensors'] for cp,files in weights.items()},'test_run':False,'new_joint_acceptance':False,'final_model_selected':False,'final_path_decision':'pending_comparison_basis_confirmation','limitations':['No model rerun; raw frozen-gold comparison is not new semantic adjudication.','Small CPU receipt does not prove 27B/BF16 equivalence.','Weights absent from compact archive; their server hash records were reconciled, not local tensor bytes.','Base shard presence and sizes checked against prior identity; full base weight hashes not repeated.','Same-checkpoint double improvement at134 does not satisfy all six gates or historical F1/NA frontier.']}
    out=ROOT/'local_validation_20261121.json'
    out.write_text(json.dumps(receipt,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps({'status':receipt['status'],'payload_files':62,'source_files':27,'predictions':632,'max_loss_error':max_loss_error,'units':[{'checkpoint':u['checkpoint'],**u['six_metrics'],'gate_flags':u['suggested_gates_exact_unrounded'],'changed':u['changed_predictions'],'transitions':{k:{'fixed':len(v['fixed_ids']),'regressed':len(v['regressed_ids'])} for k,v in u['class_transitions'].items()}} for u in units],'receipt':str(out)},ensure_ascii=False,indent=2))


if __name__ == '__main__':
    main()
