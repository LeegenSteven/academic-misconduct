"""E2 sample-class weighted assistant CE; single device, microbatch one.

Objective: sum_i w_i * sum_t CE(i,t) / N, where N is the unweighted
effective assistant-token count of the actual accumulation window.
All assistant JSON tokens and EOS receive the sample's class weight.
No class weights are sent to the language model or inserted in prompts.
"""
import json
from pathlib import Path
import torch
from transformers import Trainer, TrainerCallback
from shared.route1_qwen38.data_contract import AssistantOnlyCollator


class E2Collator:
    def __init__(self, tokenizer):
        self.original = AssistantOnlyCollator(tokenizer)

    def __call__(self, features):
        clean = [{k: v for k, v in row.items() if k != 'example_weight'} for row in features]
        batch = self.original(clean)
        batch['example_weight'] = torch.tensor([row['example_weight'] for row in features], dtype=torch.float32)
        return batch


class E2Trainer(Trainer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.args.world_size != 1 or self.args.n_gpu > 1:
            raise ValueError('E2 package is frozen to one visible GPU/process')
        self.model_accepts_loss_kwargs = True
        self.window_observations = []

    def compute_loss(self, model, inputs, return_outputs=False, num_items_in_batch=None):
        labels = inputs['labels']
        if labels.ndim != 2 or labels.shape[0] != 1:
            raise ValueError('E2 requires microbatch size one')
        if bool(labels[:, 0].ne(-100).any()):
            raise ValueError('Position zero cannot have a causal next-token target')
        positions = torch.nonzero(labels[0, 1:].ne(-100), as_tuple=False).flatten()
        if positions.numel() == 0 or num_items_in_batch is None:
            raise ValueError('Missing supervised targets or actual accumulation-window token count')
        weight = inputs['example_weight'].reshape(-1)
        if weight.numel() != 1 or float(weight.item()) not in (1.0, 1.5, 2.0):
            raise ValueError('Unexpected E2 sample weight')
        denominator = int(num_items_in_batch.item()) if torch.is_tensor(num_items_in_batch) else int(num_items_in_batch)
        if denominator < positions.numel():
            raise ValueError('Window token count is smaller than one microbatch')
        model_inputs = {k: v for k, v in inputs.items() if k not in ('labels', 'example_weight')}
        outputs = model(**model_inputs, logits_to_keep=positions)
        logits = outputs.logits
        if logits.shape[:2] != (1, positions.numel()):
            raise ValueError('Model did not honor supervised logit positions')
        targets = labels[0].index_select(0, positions + 1)
        summed_ce = torch.nn.functional.cross_entropy(logits[0].float(), targets, reduction='sum')
        loss = summed_ce * weight[0].to(summed_ce.device) / denominator
        if not bool(torch.isfinite(loss)):
            raise ValueError('Nonfinite weighted loss')
        self.window_observations.append({
            'global_step_before_update': int(self.state.global_step),
            'supervised_tokens': int(positions.numel()), 'weight': float(weight.item()),
            'window_effective_tokens': denominator,
            'unweighted_ce_sum': float(summed_ce.detach()), 'weighted_contribution': float(loss.detach()),
        })
        return (loss, outputs) if return_outputs else loss


class WindowAudit(TrainerCallback):
    def __init__(self, trainer, output_file):
        self.trainer = trainer
        self.output_file = Path(output_file)
        if self.output_file.exists():
            raise ValueError('Refusing to overwrite window trace')

    def on_step_end(self, args, state, control, **kwargs):
        rows = self.trainer.window_observations
        if not rows:
            raise ValueError('No loss observations in optimizer window')
        n = sum(row['supervised_tokens'] for row in rows)
        if any(row['window_effective_tokens'] != n for row in rows):
            raise ValueError('Actual effective-token denominator differs from window total')
        if any(row['global_step_before_update'] != state.global_step - 1 for row in rows):
            raise ValueError('Loss observations cross optimizer windows')
        expected_microbatches = min(args.gradient_accumulation_steps, 2141 - (state.global_step - 1) * args.gradient_accumulation_steps)
        if len(rows) != expected_microbatches:
            raise ValueError('Microbatch count differs from frozen full/tail window')
        result = {'step': int(state.global_step), 'microbatches': len(rows), 'effective_tokens': n,
                  'weighted_token_sum': sum(r['weight'] * r['supervised_tokens'] for r in rows),
                  'loss_denominator': n, 'weighted_loss': sum(r['weighted_contribution'] for r in rows),
                  'microbatches_detail': rows}
        with self.output_file.open('a', encoding='utf-8') as f:
            f.write(json.dumps(result, ensure_ascii=False) + '\n')
        self.trainer.window_observations = []
