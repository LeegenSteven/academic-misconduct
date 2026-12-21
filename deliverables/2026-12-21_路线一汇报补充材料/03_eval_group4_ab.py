import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

LABELS = ["ACCURATE", "NOT_ACCURATE", "IRRELEVANT"]
TIERS = ["ckpt100", "ckpt134"]
TRANSITIONS = [
    "UNCHANGED",
    "WRONG_TO_RIGHT",
    "RIGHT_TO_WRONG",
    "WRONG_TO_WRONG",
    "INVALID",
    "MISSING",
]


def load_rows(path):
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".jsonl":
        with path.open(encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    if suffix == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))
    raise ValueError(f"unsupported prediction format: {path}")


def load_inputs(paths):
    rows = {}
    for path in paths:
        path = Path(path)
        with path.open(encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                obj = json.loads(line)
                row_id = obj["row_id"]
                if row_id in rows:
                    raise ValueError(f"duplicate row_id in inputs: {row_id}")
                rows[row_id] = obj
    return rows


def normalize_pred(value):
    if value is None:
        return "MISSING"
    text = str(value).strip()
    if not text:
        return "MISSING"
    if text in LABELS:
        return text
    return "INVALID"


def transition(original, pred, gold):
    if pred == "MISSING":
        return "MISSING"
    if pred == "INVALID":
        return "INVALID"
    orig_correct = original == gold
    new_correct = pred == gold
    if original == pred:
        return "UNCHANGED"
    if not orig_correct and new_correct:
        return "WRONG_TO_RIGHT"
    if orig_correct and not new_correct:
        return "RIGHT_TO_WRONG"
    if not orig_correct and not new_correct:
        return "WRONG_TO_WRONG"
    return "UNCHANGED"


def metrics(rows):
    valid = [r for r in rows if r["transition"] not in ("MISSING", "INVALID")]
    n = len(rows)
    valid_n = len(valid)
    correct = sum(1 for r in valid if r["new_pred"] == r["gold"])
    matrix = Counter()
    for r in rows:
        matrix[(r["gold"], r["new_pred"])] += 1

    per_class = {}
    for label in LABELS:
        tp = sum(1 for r in valid if r["gold"] == label and r["new_pred"] == label)
        pred_count = sum(1 for r in valid if r["new_pred"] == label)
        gold_count = sum(1 for r in valid if r["gold"] == label)
        precision = tp / pred_count if pred_count else 0.0
        recall = tp / gold_count if gold_count else 0.0
        f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
        per_class[label] = {
            "precision": precision,
            "recall": recall,
            "f1": f1,
            "support": gold_count,
            "predicted": pred_count,
        }

    macro_f1 = sum(v["f1"] for v in per_class.values()) / len(LABELS) if valid_n else 0.0
    return {
        "n": n,
        "valid_n": valid_n,
        "missing": sum(1 for r in rows if r["transition"] == "MISSING"),
        "invalid": sum(1 for r in rows if r["transition"] == "INVALID"),
        "changed": sum(1 for r in rows if r["transition"] in ("WRONG_TO_RIGHT", "RIGHT_TO_WRONG", "WRONG_TO_WRONG")),
        "wrong_to_right": sum(1 for r in rows if r["transition"] == "WRONG_TO_RIGHT"),
        "right_to_wrong": sum(1 for r in rows if r["transition"] == "RIGHT_TO_WRONG"),
        "unchanged": sum(1 for r in rows if r["transition"] == "UNCHANGED"),
        "net_change": sum(1 for r in rows if r["transition"] == "WRONG_TO_RIGHT") - sum(1 for r in rows if r["transition"] == "RIGHT_TO_WRONG"),
        "accuracy_all": (correct / n) if n else 0.0,
        "accuracy_valid": (correct / valid_n) if valid_n else 0.0,
        "macro_f1": macro_f1,
        "per_class": per_class,
        "matrix": matrix,
    }


def layer_of(row):
    if row["subset"] == "sens":
        return "sensitivity_5"
    if row.get("gap_type") == "E4_DOC_MISS":
        return "supplement_6"
    return "main_judgment_9"


def stop_rule(rows):
    m = metrics(rows)
    if m["missing"] or m["invalid"]:
        return "INCOMPLETE", m
    if m["changed"] == 0:
        return "NO_CHANGE", m
    if m["wrong_to_right"] == 0:
        return "NO_IMPROVEMENT", m
    if m["right_to_wrong"] > 0 or m["net_change"] <= 0:
        return "NET_NONPOSITIVE", m
    return "NEED_REPLICATION", m


def write_csv(path, rows, columns):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        w.writeheader()
        w.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description="Evaluate 4th-group A/B predictions with fixed transition rules.")
    parser.add_argument("--inputs", nargs="+", required=True, help="A/B input JSONL files")
    parser.add_argument("--predictions", nargs="+", required=True, help="prediction JSONL/CSV files")
    parser.add_argument("--replicate", nargs="*", default=None, help="optional second-run prediction files")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--modes", default="A", help="comma-separated modes to evaluate: A,B")
    args = parser.parse_args()

    inputs = load_inputs(args.inputs)
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    rows_by_mode = {m: [r for r in inputs.values() if r["mode"] == m] for m in modes}

    pred_map = {}
    for path in args.predictions:
        for r in load_rows(path):
            row_id = r.get("row_id") or r.get("id")
            tier = r.get("tier") or r.get("checkpoint")
            if not row_id or not tier:
                raise ValueError(f"prediction missing row_id/tier: {r}")
            key = (str(row_id), str(tier))
            if key in pred_map:
                raise ValueError(f"duplicate prediction: {key}")
            pred_map[key] = r

    unknown = set(pred_map) - {(row_id, tier) for row_id in inputs for tier in TIERS}
    if unknown:
        raise ValueError(f"predictions for unknown row/tier: {sorted(unknown)[:5]}")

    all_rows = []
    for mode in modes:
        for row in rows_by_mode[mode]:
            for tier in TIERS:
                pred_row = pred_map.get((row["row_id"], tier), {})
                pred = normalize_pred(pred_row.get("pred"))
                gold = row["gold"]
                original = row["original_preds"][tier]
                all_rows.append({
                    "row_id": row["row_id"],
                    "citation_id": row["citation_id"],
                    "subset": row["subset"],
                    "layer": layer_of(row),
                    "mode": mode,
                    "tier": tier,
                    "gold": gold,
                    "original_pred": original,
                    "new_pred": pred,
                    "transition": transition(original, pred, gold),
                    "original_correct": original == gold,
                    "new_correct": pred == gold,
                    "input_sha256": row.get("input_sha256", ""),
                    "raw": pred_row.get("raw", ""),
                })

    if not all_rows:
        raise ValueError("no rows selected; check --modes and inputs")

    outdir = Path(args.output_dir)
    outdir.mkdir(parents=True, exist_ok=True)

    detail_path = outdir / "逐条变化表.csv"
    write_csv(detail_path, all_rows, list(all_rows[0].keys()))

    group_keys = sorted({(r["mode"], r["tier"], r["subset"], r["layer"]) for r in all_rows})
    summary_rows = []
    for mode, tier, subset, layer in group_keys:
        group = [r for r in all_rows if (r["mode"], r["tier"], r["subset"], r["layer"]) == (mode, tier, subset, layer)]
        m = metrics(group)
        summary_rows.append({
            "mode": mode,
            "tier": tier,
            "subset": subset,
            "layer": layer,
            "n": m["n"],
            "valid_n": m["valid_n"],
            "missing": m["missing"],
            "invalid": m["invalid"],
            "changed": m["changed"],
            "wrong_to_right": m["wrong_to_right"],
            "right_to_wrong": m["right_to_wrong"],
            "net_change": m["net_change"],
            "unchanged": m["unchanged"],
            "accuracy_all": round(m["accuracy_all"], 6),
            "accuracy_valid": round(m["accuracy_valid"], 6),
            "macro_f1": round(m["macro_f1"], 6),
            **{f"{label}_precision": round(m["per_class"][label]["precision"], 6) for label in LABELS},
            **{f"{label}_recall": round(m["per_class"][label]["recall"], 6) for label in LABELS},
            **{f"{label}_f1": round(m["per_class"][label]["f1"], 6) for label in LABELS},
        })
    summary_path = outdir / "汇总.csv"
    write_csv(summary_path, summary_rows, list(summary_rows[0].keys()))

    matrix_rows = []
    for mode, tier, subset, layer in group_keys:
        group = [r for r in all_rows if (r["mode"], r["tier"], r["subset"], r["layer"]) == (mode, tier, subset, layer)]
        m = metrics(group)
        for gold in LABELS:
            row = {"mode": mode, "tier": tier, "subset": subset, "layer": layer, "gold": gold}
            for pred in LABELS + ["INVALID", "MISSING"]:
                row[pred] = m["matrix"].get((gold, pred), 0)
            matrix_rows.append(row)
    matrix_path = outdir / "混淆矩阵.csv"
    write_csv(matrix_path, matrix_rows, list(matrix_rows[0].keys()))

    # Stopping rule: use the 9-row main judgment layer per mode/tier.
    stop_lines = ["# 第 4 组 A/B 停止规则判定", "", "判定只看 main_judgment_9；supplement_6 与 sensitivity_5 分列，不合并。", ""]
    for mode in modes:
        for tier in TIERS:
            group = [r for r in all_rows if r["mode"] == mode and r["tier"] == tier and r["layer"] == "main_judgment_9"]
            if not group:
                continue
            status, m = stop_rule(group)
            stop_lines.append(f"## {mode} / {tier}")
            stop_lines.append("")
            stop_lines.append(f"- 状态：`{status}`")
            stop_lines.append(f"- n={m['n']}，valid={m['valid_n']}，missing={m['missing']}，invalid={m['invalid']}")
            stop_lines.append(f"- 变化={m['changed']}，错→对={m['wrong_to_right']}，对→错={m['right_to_wrong']}，净变化={m['net_change']}")
            stop_lines.append("")
    stop_path = outdir / "停止规则判定.md"
    stop_path.write_text("\n".join(stop_lines), encoding="utf-8")

    replication_path = None
    if args.replicate:
        rep_map = {}
        for path in args.replicate:
            for r in load_rows(path):
                row_id = r.get("row_id") or r.get("id")
                tier = r.get("tier") or r.get("checkpoint")
                if not row_id or not tier:
                    raise ValueError(f"replicate missing row_id/tier: {r}")
                rep_map[(str(row_id), str(tier))] = normalize_pred(r.get("pred"))

        rep_rows = []
        for r in all_rows:
            second = rep_map.get((r["row_id"], r["tier"]), "MISSING")
            second_transition = transition(r["original_pred"], second, r["gold"])
            rep_rows.append({
                "row_id": r["row_id"],
                "citation_id": r["citation_id"],
                "subset": r["subset"],
                "layer": r["layer"],
                "mode": r["mode"],
                "tier": r["tier"],
                "gold": r["gold"],
                "original_pred": r["original_pred"],
                "first_pred": r["new_pred"],
                "second_pred": second,
                "first_transition": r["transition"],
                "second_transition": second_transition,
                "same_transition": r["transition"] == second_transition,
                "replicated": r["transition"] == second_transition and r["new_pred"] == second,
                "second_right_to_wrong": second_transition == "RIGHT_TO_WRONG",
            })
        replication_path = outdir / "复现核对.csv"
        write_csv(replication_path, rep_rows, list(rep_rows[0].keys()))

    print(json.dumps({
        "detail": str(detail_path),
        "summary": str(summary_path),
        "matrix": str(matrix_path),
        "stop_rule": str(stop_path),
        "replication": str(replication_path) if replication_path else None,
        "rows": len(all_rows),
        "summary_rows": summary_rows,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
