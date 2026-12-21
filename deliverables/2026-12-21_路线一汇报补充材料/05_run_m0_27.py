#!/usr/bin/env python3
"""27 条 M0 冻结输入的可执行入口骨架。

本脚本只负责：输入契约校验、gold 派生、模型/分词器存在性检查、
调用现有 `route1_qwen38_eval_v1.py`、逐 ID 汇总与返回清单。
不负责生成 27 条输入；输入必须由李云侧冻结文件提供。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import subprocess
import sys
import traceback
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

LABELS = ("ACCURATE", "NOT_ACCURATE", "IRRELEVANT")
EXPECTED_COUNTS = {"ACCURATE": 2, "NOT_ACCURATE": 7, "IRRELEVANT": 18}
EVAL_SCRIPT = Path(r"C:\Users\Administrator\Documents\academic-misconduct\code\cmj\route1_qwen38_eval_v1.py")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8-sig") as handle:
        for line_no, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_no} 不是合法 JSON: {exc}") from exc
    return rows


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def check_inputs(path: Path, tokenizer_path: Path | None) -> dict:
    rows = read_jsonl(path)
    errors = []
    if len(rows) != 27:
        errors.append(f"输入条数为 {len(rows)}，要求 27")
    ids, citation_ids = [], []
    for index, row in enumerate(rows, 1):
        cid = str(row.get("claim_id", "")).strip()
        citation = str(row.get("citation_id", "")).strip()
        if not cid:
            errors.append(f"第 {index} 行缺少 claim_id")
        if not citation:
            errors.append(f"第 {index} 行缺少 citation_id")
        ids.append(cid)
        citation_ids.append(citation)
        if row.get("gold") not in LABELS:
            errors.append(f"第 {index} 行 gold 非法: {row.get('gold')!r}")
        for field in ("system_prompt", "user_prompt"):
            if not isinstance(row.get(field), str) or not row[field].strip():
                errors.append(f"第 {index} 行 {field} 为空或非字符串")
    if len(set(ids)) != len(ids):
        errors.append("claim_id 存在重复")
    if len(set(citation_ids)) != len(citation_ids):
        errors.append("citation_id 存在重复")
    counts = Counter(row.get("gold") for row in rows if row.get("gold") in LABELS)
    for label, expected in EXPECTED_COUNTS.items():
        if counts.get(label, 0) != expected:
            errors.append(f"{label} 计数为 {counts.get(label, 0)}，期望 {expected}")

    lengths = []
    tokenizer_status = "NOT_CHECKED"
    max_input_tokens = None
    if tokenizer_path is not None and not errors:
        try:
            from transformers import AutoTokenizer

            tokenizer = AutoTokenizer.from_pretrained(
                str(tokenizer_path), local_files_only=True, trust_remote_code=True
            )
            for row in rows:
                messages = [
                    {"role": "system", "content": row["system_prompt"]},
                    {"role": "user", "content": row["user_prompt"]},
                ]
                text = tokenizer.apply_chat_template(
                    messages, tokenize=False, add_generation_prompt=True, enable_thinking=False
                )
                input_tokens = len(tokenizer(text, add_special_tokens=False, truncation=False)["input_ids"])
                lengths.append({
                    "claim_id": str(row["claim_id"]),
                    "input_tokens": input_tokens,
                    "total_budget": input_tokens + 512,
                    "overflow": input_tokens + 512 > 5120,
                })
            over = [row for row in lengths if row["overflow"]]
            if over:
                errors.append(f"{len(over)} 条超过 5,120 token 预算")
            tokenizer_status = "CHECKED"
            max_input_tokens = max(row["input_tokens"] for row in lengths)
        except Exception as exc:  # tokenizer 不可用不伪装成通过
            tokenizer_status = f"TOKENIZER_ERROR: {type(exc).__name__}: {exc}"

    return {
        "status": "INPUTS_OK" if not errors else "INPUTS_BLOCKED",
        "input_path": str(path.resolve()),
        "input_sha256": sha256(path),
        "record_count": len(rows),
        "label_counts": dict(counts),
        "claim_ids": ids,
        "citation_ids": citation_ids,
        "tokenizer_status": tokenizer_status,
        "max_input_tokens": max_input_tokens,
        "lengths": lengths,
        "errors": errors,
    }


def check_model(model_path: Path) -> dict:
    required = ["config.json", "tokenizer_config.json"]
    missing = [name for name in required if not (model_path / name).is_file()]
    result = {
        "model_path": str(model_path.resolve()) if model_path.exists() else str(model_path),
        "exists": model_path.is_dir(),
        "missing_required_files": missing,
        "model_metadata_sha256": {},
    }
    for name in required:
        if (model_path / name).is_file():
            result["model_metadata_sha256"][name] = sha256(model_path / name)
    result["status"] = "MODEL_METADATA_OK" if result["exists"] and not missing else "MODEL_BLOCKED"
    return result


def derive_gold(rows: list[dict], path: Path) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps({
                "claim_id": str(row["claim_id"]),
                "citation_id": str(row.get("citation_id", "")),
                "label": row["gold"],
            }, ensure_ascii=False) + "\n")


def preflight(args) -> dict:
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    inputs = check_inputs(args.inputs, args.tokenizer)
    model = check_model(args.model_path)
    gold_path = output / "gold_from_inputs.jsonl"
    if inputs["status"] == "INPUTS_OK":
        derive_gold(read_jsonl(args.inputs), gold_path)
    result = {
        "checked_utc": datetime.now(timezone.utc).isoformat(),
        "inputs": inputs,
        "model": model,
        "derived_gold": str(gold_path.resolve()) if gold_path.is_file() else None,
        "derived_gold_sha256": sha256(gold_path) if gold_path.is_file() else None,
        "eval_script": str(args.eval_script),
        "eval_script_sha256": sha256(args.eval_script) if args.eval_script.is_file() else None,
        "status": "PREFLIGHT_PASS" if inputs["status"] == "INPUTS_OK" and model["status"] == "MODEL_METADATA_OK" else "PREFLIGHT_BLOCKED",
    }
    write_json(output / "preflight.json", result)
    return result


def run(args) -> int:
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    status = {"status": "preflight", "pid": os.getpid()}
    try:
        result = preflight(args)
        if result["status"] != "PREFLIGHT_PASS":
            status.update(status="blocked", reason="preflight_failed", preflight=result)
            write_json(output / "status.json", status)
            return 2
        command = [
            sys.executable, "-u", str(args.eval_script),
            "--model-path", str(args.model_path),
            "--inputs", str(args.inputs.resolve()),
            "--gold", str((output / "gold_from_inputs.jsonl").resolve()),
            "--split", "test",
            "--model-name", "M0_27",
            "--output-dir", str(output / "predictions"),
            "--max-length", "5120",
            "--max-new-tokens", "512",
        ]
        write_json(output / "command.json", {"command": command})
        status.update(status="running", command=command)
        write_json(output / "status.json", status)
        with (output / "run.log").open("w", encoding="utf-8") as log:
            process = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=False)
        (output / "exit_code.txt").write_text(str(process.returncode) + "\n", encoding="ascii")
        if process.returncode != 0:
            status.update(status="failed", exit_code=process.returncode)
            write_json(output / "status.json", status)
            return process.returncode
        summary = summarize(output, args.inputs)
        status.update(status="completed", summary=summary)
    except Exception as exc:
        status.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
    status["finished_utc"] = datetime.now(timezone.utc).isoformat()
    write_json(output / "status.json", status)
    return 0 if status["status"] == "completed" else 1


def summarize(output: Path, inputs_path: Path) -> dict:
    inputs = {str(row["claim_id"]): row for row in read_jsonl(inputs_path)}
    pred_path = output / "predictions" / "M0_27_test_predictions.jsonl"
    predictions = read_jsonl(pred_path)
    if len(predictions) != 27:
        raise ValueError(f"预测条数为 {len(predictions)}，要求 27")
    rows, correct, invalid = [], 0, 0
    for prediction in predictions:
        cid = str(prediction["claim_id"])
        source = inputs.get(cid)
        if source is None:
            raise ValueError(f"预测出现未冻结 ID: {cid}")
        hit = prediction["pred"] == prediction["gold"]
        correct += int(hit)
        invalid += int(prediction["pred"] == "INVALID")
        rows.append({
            "claim_id": cid,
            "citation_id": source.get("citation_id", ""),
            "gold": prediction["gold"],
            "pred": prediction["pred"],
            "correct": hit,
            "raw_output": prediction.get("raw_output", ""),
            "input_tokens": prediction.get("input_tokens"),
            "output_tokens": prediction.get("output_tokens"),
            "generation_at_token_limit": prediction.get("generation_at_token_limit"),
        })
    with (output / "逐ID预测汇总.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    metrics_path = output / "predictions" / "M0_27_test_metrics.json"
    metrics = json.loads(metrics_path.read_text(encoding="utf-8")) if metrics_path.is_file() else {}
    return {
        "records": len(rows),
        "correct": correct,
        "accuracy": round(correct / len(rows), 6),
        "invalid": invalid,
        "confusion_matrix": metrics.get("confusion_matrix"),
        "prediction_sha256": sha256(pred_path),
        "metrics_sha256": sha256(metrics_path) if metrics_path.is_file() else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("preflight", "run"):
        child = sub.add_parser(action)
        child.add_argument("--inputs", type=Path, required=True)
        child.add_argument("--output", type=Path, required=True)
        child.add_argument("--model-path", type=Path, default=Path(r"C:\Users\Administrator\Documents\models\Qwen3.8-27B"))
        child.add_argument("--tokenizer", type=Path, help="可选；传入模型目录以做 5,120 token 精确核验")
        child.add_argument("--eval-script", type=Path, default=EVAL_SCRIPT, help="现有评测脚本路径；A100 上改为实际路径")
    args = parser.parse_args()
    if args.action == "preflight":
        result = preflight(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        raise SystemExit(0 if result["status"] == "PREFLIGHT_PASS" else 2)
    raise SystemExit(run(args))


if __name__ == "__main__":
    main()
