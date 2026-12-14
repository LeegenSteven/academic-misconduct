"""Expand 10-row B predictions to the 14-row B report table.

B runs only 10 unique samples: 9 main judgements + negative control 261.
The 5 sensitivity rows are reported separately; 63/230/267/281 reuse the
corresponding main judgement prediction, and 261 is run directly.
"""

import argparse
import json
from pathlib import Path

REUSE = {
    "sens_B_63": "main_B_63",
    "sens_B_230": "main_B_230",
    "sens_B_267": "main_B_267",
    "sens_B_281": "main_B_281",
}


def load_jsonl(path):
    rows = []
    with Path(path).open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--predictions", required=True, help="10-row B prediction JSONL")
    parser.add_argument("--output", required=True, help="14-row B report prediction JSONL")
    args = parser.parse_args()

    rows = load_jsonl(args.predictions)
    by_id = {}
    for r in rows:
        rid = r.get("row_id")
        if rid in by_id:
            raise SystemExit(f"duplicate row_id: {rid}")
        by_id[rid] = r

    missing = [rid for rid in REUSE.values() if rid not in by_id]
    if missing:
        raise SystemExit(f"missing main predictions: {missing}")

    out = []
    for r in rows:
        out.append(r)

    for sens_id, main_id in REUSE.items():
        main = dict(by_id[main_id])
        main["row_id"] = sens_id
        main["subset"] = "sens"
        main["mode"] = "B"
        main["reuse_from"] = main_id
        out.append(main)

    order = {rid: i for i, rid in enumerate([
        "main_B_1", "main_B_24", "main_B_63", "main_B_69", "main_B_81",
        "main_B_179", "main_B_230", "main_B_267", "main_B_281", "sens_B_261",
        "sens_B_63", "sens_B_230", "sens_B_267", "sens_B_281",
    ])}
    out.sort(key=lambda r: order.get(r.get("row_id"), 10_000))

    with Path(args.output).open("w", encoding="utf-8", newline="\n") as f:
        for r in out:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    print(f"wrote {len(out)} rows to {args.output}")


if __name__ == "__main__":
    main()
