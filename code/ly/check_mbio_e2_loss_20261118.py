"""Small synthetic CPU implementation check; not a model benchmark or 27B proof."""
import copy
import importlib.metadata
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import torch
from torch import nn
from transformers import TrainerCallback, TrainingArguments
from mbio_e2_loss_20261118 import E2Trainer, E2Collator


class TinyModel(nn.Module):
    def __init__(self):
        super().__init__()
        self.embedding = nn.Embedding(13, 7)
        self.head = nn.Linear(7, 13, bias=False)

    def forward(self, input_ids, attention_mask=None, logits_to_keep=None):
        hidden = self.embedding(input_ids)
        if logits_to_keep is not None:
            hidden = hidden[:, logits_to_keep, :]
        return SimpleNamespace(logits=self.head(hidden))


def check(output_file):
    torch.set_num_threads(2)
    assert not torch.cuda.is_initialized()
    assert importlib.metadata.version('transformers') == '5.8.0'
    assert importlib.metadata.version('accelerate') == '1.14.0'
    cases = []
    for weight in (1.0, 1.5, 2.0):
        torch.manual_seed(42)
        model = TinyModel()
        oracle = copy.deepcopy(model)
        optimizer = torch.optim.AdamW(oracle.parameters(), lr=1e-4, weight_decay=0.0)
        features = []
        for i in range(29):
            n = 2 + i % 5
            tokens = [1, 2, 3] + [4 + (i + j) % 8 for j in range(n)] + [0]  # EOS=PAD=0
            labels = [-100] * 3 + tokens[3:]
            pad = i % 3
            features.append({'input_ids': tokens + [0]*pad, 'labels': labels + [-100]*pad,
                             'attention_mask': [1]*len(tokens) + [0]*pad,
                             'example_weight': weight if i % 3 == 1 else 1.0})
        micros, windows = [], []

        class Observed(E2Trainer):
            def training_step(self, model, inputs, num_items_in_batch=None):
                full = oracle(input_ids=inputs['input_ids'], attention_mask=inputs['attention_mask']).logits.float()
                target = inputs['labels'][:, 1:]
                reference = torch.nn.functional.cross_entropy(full[:, :-1, :].reshape(-1, 13), target.reshape(-1), ignore_index=-100, reduction='sum')
                n = int(num_items_in_batch)
                expected = reference * inputs['example_weight'][0] / n
                expected.backward()
                actual = super().training_step(model, inputs, num_items_in_batch=num_items_in_batch)
                assert torch.allclose(actual, expected.detach(), atol=1e-6, rtol=1e-5)
                errors = []
                for a, b in zip(model.parameters(), oracle.parameters()):
                    assert a.grad is not None and b.grad is not None
                    errors.append(float((a.grad - b.grad).abs().max()))
                    assert torch.allclose(a.grad, b.grad, atol=1e-6, rtol=1e-4)
                micros.append({'tokens':int(target.ne(-100).sum()),'window_tokens':n,
                               'weight':float(inputs['example_weight'][0]),'gradient_max_abs':max(errors)})
                return actual

        class Updates(TrainerCallback):
            def on_step_end(self, args, state, control, **kwargs):
                torch.nn.utils.clip_grad_norm_(oracle.parameters(), 1.0)
                optimizer.step()
                optimizer.zero_grad(set_to_none=True)
                errors = []
                for a,b in zip(model.parameters(), oracle.parameters()):
                    errors.append(float((a-b).detach().abs().max()))
                    assert torch.allclose(a, b, atol=1e-6, rtol=1e-4)
                windows.append({'step':int(state.global_step),'parameter_max_abs':max(errors)})

        with tempfile.TemporaryDirectory(prefix='e2_unit_') as directory:
            args = TrainingArguments(output_dir=directory, num_train_epochs=1, per_device_train_batch_size=1,
                gradient_accumulation_steps=16, learning_rate=1e-4, optim='adamw_torch',
                lr_scheduler_type='constant', warmup_steps=0, weight_decay=0.0, max_grad_norm=1.0,
                use_cpu=True, bf16=False, fp16=False, report_to='none', seed=42,
                remove_unused_columns=False, dataloader_drop_last=False, dataloader_num_workers=0,
                dataloader_pin_memory=False, save_strategy='no', logging_strategy='no', disable_tqdm=True)
            trainer = Observed(model=model, args=args, train_dataset=features,
                               data_collator=E2Collator(SimpleNamespace(pad_token_id=0, padding_side='right')),
                               callbacks=[Updates()])
            assert trainer.model_accepts_loss_kwargs
            assert trainer.accelerator.gradient_accumulation_steps == 1
            trainer.train()
            assert len(micros)==29 and len(windows)==2 and trainer.state.global_step==2
            for start,end in [(0,16),(16,29)]:
                group=micros[start:end]; n=sum(x['tokens'] for x in group)
                assert all(x['window_tokens']==n for x in group)
            cases.append({'na_weight':weight,'microbatches':29,'window_sizes':[16,13],
                'window_token_counts':[micros[0]['window_tokens'],micros[16]['window_tokens']],
                'max_gradient_abs':max(x['gradient_max_abs'] for x in micros),
                'max_parameter_abs':max(x['parameter_max_abs'] for x in windows),'passed':True})
    assert not torch.cuda.is_initialized()
    result={'status':'E2_CPU_IMPLEMENTATION_CHECK_PASS_NOT_27B_EQUIVALENCE','cases':cases,
        'versions':{k:importlib.metadata.version(k) for k in ['torch','transformers','accelerate']},
        'scope':'synthetic small model; full-logit weighted CE oracle versus selected-logit Trainer; loss, gradient, AdamW updates; 16+13 actual microbatch windows; masked padding and supervised EOS',
        'cuda_initialized':False,'formal_train_or_dev_run':False}
    Path(output_file).write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False),flush=True)
    return result


if __name__=='__main__':
    import sys
    check(sys.argv[1])
