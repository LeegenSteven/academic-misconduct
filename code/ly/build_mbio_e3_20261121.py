"""Build one isolated E3 experiment from the verified E2 package and Chen manifest."""
from pathlib import Path
import ast, csv, difflib, hashlib, io, json, random, zipfile
from collections import Counter

WEEK = Path(__file__).resolve().parent
ROOT = WEEK.parent
PEER = WEEK / '陈明进_E3与E4E5回传_20261121'
sha = lambda b: hashlib.sha256(b).hexdigest()
dump = lambda x: (json.dumps(x, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
jsonl = lambda rs: ''.join(json.dumps(r, ensure_ascii=False, separators=(',', ':'))+'\n' for r in rs).encode('utf-8')


def build():
    e2 = WEEK/'mbio_e2_run_20261118.pyz'
    assert sha(e2.read_bytes()) == '25434c009fd47d65d0db84bda4e51c1f53c09c8d88940d130d51e7eeb16218cf'
    with zipfile.ZipFile(e2) as z:
        old = {n: z.read(n) for n in z.namelist()}
    for n,h in json.loads(old['package_manifest.json']).items(): assert sha(old[n]) == h
    sample = (PEER/'Mbio_E3_抽样清单_20261119.csv').read_bytes()
    assert sha(sample) == '8ae1648fa4433f281b4fcc500e41001ee1fd394fa80a5938e660588c0897410b'
    samples = list(csv.DictReader(io.StringIO(sample.decode('utf-8-sig'), newline='')))
    mapping = (ROOT/'_route1_test_pair_publish_20261019/data/quality_v1/sarol/gold_mapping-train.csv').read_bytes()
    assert sha(mapping) == '1192d29eaecb2583bbb0cda595af90a9c6b9a7337f2a44c83378ee72338e4b36'
    raw = list(csv.DictReader(io.StringIO(mapping.decode('utf-8-sig'), newline='')))
    rng = random.Random(42); rebuilt = []
    for family, quota in [('SUPPORT',1499),('ETIQUETTE',428),('IRRELEVANT',214)]:
        pool = sorted([x for x in raw if (x['raw_label'] if x['raw_label'] in ('ETIQUETTE','IRRELEVANT') else 'SUPPORT') == family], key=lambda x:int(x['claim_id']))
        rng.shuffle(pool); chosen = pool[:quota] if quota <= len(pool) else pool+pool[:quota-len(pool)]
        copies = Counter()
        for x in chosen:
            cid=x['claim_id']; copies[cid]+=1
            rebuilt.append(dict(source_claim_id=cid,source_sample_id='sarol:train:'+cid,family=family,raw_label=x['raw_label'],project_label=x['project_label'],copy_index=str(copies[cid])))
    rng.shuffle(rebuilt)
    for i,x in enumerate(rebuilt,1): x.update(position=str(i),e3_claim_id=f'E3-{i:04}')
    assert samples == rebuilt and len(samples)==2141
    original_i={str(x['claim_id']):x for x in map(json.loads,old['inputs/train.inputs.jsonl'].decode().splitlines())}
    original_g={str(x['claim_id']):x for x in map(json.loads,old['inputs/train.gold.jsonl'].decode().splitlines())}
    inputs=[];gold=[]
    for s in samples:
        cid=s['source_claim_id']; assert original_g[cid]['label']==s['project_label']
        tracking={'claim_id':s['e3_claim_id'],'source_claim_id':int(cid),'source_sample_id':s['source_sample_id'],
                  'copy_index':int(s['copy_index']),'e3_position_zero_based':int(s['position'])-1}
        inputs.append({**original_i[cid],**tracking})
        gold.append({**original_g[cid],**tracking})
    files={n:b for n,b in old.items() if n.startswith('code/shared/') or n in ['code/cmj/__init__.py','code/cmj/route1_qwen38_eval_v1.py','code/eval_seed42.py','code/mbio_e2_loss_20261118.py','identities.json','inputs/dev.inputs.jsonl','inputs/dev.gold.jsonl','inputs/gold_mapping-dev.csv','baseline/ckpt100.jsonl','baseline/ckpt134.jsonl']}
    files.update({'__main__.py':(WEEK/'run_mbio_e3_20261121.py').read_bytes(),
                  'e2_runtime.py':old['__main__.py'],
                  'inputs/train_e3.inputs.jsonl':jsonl(inputs),'inputs/train_e3.gold.jsonl':jsonl(gold),
                  'inputs/e3_sampling.csv':sample,'provenance/gold_mapping-train.csv':mapping,
                  'provenance/train.inputs.jsonl':old['inputs/train.inputs.jsonl'],
                  'provenance/train.gold.jsonl':old['inputs/train.gold.jsonl'],
                  'source/E2_train.py':old['code/cmj/train_mbio_e2_20261118.py']})
    for n in ['mbio_e3_training_20261121.py','check_mbio_e3_20261121.py']:
        files['code/'+n]=(WEEK/n).read_bytes()
    text=old['code/cmj/train_mbio_e2_20261118.py'].decode()
    def replace(a,b):
        nonlocal text
        assert text.count(a)==1,a
        text=text.replace(a,b)
    replace('"""E2 class-weighted Sarol training, derived from corrected trainer 9a47a2da.\nIndependent adapter from official base; effective-token window denominator.\n"""',
            '"""E3 manifest sampling only; unit loss weights; fixed manifest execution order.\nDerived from verified E2 trainer, original source retained.\n"""')
    replace('from mbio_e2_loss_20261118 import E2Trainer as SupervisedLogitsTrainer, E2Collator, WindowAudit',
            'from mbio_e3_training_20261121 import E3Trainer as SupervisedLogitsTrainer, E3Collator as E2Collator, E3WindowAudit as WindowAudit')
    replace('"example_weight": na_weight if record["label"] == "NOT_ACCURATE" else 1.0} for record in records]',
            '"example_weight": 1.0, "e3_position": i} for i, record in enumerate(records)]')
    replace('choices=(1.5, 2.0)','choices=(1.0,)')
    replace('E2 freezes full Train, one epoch, max_length=5120','E3 freezes 2141 positions, one epoch, max_length=5120')
    replace('E2 requires explicit frozen Train paths','E3 requires explicit frozen derived Train paths')
    replace('712338b41e7f1b56b8a4cb8a75018a57bab89706ed0b6d9f4a2e7dc8bd0d0180',sha(files['inputs/train_e3.inputs.jsonl']))
    replace('f245b94aafc67934b43c760a1d6c68b0f1042d7561f493280c77d49467c1fad8',sha(files['inputs/train_e3.gold.jsonl']))
    replace('{"ACCURATE":1368,"NOT_ACCURATE":630,"IRRELEVANT":143}','{"ACCURATE":1211,"NOT_ACCURATE":716,"IRRELEVANT":214}')
    replace('    print(f"  tokenized样本: {len(train_dataset)}, 标签分布: {label_counts}")', '''    expected_tokens = [sum(v != -100 for v in row["labels"]) for row in train_dataset]
    expected_windows = [sum(expected_tokens[i:i+16]) for i in range(0, len(expected_tokens), 16)]
    if any(row["labels"][0] != -100 for row in train_dataset):
        raise ValueError("Causal position zero cannot be supervised")
    Path(args.output_dir, "tokenized_input_receipt.json").write_text(json.dumps({
        "records": len(train_records), "class_counts": label_counts,
        "supervised_tokens": sum(expected_tokens), "position_token_counts": expected_tokens,
        "window_effective_tokens": expected_windows,
        "order": "received manifest final shuffle; sequential Trainer; no extra shuffle"
    }, indent=2)+"\\n", encoding="utf-8")
    print(f"  tokenized样本: {len(train_dataset)}, 标签分布: {label_counts}")''')
    replace('        dataloader_pin_memory=False,','        dataloader_pin_memory=False,\n        train_sampling_strategy="sequential",\n        dataloader_num_workers=0,\n        dataloader_drop_last=False,')
    replace('    if sum(row["effective_tokens"] for row in windows) != 20042:\n        raise ValueError("Full Train supervision token count differs")',
            '    if [row["effective_tokens"] for row in windows] != expected_windows:\n        raise ValueError("E3 actual full/tail token denominators differ from tokenized manifest")\n    if trainer.e3_next_position != len(train_records):\n        raise ValueError("E3 actual position traversal incomplete")')
    replace('        "na_weight": args.na_weight,','        "na_weight": args.na_weight,\n        "train_sampling_strategy": "sequential",\n        "supervised_tokens": sum(expected_tokens),\n        "tail_effective_tokens": expected_windows[-1],\n        "manifest_order_executed_exactly": True,')
    files['code/cmj/train_mbio_e3_20261121.py']=text.encode('utf-8')
    files['source/E2_to_E3.diff']=''.join(difflib.unified_diff(old['code/cmj/train_mbio_e2_20261118.py'].decode().splitlines(True),text.splitlines(True),fromfile='frozen_E2_trainer',tofile='E3_manifest_trainer')).encode('utf-8')
    config=json.loads(old['experiment.json'])
    config.pop('na_weights');config.update(version='mbio_e3_fixed_sampling_20261121',new_training_configs=1,dev_evaluation_units=2,
        family_quotas={'SUPPORT':1499,'ETIQUETTE':428,'IRRELEVANT':214},
        class_counts={'ACCURATE':1211,'NOT_ACCURATE':716,'IRRELEVANT':214},
        class_weights={'ACCURATE':1.0,'NOT_ACCURATE':1.0,'IRRELEVANT':1.0},
        unique_source_ids=1946,duplicate_positions=195,max_copies=2,train_sampling_strategy='sequential',
        manifest_shuffle='single random.Random(42), numeric source IDs, family shuffles then final shuffle; no additional Trainer shuffle',
        objective='sum assistant token CE / actual unweighted effective-token total in current accumulation window',
        stop_rule='Exactly one training configuration and two Dev evaluations, then stop; no automatic fourth configuration or Test.',
        improvement_comparison='Report both same-checkpoint and historical F1/NA frontier comparisons; interpret final path decision only after comparison basis is confirmed.',
        final_path_decision='pending_comparison_basis_confirmation',
        original_E2_package_sha256=sha(e2.read_bytes()),received_sampling_sha256=sha(sample),
        original_inputs_sha256={n:sha(old['inputs/'+n]) for n in ['train.inputs.jsonl','train.gold.jsonl','dev.inputs.jsonl','dev.gold.jsonl']})
    files['experiment.json']=dump(config)
    for n,b in files.items():
        if n.endswith('.py'):ast.parse(b.decode('utf-8'))
    files['package_manifest.json']=dump({n:sha(b) for n,b in files.items()})
    package=WEEK/'mbio_e3_run_20261121.pyz'
    with zipfile.ZipFile(package,'w',zipfile.ZIP_DEFLATED) as z:
        for n,b in sorted(files.items()):
            info=zipfile.ZipInfo(n,(2026,11,21,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED;z.writestr(info,b)
    Path(str(package)+'.sha256').write_text(sha(package.read_bytes())+'  '+package.name+'\n',encoding='ascii')
    print('E3_BUILT',package.name,'members',len(files)-1,'bytes',package.stat().st_size,'sha256',sha(package.read_bytes()))


if __name__=='__main__':build()
