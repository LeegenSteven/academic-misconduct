"""CPU-only actual Trainer check: frozen order, unit weights, 16+13 and AdamW."""
import copy, importlib.metadata, json, tempfile
from pathlib import Path
from types import SimpleNamespace
import torch
from torch import nn
from transformers import TrainerCallback, TrainingArguments
from mbio_e3_training_20261121 import E3Trainer, E3Collator, E3WindowAudit


class TinyModel(nn.Module):
    def __init__(self):
        super().__init__();self.embedding=nn.Embedding(13,7);self.head=nn.Linear(7,13,bias=False)
    def forward(self,input_ids,attention_mask=None,logits_to_keep=None):
        hidden=self.embedding(input_ids)
        if logits_to_keep is not None:hidden=hidden[:,logits_to_keep,:]
        return SimpleNamespace(logits=self.head(hidden))


def check(output):
    torch.set_num_threads(2);torch.manual_seed(42)
    assert not torch.cuda.is_initialized()
    assert importlib.metadata.version('transformers')=='5.8.0'
    assert importlib.metadata.version('accelerate')=='1.14.0'
    model=TinyModel();oracle=copy.deepcopy(model)
    optimizer=torch.optim.AdamW(oracle.parameters(),lr=1e-4,weight_decay=0)
    features=[]
    for i in range(29):
        n=2+i%5;tokens=[1,2,3]+[4+(i+j)%8 for j in range(n)]+[0];pad=i%3
        features.append({'input_ids':tokens+[0]*pad,'labels':[-100]*3+tokens[3:]+[-100]*pad,
                         'attention_mask':[1]*len(tokens)+[0]*pad,'example_weight':1.0,'e3_position':i})
    micros=[];updates=[]
    class Observed(E3Trainer):
        def training_step(self, model, inputs, num_items_in_batch=None):
            full=oracle(inputs['input_ids'],inputs['attention_mask']).logits.float()
            target=inputs['labels'][:,1:]
            expected=torch.nn.functional.cross_entropy(full[:,:-1,:].reshape(-1,13),target.reshape(-1),ignore_index=-100,reduction='sum')/int(num_items_in_batch)
            expected.backward()
            actual=super().training_step(model,inputs,num_items_in_batch=num_items_in_batch)
            assert torch.allclose(actual,expected.detach(),atol=1e-6,rtol=1e-5)
            errors=[]
            for a,b in zip(model.parameters(),oracle.parameters()):
                assert a.grad is not None and b.grad is not None
                errors.append(float((a.grad-b.grad).abs().max()))
                assert torch.allclose(a.grad,b.grad,atol=1e-6,rtol=1e-4)
            micros.append({'position':int(inputs['e3_position'].item()),'tokens':int(target.ne(-100).sum()),'n':int(num_items_in_batch),'gradient_max_abs':max(errors)})
            return actual
    class Updates(TrainerCallback):
        def on_step_end(self,args,state,control,**kwargs):
            torch.nn.utils.clip_grad_norm_(oracle.parameters(),1.0);optimizer.step();optimizer.zero_grad(set_to_none=True)
            errors=[]
            for a,b in zip(model.parameters(),oracle.parameters()):
                errors.append(float((a-b).detach().abs().max()));assert torch.allclose(a,b,atol=1e-6,rtol=1e-4)
            updates.append(max(errors))
    with tempfile.TemporaryDirectory(prefix='e3_synthetic_') as td:
        args=TrainingArguments(output_dir=td,num_train_epochs=1,per_device_train_batch_size=1,gradient_accumulation_steps=16,
            learning_rate=1e-4,optim='adamw_torch',lr_scheduler_type='constant',warmup_steps=0,weight_decay=0,max_grad_norm=1,
            use_cpu=True,bf16=False,fp16=False,report_to='none',seed=42,remove_unused_columns=False,train_sampling_strategy='sequential',
            dataloader_drop_last=False,dataloader_num_workers=0,dataloader_pin_memory=False,save_strategy='no',logging_strategy='no',disable_tqdm=True)
        collator=E3Collator(SimpleNamespace(pad_token_id=0,padding_side='right'))
        trainer=Observed(model=model,args=args,train_dataset=features,data_collator=collator,callbacks=[Updates()])
        trainer.add_callback(E3WindowAudit(trainer,Path(td)/'windows.jsonl'))
        assert trainer.accelerator.gradient_accumulation_steps==1 and trainer.model_accepts_loss_kwargs
        trainer.train()
        assert len(micros)==29 and len(updates)==2 and trainer.state.global_step==2
        assert [x['position'] for x in micros]==list(range(29)) and trainer.e3_next_position==29
        windows=[json.loads(x) for x in (Path(td)/'windows.jsonl').read_text().splitlines()]
        assert [x['microbatches'] for x in windows]==[16,13]
        for start,end in [(0,16),(16,29)]:
            nn=sum(x['tokens'] for x in micros[start:end]);assert all(x['n']==nn for x in micros[start:end])
        # Wrong order and extra weighting must fail before the model sees them.
        for change in [{'e3_position':0},{'e3_position':29,'example_weight':1.5}]:
            bad=collator([{**features[0],**change}]);rejected=False
            try:trainer.compute_loss(model,bad,num_items_in_batch=100)
            except ValueError:rejected=True
            assert rejected
    assert not torch.cuda.is_initialized()
    result={'status':'E3_CPU_IMPLEMENTATION_CHECK_PASS_NOT_27B_EQUIVALENCE','microbatches':29,'windows':[16,13],
        'window_tokens':[x['effective_tokens'] for x in windows],'manifest_order_matches':True,
        'max_gradient_abs':max(x['gradient_max_abs'] for x in micros),'max_parameter_abs':max(updates),
        'wrong_order_and_nonunit_weight_rejected':True,'versions':{k:importlib.metadata.version(k) for k in ['torch','transformers','accelerate']},
        'cuda_initialized':False,'formal_training_or_inference':False,'scope':'Small CPU model; full causal-logit CE oracle, gradients and AdamW parameter updates; actual Trainer sequential sampler and window callback; masked padding and supervised EOS.'}
    Path(output).write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False),flush=True)
    return result


if __name__=='__main__':
    import sys
    check(sys.argv[1])
