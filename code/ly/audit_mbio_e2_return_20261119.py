"""Independent, CPU-only audit of the frozen E2 return; never imports its code.

Reads the original archive and extracted files. Writes only one local audit receipt.
The compact archive has server weight hashes, not the actual weight tensors.
"""
import csv
import hashlib
import json
import math
import tarfile
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
RUN = 'mbio_e2_20261118T074133_454938Z'
ROOT = HERE / 'A100_E2_回传' / RUN
ARCHIVE = ROOT.with_name(RUN + '.tar.gz')
PACKAGE = HERE / 'mbio_e2_run_20261118.pyz'
LABELS = ['ACCURATE', 'NOT_ACCURATE', 'IRRELEVANT']
PACKAGE_SHA = '25434c009fd47d65d0db84bda4e51c1f53c09c8d88940d130d51e7eeb16218cf'
ARCHIVE_SHA = 'b2c79ac7ffb50b57b8401d90cdc7528ea9a7608d292837b875d5769df01227b0'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def obj(name):
    return json.loads((ROOT / name).read_text(encoding='utf-8'))


def lines(name):
    return [json.loads(line) for line in (ROOT / name).read_text(encoding='utf-8').splitlines()]


def csv_rows(name):
    with (ROOT / name).open(encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def close(actual, expected, name, tol=1e-12):
    require(math.isclose(actual, expected, abs_tol=tol, rel_tol=tol), name)


def subset(actual, expected, name):
    for k, v in expected.items():
        if isinstance(v, dict):
            subset(actual[k], v, name + '.' + k)
        elif isinstance(v, float):
            close(actual[k], v, name + '.' + k)
        else:
            require(actual[k] == v, name + '.' + k)


def main():
    require(sha(ARCHIVE) == ARCHIVE_SHA == Path(str(ARCHIVE) + '.sha256').read_text().split()[0], 'archive SHA')
    require(sha(PACKAGE) == PACKAGE_SHA, 'frozen package SHA')
    manifest = obj('return_manifest.json')
    require(len(manifest) == 83, '83 payload files')
    with tarfile.open(ARCHIVE) as tf:
        members = tf.getmembers()
        require(len(members) == len({m.name for m in members}) == 84, 'tar members')
        expected_names = {RUN + '/' + name for name in set(manifest) | {'return_manifest.json'}}
        require({m.name for m in members} == expected_names, 'tar names')
        for m in members:
            pp = PurePosixPath(m.name)
            require(m.isfile() and not pp.is_absolute() and '..' not in pp.parts and ':' not in m.name and '\\' not in m.name, 'unsafe tar member')
            name = str(pp.relative_to(RUN))
            data = tf.extractfile(m).read()
            require(data == (ROOT / name).read_bytes(), 'extracted bytes: ' + name)
            if name in manifest:
                require(hashlib.sha256(data).hexdigest() == manifest[name], 'payload SHA: ' + name)
    source_manifest = obj('source/package_manifest.json')
    require(len(source_manifest) == 21, 'frozen source count')
    with zipfile.ZipFile(PACKAGE) as z:
        require(json.loads(z.read('package_manifest.json')) == source_manifest, 'original source manifest')
        for name, expected in source_manifest.items():
            require(sha(ROOT / 'source' / name) == hashlib.sha256(z.read(name)).hexdigest() == expected, 'frozen source: ' + name)

    gold_rows = lines('source/inputs/dev.gold.jsonl')
    order = [str(r['claim_id']) for r in gold_rows]
    gold = {str(r['claim_id']): r['label'] for r in gold_rows}
    require(len(order) == len(gold) == 316, 'Dev unique count')
    require(Counter(gold.values()) == {'ACCURATE': 191, 'NOT_ACCURATE': 101, 'IRRELEVANT': 24}, 'Dev distribution')
    require([str(r['claim_id']) for r in lines('source/inputs/dev.inputs.jsonl')] == order, 'Dev input/gold order')
    mapping_rows = csv_rows('source/inputs/gold_mapping-dev.csv')
    mapping = {r['claim_id']: r for r in mapping_rows}
    require(len(mapping_rows) == len(mapping) == 316 and set(mapping) == set(gold), 'mapping IDs')
    require(all(mapping[c]['project_label'] == gold[c] for c in order), 'mapping labels')
    etiquette = {c for c in order if mapping[c]['raw_label'] == 'ETIQUETTE'}
    other_na = {c for c in order if gold[c] == 'NOT_ACCURATE'} - etiquette
    require(len(etiquette) == 40 and len(other_na) == 61 and all(gold[c] == 'NOT_ACCURATE' for c in etiquette), 'NA subgroups')
    pre = obj('preflight.json')
    ids = obj('source/identities.json')
    require(pre['status'] == 'E2_A100_CPU_PREFLIGHT_PASS', 'preflight status')
    require(pre['model_metadata_sha256'] == ids['model_metadata'] and pre['versions'] == ids['versions'], 'model metadata/environment')
    require(pre['model_shards'] == ids['model_shards'], 'reported shard sizes')
    require(all(c['passed'] for c in pre['cpu_implementation_check']['cases']), 'A100 CPU implementation receipt')
    train_gold = lines('source/inputs/train.gold.jsonl')
    require(len(train_gold) == 2141 and len({r['claim_id'] for r in train_gold}) == 2141, 'Train IDs')
    require(Counter(r['label'] for r in train_gold) == {'ACCURATE': 1368, 'NOT_ACCURATE': 630, 'IRRELEVANT': 143}, 'Train distribution')
    require([r['claim_id'] for r in lines('source/inputs/train.inputs.jsonl')] == [r['claim_id'] for r in train_gold], 'Train order')
    lengths = pre['input_check']['lengths']
    require(sum(x['supervised_tokens'] for x in lengths['train']) == 20042, 'supervised token receipt')
    require([r['claim_id'] for r in lengths['dev']] == order, 'preflight Dev order')
    dev_lengths = {r['claim_id']: r['input_tokens'] for r in lengths['dev']}

    def metrics(pred_name):
        rows = lines(pred_name)
        require([r['claim_id'] for r in rows] == order, 'prediction order/count: ' + pred_name)
        cm = [[0] * 3 for _ in range(3)]
        pred = {}
        for r in rows:
            c = r['claim_id']
            require(r['gold'] == gold[c] and r['attempt'] == 1 and r['retry_count'] == 0, 'gold/attempt: ' + c)
            raw = json.loads(r['raw_output'])
            require(set(raw) == {'label'} and raw['label'] == r['pred'] and r['pred'] in LABELS, 'strict label JSON: ' + c)
            require(r['invalid_reason'] is None and not r['generation_at_token_limit'], 'invalid/truncated: ' + c)
            require(r['input_tokens'] == dev_lengths[c] and r['input_tokens'] <= 5120 and 0 < r['output_tokens'] < 512, 'token budget: ' + c)
            pred[c] = r['pred']
            cm[LABELS.index(gold[c])][LABELS.index(r['pred'])] += 1
        per_class = {}
        for i, label in enumerate(LABELS):
            tp = cm[i][i]; support = sum(cm[i]); fp = sum(row[i] for row in cm) - tp; fn = support - tp
            per_class[label] = dict(tp=tp, fp=fp, fn=fn, support=support, invalid_count=0,
                                    precision=tp / (tp + fp) if tp + fp else 0., recall=tp / support,
                                    f1=2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else 0.)
        correct = sum(cm[i][i] for i in range(3))
        full = dict(accuracy=correct / 316, macro_f1=sum(p['f1'] for p in per_class.values()) / 3,
                    per_class=per_class, confusion_matrix=cm, total=316, correct=correct, invalid_count=0,
                    invalid_by_gold=dict.fromkeys(LABELS, 0), label_order=LABELS)
        et = sum(pred[c] == gold[c] for c in etiquette); ne = sum(pred[c] == gold[c] for c in other_na)
        short = dict(macro_f1=full['macro_f1'], na_recall=per_class['NOT_ACCURATE']['recall'],
                     etiquette_recall=et / 40, etiquette_correct=et, etiquette_total=40,
                     non_etiquette_na_recall=ne / 61, non_etiquette_na_correct=ne, non_etiquette_na_total=61,
                     accurate_recall=per_class['ACCURATE']['recall'], invalid_count=0, correct=correct, total=316)
        return rows, pred, full, short

    summary = obj('summary.json')
    experiment = obj('experiment.json')
    gates = experiment['suggested_gates_not_final']
    baselines = {}; units = []; all_predictions = {}; trainings = {}
    for cp in [100, 134]:
        _, pred, full, short = metrics(f'source/baseline/ckpt{cp}.jsonl')
        subset(short, summary['baseline_dev'][str(cp)], 'baseline')
        baselines[str(cp)] = dict(metrics=full, six_metrics=short)
        all_predictions[('baseline', cp)] = pred
    for config, weight in [('w15', 1.5), ('w20', 2.0)]:
        cfg = obj(f'{config}/train/training_config.json')
        subset(cfg, dict(na_weight=weight, other_class_weight=1., outer_extra_division=False, seed=42,
                         learning_rate=.0001, micro_batch=1, grad_accum=16, epochs=1, max_length=5120,
                         lora_r=16, lora_alpha=32, lora_dropout=.05, train_samples=2141, enable_thinking=False), config)
        require(cfg['input_sha256'] == sha(ROOT / 'source/inputs/train.inputs.jsonl') and cfg['gold_sha256'] == sha(ROOT / 'source/inputs/train.gold.jsonl'), 'training inputs')
        require(cfg['derived_script_sha256'] == sha(ROOT / 'source/code/cmj/train_mbio_e2_20261118.py'), 'training script')
        windows = lines(f'{config}/train/loss_windows.jsonl')
        require(sha(ROOT / config / 'train/loss_windows.jsonl') == cfg['loss_windows_sha256'], 'window trace SHA')
        require([w['step'] for w in windows] == list(range(1, 135)), 'window steps')
        weighted_samples = 0; token_count = 0; max_ce_error = 0.
        for w in windows:
            details = w['microbatches_detail']; n = sum(d['supervised_tokens'] for d in details)
            require(len(details) == w['microbatches'] == (16 if w['step'] < 134 else 13), 'actual microbatches')
            require(n == w['loss_denominator'] == w['effective_tokens'], 'actual N')
            require(all(d['window_effective_tokens'] == n and d['global_step_before_update'] == w['step'] - 1 for d in details), 'window alignment')
            close(w['weighted_loss'], sum(d['weighted_contribution'] for d in details), 'loss trace sum')
            close(w['weighted_token_sum'], sum(d['weight'] * d['supervised_tokens'] for d in details), 'weighted token sum')
            for d in details:
                require(d['weight'] in (1., weight), 'class weight')
                expected = d['unweighted_ce_sum'] * d['weight'] / n
                close(d['weighted_contribution'], expected, 'weighted CE / unweighted N', 2e-7)
                max_ce_error = max(max_ce_error, abs(d['weighted_contribution'] - expected))
                weighted_samples += d['weight'] == weight
            token_count += n
        require(weighted_samples == 630 and token_count == 20042, 'observed weighting/token totals')
        request = obj(f'{config}/training_request.json')
        require(request['initialization'] == 'fresh_official_base' and request['seed'] == 42, 'fresh training')
        command = request['command']
        require('--resume' not in ' '.join(command) and '--adapter' not in command, 'no resume/old adapter')
        require(command[command.index('--na-weight') + 1] == str(weight), 'training weight argument')
        require((ROOT / config / 'train.run.exit_code.txt').read_text().strip() == '0', 'training exit')
        trainings[config] = dict(na_weight=weight, optimizer_steps=134, full_windows=133, tail_microbatches=13,
                                tail_tokens=windows[-1]['effective_tokens'], supervised_tokens=token_count,
                                weighted_samples=weighted_samples, training_time_minutes=cfg['training_time_minutes'],
                                max_trace_loss_abs_error=max_ce_error)
        for cp in [100, 134]:
            state = obj(f'{config}/train/checkpoint-{cp}/trainer_state.json')
            require(state['global_step'] == cp and state['max_steps'] == 134, 'checkpoint state')
            if cp == 134:
                require(state['epoch'] == 1., 'one epoch')
            require((ROOT / config / f'dev{cp}.run.exit_code.txt').read_text().strip() == '0', 'Dev exit')
            req = obj(f'{config}/dev{cp}_request.json'); cmd = req['command']
            require(req['seed'] == 42 and cmd[cmd.index('--split') + 1] == 'dev', 'Dev request')
            require(cmd[cmd.index('--adapter') + 1].endswith(f'/{config}/train/checkpoint-{cp}'), 'correct checkpoint')
            stem = f'{config}/dev_ckpt{cp}/Mbio_E2_{config}_ckpt{cp}_dev'
            rows, pred, full, short = metrics(stem + '_predictions.jsonl')
            stored = obj(stem + '_metrics.json'); subset(stored, full, stem)
            subset(stored, dict(split='dev', max_new_tokens=512, max_length=5120, retry_count=0, enable_thinking=False,
                                prediction_sha256=sha(ROOT / (stem + '_predictions.jsonl')),
                                inputs_sha256=sha(ROOT / 'source/inputs/dev.inputs.jsonl'), gold_sha256=sha(ROOT / 'source/inputs/dev.gold.jsonl')), stem)
            gate_results = {k: short[k] >= v if k != 'invalid_count' else short[k] == v for k, v in gates.items()}
            expected = next(u for u in summary['units'] if u['config'] == config and u['checkpoint'] == cp)
            subset(expected, short, 'summary unit')
            require(gate_results == expected['suggested_gates_exact_unrounded'] and all(gate_results.values()) == expected['all_suggested_gates_met'], 'gate decisions')
            old = all_predictions[('baseline', cp)]
            changes = {label: dict(repaired=sum(gold[c] == label and old[c] != gold[c] and pred[c] == gold[c] for c in order),
                                   regressed=sum(gold[c] == label and old[c] == gold[c] and pred[c] != gold[c] for c in order)) for label in LABELS}
            units.append(dict(config=config, checkpoint=cp, na_weight=weight, metrics=full, six_metrics=short,
                              gates=gate_results, all_suggested_gates_met=all(gate_results.values()),
                              same_step_changes=changes, prediction_sha256=sha(ROOT / (stem + '_predictions.jsonl'))))
            all_predictions[(config, cp)] = pred
    comparison = csv_rows('per_record_dev_comparison.csv')
    require(len(comparison) == len({(r['config'], r['checkpoint'], r['claim_id']) for r in comparison}) == 1264, 'comparison count/duplicates')
    for row in comparison:
        key = (row['config'], int(row['checkpoint'])); c = row['claim_id']; pred = all_predictions[key][c]
        old = all_predictions[('baseline', key[1])][c]
        subset(row, dict(split='sarol:dev', gold=gold[c], baseline_prediction_same_step=old, new_prediction=pred,
                         changed=str(old != pred), correct=str(gold[c] == pred),
                         failure_reason='' if pred == gold[c] else 'gold_label_mismatch_cause_not_adjudicated'), 'comparison')
    recovery = obj('summary_recovery_20261119.json'); status = obj('status.json')
    require(status['status'] == 'completed' and status['prediction_records'] == 1264 and status['test_run'] is False, 'status')
    require(len(status['completed_stages']) == 6 and status['postprocessing_recovered'], 'recovery status')
    require(recovery['frozen_package_sha256'] == PACKAGE_SHA and recovery['recovery_script_sha256'] == sha(ROOT / 'summary_recovery_20261119.py') == sha(HERE / 'repair_mbio_e2_summary_20261119.py'), 'recovery provenance')
    for k in ['training_rerun', 'inference_rerun', 'test_run', 'torch_imported', 'model_loaded', 'GPU_used']:
        require(recovery[k] is False, 'recovery scope: ' + k)
    require(recovery['original_failure_status_sha256'] == sha(ROOT / 'status.failed_before_summary_recovery_20261119.json'), 'original failure retained')
    artifacts = obj('adapter_artifacts.json'); server_only = []; locally_checked = 0
    for name, expected in recovery['protected_artifacts_sha256_before_and_after'].items():
        path = ROOT / ('launcher_snapshot.log' if name == 'launcher.log' else name)
        if path.exists():
            require(sha(path) == expected, 'protected artifact: ' + name); locally_checked += 1
        else:
            config, train, cp, filename = name.split('/')
            require(train == 'train' and filename in ('adapter_model.safetensors', 'tokenizer.json'), 'unexpected absent artifact')
            require(artifacts[config][cp][filename]['sha256'] == expected, 'server weight hash consistency')
            server_only.append(name)
    require(len(server_only) == 8, 'six adapter tensor files plus two final tokenizer copies absent')
    for config in ['w15', 'w20']:
        require(artifacts[config]['final_adapter']['adapter_model.safetensors']['sha256'] == artifacts[config]['checkpoint-134']['adapter_model.safetensors']['sha256'], 'recorded final adapter match')
    receipt = dict(status='E2_LOCAL_RETURN_AUDIT_PASS_NO_SUGGESTED_GATE_PASS', checked_utc=datetime.now(timezone.utc).isoformat(),
                   archive=ARCHIVE.name, archive_sha256=ARCHIVE_SHA, archive_bytes=ARCHIVE.stat().st_size,
                   payload_files=83, frozen_source_files=21, training_configs=2, dev_units=4,
                   unique_dev_records=316, new_prediction_records=1264, baseline_records_recomputed=632,
                   original_six_stage_exit_codes=[0] * 6, training_audit=trainings, baseline=baselines, units=units,
                   protected_files_locally_hashed=locally_checked, server_only_hash_records=server_only,
                   tensor_bytes_independently_verified_locally=False, cpu_only=True, test_run=False,
                   selected_final_model=None, any_suggested_gate_pass=any(u['all_suggested_gates_met'] for u in units),
                   new_joint_acceptance=False, scripts_executed_from_return=False,
                   limitation='Weights are not in the compact return; server hash records checked for internal consistency only. Small CPU tests are not 27B/BF16 equivalence. Single seed; errors are versus frozen gold, not new human adjudication.')
    output = ROOT / 'local_validation_20261119.json'
    output.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print('E2_LOCAL_RETURN_AUDIT_PASS files=83 dev_units=4 predictions=1264 all_suggested_gate_pass=0')
    print(json.dumps(dict(training=trainings, locally_hashed=locally_checked, server_only=len(server_only),
                          units=[{k:u[k] for k in ['config','checkpoint','six_metrics','same_step_changes']} for u in units]), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
