"""E3 uses the received, once-shuffled manifest order and unweighted E2 loss.

Position is audit metadata only; it never reaches the model or its prompt.
"""
import json
from pathlib import Path
import torch
from transformers import TrainerCallback
from mbio_e2_loss_20261118 import E2Trainer, E2Collator


class E3Collator(E2Collator):
    def __call__(self, features):
        positions = [int(row['e3_position']) for row in features]
        clean = [{k: v for k, v in row.items() if k != 'e3_position'} for row in features]
        batch = super().__call__(clean)
        batch['e3_position'] = torch.tensor(positions, dtype=torch.int64)
        return batch


class E3Trainer(E2Trainer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.args.train_sampling_strategy != 'sequential':
            raise ValueError('E3 must consume the once-shuffled manifest sequentially')
        if self.args.dataloader_drop_last or self.args.dataloader_num_workers != 0:
            raise ValueError('E3 requires complete single-worker input traversal')
        self.e3_next_position = 0

    def compute_loss(self, model, inputs, return_outputs=False, num_items_in_batch=None):
        inputs = dict(inputs)
        pos = inputs.pop('e3_position')
        if pos.numel() != 1 or int(pos.item()) != self.e3_next_position:
            raise ValueError('E3 manifest execution order changed, duplicated, or skipped')
        if inputs['example_weight'].numel() != 1 or float(inputs['example_weight'].item()) != 1.0:
            raise ValueError('E3 class weight must be exactly 1.0')
        result = super().compute_loss(model, inputs, return_outputs, num_items_in_batch)
        self.window_observations[-1]['e3_position_zero_based'] = self.e3_next_position
        self.e3_next_position += 1
        return result


class E3WindowAudit(TrainerCallback):
    def __init__(self, trainer, output_file):
        self.trainer = trainer
        self.output_file = Path(output_file)
        if self.output_file.exists():
            raise ValueError('Refusing to overwrite E3 window trace')

    def on_step_end(self, args, state, control, **kwargs):
        rows = self.trainer.window_observations
        start = (state.global_step - 1) * args.gradient_accumulation_steps
        end = min(start + args.gradient_accumulation_steps, len(self.trainer.train_dataset))
        if [x['e3_position_zero_based'] for x in rows] != list(range(start, end)):
            raise ValueError('E3 actual full/tail window positions differ')
        n = sum(x['supervised_tokens'] for x in rows)
        if not n or any(x['window_effective_tokens'] != n or x['weight'] != 1.0 for x in rows):
            raise ValueError('E3 effective-token denominator or unit weight differs')
        if any(x['global_step_before_update'] != state.global_step - 1 for x in rows):
            raise ValueError('E3 observations cross optimizer updates')
        record = {'step': int(state.global_step), 'microbatches': len(rows),
                  'effective_tokens': n, 'loss_denominator': n, 'weighted_token_sum': n,
                  'weighted_loss': sum(x['weighted_contribution'] for x in rows),
                  'microbatches_detail': rows}
        with self.output_file.open('a', encoding='utf-8') as f:
            f.write(json.dumps(record, ensure_ascii=False) + '\n')
        self.trainer.window_observations = []
