"""Reproducible E2 package builder. Uses archived LF source, not worktree CRLF."""
from pathlib import Path
import hashlib, json, zipfile, difflib, ast

WEEK = Path(__file__).resolve().parent
ROOT = WEEK.parent
REPO = ROOT / '_route1_test_pair_publish_20261019'
OLD = REPO / 'results/route1_qwen38_v3/2026-10-25/mbio_reproduction/corrected_20261031'
sha = lambda b: hashlib.sha256(b).hexdigest()

def build():
    original = (OLD/'source/code/cmj/route1_qwen38_train_sarol_memopt_v1.py').read_bytes()
    assert sha(original)=='9a47a2daa2c92b19d6274e26b526075a5402406e3de068852585ff32818e4aba'
    text = original.decode('utf-8')
    def replace(a,b):
        nonlocal text
        assert text.count(a)==1, a
        text=text.replace(a,b)
    start=text.index('class SupervisedLogitsTrainer(Trainer):')
    end=text.index('\ndef main():',start)
    text=text[:start]+'from mbio_e2_loss_20261118 import E2Trainer as SupervisedLogitsTrainer, E2Collator, WindowAudit\n\n'+text[end:]
    replace(text[:text.index('import os,')], '"""E2 class-weighted Sarol training, derived from corrected trainer 9a47a2da.\nIndependent adapter from official base; effective-token window denominator.\n"""\n')
    replace('MAX_LENGTH = 4096','MAX_LENGTH = 5120')
    replace('def build_dataset(records, tokenizer, max_length=MAX_LENGTH):','def build_dataset(records, tokenizer, max_length, na_weight):')
    replace('return Dataset.from_list([encode_assistant_record(record, tokenizer, max_length) for record in records])',
        'return Dataset.from_list([{**encode_assistant_record(record, tokenizer, max_length),\n        "example_weight": na_weight if record["label"] == "NOT_ACCURATE" else 1.0} for record in records])')
    replace('    args = parser.parse_args()', '''    parser.add_argument("--na-weight", required=True, type=float, choices=(1.5, 2.0))
    args = parser.parse_args()
    if args.smoke or args.input_smoke or args.max_samples is not None or args.epochs != 1 or args.max_length != 5120:
        parser.error("E2 freezes full Train, one epoch, max_length=5120")
    if args.inputs is None or args.gold is None:
        parser.error("E2 requires explicit frozen Train paths")
    if Path(args.output_dir).exists() and any(Path(args.output_dir).iterdir()):
        parser.error("Refusing to reuse a nonempty training directory")
    for path, expected in [(args.inputs,"712338b41e7f1b56b8a4cb8a75018a57bab89706ed0b6d9f4a2e7dc8bd0d0180"),
                           (args.gold,"f245b94aafc67934b43c760a1d6c68b0f1042d7561f493280c77d49467c1fad8")]:
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("Frozen Train hash differs")''')
    replace('    train_dataset = build_dataset(train_records, tokenizer, args.max_length)', '''    if len(train_records) != 2141 or label_counts != {"ACCURATE":1368,"NOT_ACCURATE":630,"IRRELEVANT":143}:
        raise ValueError("Train count/class distribution differs")
    train_dataset = build_dataset(train_records, tokenizer, args.max_length, args.na_weight)''')
    text=text.replace('AssistantOnlyCollator(tokenizer)', 'E2Collator(tokenizer)')
    replace('        dataloader_pin_memory=False,','        dataloader_pin_memory=False,\n        remove_unused_columns=False,')
    replace('    start_time = time.time()','''    if trainer.accelerator.gradient_accumulation_steps != 1:
        raise ValueError("Unexpected outer accumulation scaling")
    trainer.add_callback(WindowAudit(trainer, Path(args.output_dir)/"loss_windows.jsonl"))
    start_time = time.time()''')
    replace('    elapsed = time.time() - start_time', '''    elapsed = time.time() - start_time
    windows = [json.loads(line) for line in (Path(args.output_dir)/"loss_windows.jsonl").read_text().splitlines()]
    if trainer.state.global_step != 134 or len(windows) != 134:
        raise ValueError("Expected 134 optimizer updates")
    if [row["microbatches"] for row in windows] != [16]*133+[13]:
        raise ValueError("Full/tail window counts differ")
    if sum(row["effective_tokens"] for row in windows) != 20042:
        raise ValueError("Full Train supervision token count differs")''')
    replace('"loss_implementation": "experimental supervised-position logits; causal next-token mean cross-entropy",',
        '''"loss_implementation": "sum(weight * assistant CE) / actual unweighted effective-token window N",
        "na_weight": args.na_weight,
        "other_class_weight": 1.0,
        "weight_scope": "all supervised assistant JSON and EOS tokens of the sample",
        "outer_extra_division": False,
        "initialization": "fresh LoRA on official base, no old adapter or checkpoint resume",
        "baseline_script_sha256": "9a47a2daa2c92b19d6274e26b526075a5402406e3de068852585ff32818e4aba",
        "derived_script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "loss_windows_sha256": hashlib.sha256((Path(args.output_dir)/"loss_windows.jsonl").read_bytes()).hexdigest(),''')
    ast.parse(text)
    (WEEK/'train_mbio_e2_20261118.py').write_bytes(text.encode())
    (WEEK/'mbio_e2_training_changes_20261118.diff').write_text(''.join(difflib.unified_diff(original.decode().splitlines(True),text.splitlines(True),fromfile='archived_corrected_trainer',tofile='E2_weighted_trainer')),encoding='utf-8')
    files={'__main__.py':(WEEK/'run_mbio_e2_20261118.py').read_bytes(),
        'code/cmj/train_mbio_e2_20261118.py':text.encode(),
        'source/baseline_train.py':original,
        'source/training_changes.diff':(WEEK/'mbio_e2_training_changes_20261118.diff').read_bytes()}
    for name in ['mbio_e2_loss_20261118.py','check_mbio_e2_loss_20261118.py']:
        files['code/'+name]=(WEEK/name).read_bytes()
    for name in ['code/cmj/route1_qwen38_eval_v1.py','code/shared/route1_qwen38/data_contract.py']:
        files[name]=(OLD/'source'/name).read_bytes()
    assert sha(files['code/cmj/route1_qwen38_eval_v1.py'])=='c5a5862512911c37bad0e131d8f7342658c78443f8c1df3a5b0e4ea81eaa1d42'
    assert sha(files['code/shared/route1_qwen38/data_contract.py'])=='93e881ea4a9d8dc92c897a87862a185bd5527ee58f31567472e29a8ef7261776'
    for name in ['code/shared/__init__.py','code/shared/route1_qwen38/__init__.py','code/cmj/__init__.py']:
        files[name]=b''
    files['code/eval_seed42.py']=b'import runpy, sys\nfrom pathlib import Path\nfrom transformers import set_seed\nset_seed(42)\nrunpy.run_path(str(Path(__file__).parent / "cmj/route1_qwen38_eval_v1.py"), run_name="__main__")\n'
    data=REPO/'results/route1_qwen38_v2/2026-10-15/sarol'
    expected=['712338b41e7f1b56b8a4cb8a75018a57bab89706ed0b6d9f4a2e7dc8bd0d0180','f245b94aafc67934b43c760a1d6c68b0f1042d7561f493280c77d49467c1fad8','2c0690ab3a0c50cc63c47bf0db06f63895de51513d1257ecf4aeb051d1e64403','d1d0362dba636ea5c93803c50671ca822bd5c1cd058db10bc261eda6386823c4']
    for name,digest in zip(['train.inputs.jsonl','train.gold.jsonl','dev.inputs.jsonl','dev.gold.jsonl'],expected):
        files['inputs/'+name]=(data/name).read_bytes()
        assert sha(files['inputs/'+name])==digest
    files['inputs/gold_mapping-dev.csv']=(REPO/'data/quality_v1/sarol/gold_mapping-dev.csv').read_bytes()
    for step in [100,134]:
        p=OLD/f'dev_selection/checkpoint-{step}/Mbio_corrected_ckpt{step}_dev_predictions.jsonl'
        files[f'baseline/ckpt{step}.jsonl']=p.read_bytes()
    oldpre=json.loads((WEEK/'A100_E4E5_回传/mbio_e4e5_20261118T064653_728085Z/preflight.json').read_text(encoding='utf-8'))
    identity={'model_metadata':oldpre['model_metadata_sha256'],
        'effective_chat_template_sha256':oldpre['effective_chat_template_sha256'],
        'generation_config_sha256':oldpre['generation_config_sha256'],
        'model_shards':oldpre['model_shards'],
        'versions':{'torch':'2.11.0','transformers':'5.8.0','peft':'0.21.2','accelerate':'1.14.0','datasets':'5.0.0','bitsandbytes':'0.50.2'}}
    files['identities.json']=(json.dumps(identity,ensure_ascii=False,indent=2)+'\n').encode()
    config={'version':'mbio_e2_weighted_20261118','na_weights':[1.5,2.0],'seed':42,'fresh_base_each_config':True,
        'train_records':2141,'dev_records':316,'input_candidates':10,'max_length':5120,'max_new_tokens':512,
        'epochs':1,'microbatch':1,'gradient_accumulation':16,'lr':1e-4,'save_checkpoints':[100,134],
        'objective':'sum_i(w_i * sum_assistant_tokens CE_i) / actual unweighted effective-token window N',
        'new_training_configs':2,'dev_evaluation_units':4,'auto_extend_to_other_experiments':False,
        'overall_budget_limit':6,'stop_rule':'Stop path after 3 consecutive configs without simultaneous Macro-F1/NA recall improvement; this package runs only two configs.',
        'suggested_gates_not_final':{'macro_f1':0.5970,'na_recall':0.5545,'etiquette_recall':0.70,'non_etiquette_na_recall':0.44,'accurate_recall':0.80,'invalid_count':0},
        'test_run':False,'auto_checkpoint_promotion':False}
    files['experiment.json']=(json.dumps(config,ensure_ascii=False,indent=2)+'\n').encode()
    for name,b in files.items():
        if name.endswith('.py'):ast.parse(b.decode('utf-8'))
    manifest={k:sha(v) for k,v in files.items()}
    files['package_manifest.json']=(json.dumps(manifest,indent=2)+'\n').encode()
    package=WEEK/'mbio_e2_run_20261118.pyz'
    with zipfile.ZipFile(package,'w',zipfile.ZIP_DEFLATED) as z:
        for name,b in sorted(files.items()):
            info=zipfile.ZipInfo(name,(2026,11,18,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED
            z.writestr(info,b)
    digest=sha(package.read_bytes())
    Path(str(package)+'.sha256').write_text(f'{digest}  {package.name}\n',encoding='ascii')
    print('BUILT',package.name,'files=',len(manifest),'sha256=',digest,'bytes=',package.stat().st_size)

if __name__=='__main__':build()
