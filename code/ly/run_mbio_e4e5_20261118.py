"""Frozen Sarol Dev E4/E5 launcher. Execute the packaged .pyz on A100."""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import traceback
import zipfile
from datetime import datetime, timezone

MODEL = Path('/home/admire/models/Qwen3.8-27B')
TRAIN = Path('/home/admire/citation_integrity_member2/incoming/quality_v1_20261009/cmj_sarol_mbio_corrected_20261031/train')
RUN_BASE = Path('/home/admire/citation_integrity_member2/incoming/quality_v1_20261009')
LATEST = Path('/home/admire/mbio_e4e5_latest_20261118.txt')
PACKAGE = Path(sys.argv[0]).resolve()


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write_json(path, value):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def rows(path):
    return [json.loads(line) for line in Path(path).read_text(encoding='utf-8').splitlines() if line.strip()]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unpack(destination=None):
    with zipfile.ZipFile(PACKAGE) as archive:
        manifest = json.loads(archive.read('package_manifest.json'))
        names = set(archive.namelist())
        require(names == set(manifest) | {'package_manifest.json'}, 'Package member set differs')
        for name, expected in manifest.items():
            data = archive.read(name)
            require(hashlib.sha256(data).hexdigest() == expected, f'Package hash differs: {name}')
            require(not Path(name).is_absolute() and '..' not in Path(name).parts, 'Unsafe package path')
            if destination is not None:
                target = Path(destination) / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
    return manifest


def check_inputs(source, model_path):
    identities = read_json(source / 'identities.json')
    model_files = {}
    for name, expected in identities['model_metadata'].items():
        if name == 'chat_template.jinja' and not (model_path / name).is_file():
            continue
        actual = sha(model_path / name)
        require(actual == expected, f'Official model metadata hash differs: {name}')
        model_files[name] = actual
    from transformers import AutoTokenizer
    tokenizer = AutoTokenizer.from_pretrained(model_path, local_files_only=True, trust_remote_code=True)
    effective_template_sha = hashlib.sha256(tokenizer.get_chat_template().encode('utf-8')).hexdigest()
    require(effective_template_sha == identities['model_metadata']['chat_template.jinja'], 'Effective chat template differs')
    manifest = read_json(source / 'inputs/manifest.json')
    lengths = []
    seen = set()
    for group, count in (('e4', 24), ('e5', 10)):
        unit = manifest['outputs'][group]
        for kind in ('input', 'gold'):
            require(sha(source / 'inputs' / unit[kind]['path']) == unit[kind]['sha256'], f'{group} {kind} differs')
        inputs = rows(source / 'inputs' / unit['input']['path'])
        gold = rows(source / 'inputs' / unit['gold']['path'])
        ids = [str(row['claim_id']) for row in inputs]
        require(ids == unit['claim_ids'] and len(ids) == count, f'{group} IDs differ')
        require(ids == [str(row['claim_id']) for row in gold], f'{group} gold order differs')
        require(len(set(ids)) == count and not (seen & set(ids)), 'Duplicate group IDs')
        seen.update(ids)
        require(all(row['label'] == 'NOT_ACCURATE' for row in gold), 'Unexpected frozen subgroup label')
        for record in inputs:
            messages = [{'role': 'system', 'content': record['system_prompt']}, {'role': 'user', 'content': record['user_prompt']}]
            text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True, enable_thinking=False)
            tokens = tokenizer(text, add_special_tokens=False, truncation=False)['input_ids']
            lengths.append({'group': group, 'claim_id': str(record['claim_id']), 'input_tokens': len(tokens), 'total_budget': len(tokens) + 512})
    overlength = [row for row in lengths if row['total_budget'] > 5120]
    require(not overlength, f'Overlength inputs: {overlength}')
    return {'status': 'INPUTS_PASS', 'model_loaded': False, 'records': 34,
            'model_metadata_sha256': model_files, 'effective_chat_template_sha256': effective_template_sha, 'lengths': lengths,
            'max_input_tokens': max(row['input_tokens'] for row in lengths)}


def check_runtime(source, args):
    result = check_inputs(source, args.model_path)
    identities = read_json(source / 'identities.json')
    result['adapters'] = {}
    for step in (100, 134):
        directory = args.train_root / f'checkpoint-{step}'
        hashes = {}
        for name, expected in identities['adapters'][str(step)].items():
            hashes[name] = sha(directory / name)
            require(hashes[name] == expected, f'checkpoint-{step} hash differs: {name}')
        weights = directory / 'adapter_model.safetensors'
        require(weights.stat().st_size == 318835672, f'checkpoint-{step} weight size differs')
        hashes['adapter_model.safetensors'] = sha(weights)
        require(read_json(directory / 'trainer_state.json')['global_step'] == step, 'Checkpoint step differs')
        result['adapters'][str(step)] = {'path': str(directory), 'sha256': hashes,
            'weight_reference_available': step == 134}
    index = read_json(args.model_path / 'model.safetensors.index.json')
    shards = sorted(set(index['weight_map'].values()))
    result['model_shards'] = {name: (args.model_path / name).stat().st_size for name in shards}
    require(all(size > 0 for size in result['model_shards'].values()), 'Empty model shard')
    result['model_shards_check'] = 'presence_and_sizes; full shard SHA256 not repeated'
    generation_config = args.model_path / 'generation_config.json'
    result['generation_config_sha256'] = sha(generation_config) if generation_config.is_file() else None
    result['python'] = sys.version
    result['versions'] = {name: importlib.metadata.version(name) for name in ('torch', 'transformers', 'peft', 'accelerate', 'bitsandbytes')}
    result['gpu_inventory'] = subprocess.check_output(['nvidia-smi', '--query-gpu=index,name,memory.used,memory.free,utilization.gpu', '--format=csv'], text=True)
    result['status'] = 'PREFLIGHT_PASS'
    return result


def summarize(source, output):
    sys.path.insert(0, str(source / 'code'))
    from shared.route1_qwen38.data_contract import compute_metrics, parse_label
    retrieval = read_json(source / 'retrieval_diagnostics.json')
    summary = []
    changes = []
    for step in (100, 134):
        baseline = {str(row['claim_id']): row for row in rows(source / f'baseline/ckpt{step}.jsonl')}
        for group in ('e4', 'e5'):
            name = f'Mbio_corrected_ckpt{step}_{group}'
            stage = output / f'ckpt{step}_{group}'
            predictions = rows(stage / f'{name}_dev_predictions.jsonl')
            gold = rows(source / f'inputs/{group}.gold.jsonl')
            require([str(row['claim_id']) for row in predictions] == [str(row['claim_id']) for row in gold], 'Incomplete or reordered predictions')
            for prediction, target in zip(predictions, gold):
                require(prediction['gold'] == target['label'], 'Prediction gold mismatch')
                require(prediction['pred'] == parse_label(prediction['raw_output']), 'Stored prediction parse mismatch')
            recalculated = compute_metrics([row['pred'] for row in predictions], [row['label'] for row in gold])
            stored = read_json(stage / f'{name}_dev_metrics.json')
            require(all(stored[key] == val for key, val in recalculated.items()), 'Metrics recalculation differs')
            require(stored['prediction_sha256'] == sha(stage / f'{name}_dev_predictions.jsonl'), 'Prediction hash mismatch')
            require(stored['inputs_sha256'] == sha(source / f'inputs/{group}.inputs.top20.jsonl'), 'Input hash mismatch')
            require(stored['gold_sha256'] == sha(source / f'inputs/{group}.gold.jsonl'), 'Gold hash mismatch')
            old_correct = sum(baseline[str(row['claim_id'])]['pred'] == row['label'] for row in gold)
            summary.append({'checkpoint': step, 'group': group, 'total': len(gold),
                'baseline_correct_top10': old_correct, 'new_correct_top20': recalculated['correct'],
                'baseline_na_recall': old_correct / len(gold),
                'new_na_recall': recalculated['per_class']['NOT_ACCURATE']['recall'],
                'subset_macro_f1_fixed_three_labels': recalculated['macro_f1'],
                'invalid_count': recalculated['invalid_count']})
            for row in predictions:
                cid = str(row['claim_id'])
                old_pred = baseline[cid]['pred']
                evidence = retrieval[group][cid]
                reason = ''
                if row['pred'] == 'INVALID':
                    reason = 'invalid_label_format'
                elif row['pred'] != row['gold']:
                    if not evidence['top20_document_hit']:
                        reason = 'annotated_document_not_retrieved'
                    elif not evidence['top20_sentence_hit']:
                        reason = 'annotated_sentence_not_retrieved'
                    else:
                        reason = 'annotated_sentence_visible_classification_incorrect'
                changes.append({'split': 'sarol:dev', 'checkpoint': step, 'group': group,
                    'claim_id': cid, 'gold': row['gold'], 'baseline_prediction_top10': old_pred,
                    'prediction_top20': row['pred'], 'changed': old_pred != row['pred'],
                    'correct': row['pred'] == row['gold'], 'failure_category': reason,
                    'input_tokens': row['input_tokens'], 'output_tokens': row['output_tokens'],
                    'generation_at_token_limit': row['generation_at_token_limit'], **evidence})
    with (output / 'per_record_comparison.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(changes[0]))
        writer.writeheader()
        writer.writerows(changes)
    result = {'status': 'ALL_4_UNITS_COMPLETE', 'units': summary, 'prediction_records': len(changes),
        'unique_dev_records': 34, 'metric_scope': 'E4 and E5 are NOT_ACCURATE-only subgroups; Macro-F1 is subgroup-only.',
        'full_316_dev_macro_f1': None, 'test_run': False}
    write_json(output / 'summary.json', result)
    return result


def archive_output(output):
    sys.stdout.flush()
    sys.stderr.flush()
    launcher_log = output / 'launcher.log'
    if launcher_log.is_file():
        (output / 'launcher_snapshot.log').write_bytes(launcher_log.read_bytes())
    manifest = {p.relative_to(output).as_posix(): sha(p) for p in output.rglob('*')
                if p.is_file() and p.name not in ('return_manifest.json', 'launcher.log')}
    write_json(output / 'return_manifest.json', manifest)
    archive_path = Path(str(output) + '.tar.gz')
    with tarfile.open(archive_path, 'x:gz') as archive:
        for relative in sorted(manifest):
            archive.add(output / relative, arcname=f'{output.name}/{relative}', recursive=False)
        archive.add(output / 'return_manifest.json', arcname=f'{output.name}/return_manifest.json', recursive=False)
    checksum = sha(archive_path)
    Path(str(archive_path) + '.sha256').write_text(f'{checksum}  {archive_path.name}\n', encoding='ascii')
    print(f'RETURN_ARCHIVE={archive_path}\nRETURN_SHA256={checksum}', flush=True)


def run(args):
    output = args.output
    source = output / 'source'
    status = {'status': 'preflight', 'units_completed': 0, 'expected_units': 4, 'pid': os.getpid()}
    try:
        unpack(source)
        preflight = check_runtime(source, args)
        write_json(output / 'preflight.json', preflight)
        print('PREFLIGHT_PASS records=34 model_loaded=false', flush=True)
        for step in (100, 134):
            for group in ('e4', 'e5'):
                unit = f'ckpt{step}_{group}'
                stage = output / unit
                stage.mkdir()
                command = [sys.executable, '-u', str(source / 'eval_seeded.py'),
                    '--model-path', str(args.model_path), '--adapter', str(args.train_root / f'checkpoint-{step}'),
                    '--inputs', str(source / f'inputs/{group}.inputs.top20.jsonl'),
                    '--gold', str(source / f'inputs/{group}.gold.jsonl'), '--split', 'dev',
                    '--model-name', f'Mbio_corrected_ckpt{step}_{group}', '--output-dir', str(stage),
                    '--max-length', '5120', '--max-new-tokens', '512']
                write_json(stage / 'command.json', command)
                status.update(status='running', current_unit=unit)
                write_json(output / 'status.json', status)
                print(f'START {unit}', flush=True)
                with (stage / 'run.log').open('w', encoding='utf-8') as log:
                    process = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=False)
                (stage / 'exit_code.txt').write_text(str(process.returncode) + '\n', encoding='ascii')
                require(process.returncode == 0, f'{unit} failed with exit code {process.returncode}; see {stage}/run.log')
                status['units_completed'] += 1
                print(f'END {unit} exit_code=0', flush=True)
        result = summarize(source, output)
        status.update(status='completed', prediction_records=result['prediction_records'])
        print(json.dumps(result, ensure_ascii=False), flush=True)
    except Exception as exc:
        status.update(status='failed', error=f'{type(exc).__name__}: {exc}')
        traceback.print_exc()
    status['finished_utc'] = datetime.now(timezone.utc).isoformat()
    write_json(output / 'status.json', status)
    (output / 'exit_code.txt').write_text('0\n' if status['status'] == 'completed' else '1\n', encoding='ascii')
    archive_output(output)
    return 0 if status['status'] == 'completed' else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['verify', 'check-inputs', 'preflight', 'launch', 'status', 'run', 'verify-return'])
    parser.add_argument('--gpu', type=int)
    parser.add_argument('--model-path', type=Path, default=MODEL)
    parser.add_argument('--train-root', type=Path, default=TRAIN)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--archive', type=Path)
    args = parser.parse_args()
    if args.action == 'verify-return':
        archive_path = args.archive
        expected = Path(str(archive_path) + '.sha256').read_text(encoding='utf-8').split()[0]
        require(sha(archive_path) == expected, 'Downloaded archive SHA256 differs')
        with tarfile.open(archive_path) as archive:
            members = {member.name: member for member in archive if member.isfile()}
            manifests = [name for name in members if name.endswith('/return_manifest.json')]
            require(len(manifests) == 1, 'Missing or ambiguous return manifest')
            manifest_name = manifests[0]
            prefix = manifest_name.rsplit('/', 1)[0]
            manifest = json.load(archive.extractfile(manifest_name))
            require(set(members) == {f'{prefix}/{name}' for name in manifest} | {manifest_name}, 'Return file set differs')
            for name, digest in manifest.items():
                require(hashlib.sha256(archive.extractfile(f'{prefix}/{name}').read()).hexdigest() == digest, f'Returned file differs: {name}')
            status = json.load(archive.extractfile(f'{prefix}/status.json'))
        print(f'DOWNLOAD_AND_CONTENT_SHA256_OK files={len(manifest)} run_status={status["status"]}')
        return 0
    if args.action == 'status':
        output = args.output or Path(LATEST.read_text(encoding='utf-8').strip())
        status_path = output / 'status.json'
        if not status_path.exists():
            print(f'Preparing run; log={output}/launcher.log')
            return 0
        status = read_json(status_path)
        print(json.dumps(status, ensure_ascii=False, indent=2))
        log = output / status.get('current_unit', '') / 'run.log'
        if log.is_file():
            print('\n'.join(log.read_text(encoding='utf-8', errors='replace').splitlines()[-8:]))
        print(f'OUTPUT_DIR={output}')
        print(f'RETURN_READY={Path(str(output) + ".tar.gz.sha256").is_file()}')
        return 0
    unpack()
    if args.action == 'verify':
        print('EXECUTION_PACKAGE_VERIFIED model_loaded=false')
        return 0
    if args.action in ('check-inputs', 'preflight'):
        os.environ['CUDA_VISIBLE_DEVICES'] = ''
        with tempfile.TemporaryDirectory(prefix='mbio_e4e5_') as directory:
            source = Path(directory)
            unpack(source)
            result = check_inputs(source, args.model_path) if args.action == 'check-inputs' else check_runtime(source, args)
            if args.output:
                args.output.mkdir(parents=True, exist_ok=True)
                write_json(args.output / 'preflight.json', result)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.action == 'run':
        return run(args)
    require(sys.platform == 'linux', 'launch must run on A100 Linux')
    require(args.gpu is not None and args.gpu >= 0, 'Specify a physical GPU with --gpu')
    inventory = subprocess.check_output(['nvidia-smi', '--query-gpu=index', '--format=csv,noheader'], text=True)
    require(str(args.gpu) in inventory.split(), 'Selected GPU not found')
    output = args.output or RUN_BASE / ('mbio_e4e5_' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ'))
    output.mkdir(parents=True, exist_ok=False)
    command = [sys.executable, '-u', str(PACKAGE), 'run', '--output', str(output),
               '--model-path', str(args.model_path), '--train-root', str(args.train_root)]
    env = dict(os.environ, CUDA_VISIBLE_DEVICES=str(args.gpu), PYTHONUNBUFFERED='1',
               TOKENIZERS_PARALLELISM='false', PYTHONHASHSEED='42', PYTHONDONTWRITEBYTECODE='1', HF_HUB_OFFLINE='1')
    write_json(output / 'launch_request.json', {'command': command, 'physical_gpu': args.gpu,
               'seed': 42, 'package_sha256': sha(PACKAGE), 'status': 'launch_requested'})
    with (output / 'launcher.log').open('w', encoding='utf-8') as log:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log,
                                   stderr=subprocess.STDOUT, env=env, start_new_session=True)
    LATEST.write_text(str(output) + '\n', encoding='utf-8')
    print(f'E4E5_PID={process.pid}\nOUTPUT_DIR={output}\nLOG={output}/launcher.log')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f'E4E5_ERROR {type(error).__name__}: {error}', file=sys.stderr)
        raise SystemExit(1)
