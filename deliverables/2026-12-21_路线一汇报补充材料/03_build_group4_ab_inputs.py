import csv
import hashlib
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(r"C:\Users\Administrator\Doubao\chats\2026-09-05\new-chat-1")
ROOT = Path(r"C:\Users\Administrator\Documents\academic-misconduct")
BM25_BUILDER = ROOT / "code/ly/build_sarol_bm25_top10_inputs_v1.py"
CLAIMS = ROOT / "data/quality_v1/sarol/claims-dev-model.jsonl"
CORPUS = ROOT / "data/quality_v1/sarol/corpus.jsonl"
DEV_INPUTS = ROOT / "deliverables/2026-10-17_Mbio代跑交接/Mbio代跑交接_20261017/evidence/artifacts/data/sarol/dev.inputs.jsonl"
DEV_GOLD = ROOT / "deliverables/2026-10-17_Mbio代跑交接/Mbio代跑交接_20261017/evidence/artifacts/data/sarol/dev.gold.jsonl"

MAIN_CSV = BASE / "第4组句级单变量主集15条_陈明进_20261206.csv"
SENS_CSV = BASE / "第4组句级单变量敏感性集5条_陈明进_20261206.csv"

A_JSONL = BASE / "第4组AB输入_A_陈明进_20261207.jsonl"
B_JSONL = BASE / "第4组AB输入_B_陈明进_20261207.jsonl"
LIST_CSV = BASE / "第4组AB输入清单_陈明进_20261207.csv"
MANIFEST = BASE / "第4组AB输入manifest_陈明进_20261207.json"
MD = BASE / "第4组AB输入与评价说明_陈明进_20261207.md"

PROMPT_VERSION = "group4_ab_top20_v1_20261207"
NEUTRAL_A_ID = "D00:S00"


def load_builder():
    spec = importlib.util.spec_from_file_location("sarol_bm25_builder", str(BM25_BUILDER))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_jsonl(path):
    rows = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def input_sha256(record):
    payload = {
        "claim_id": record["claim_id"],
        "system_prompt": record["system_prompt"],
        "user_prompt": record["user_prompt"],
        "candidate_evidence": record["candidate_evidence"],
        "allowed_evidence_ids": record["allowed_evidence_ids"],
    }
    return sha256_text(canonical_json(payload))


def build_user_prompt(claim, candidates):
    lines = [f"claim_id: {claim['claim_id']}", f"引用论断：{claim['claim']}", "候选证据："]
    for c in candidates:
        text = " ".join(str(c["text"]).splitlines())
        lines.append(f"{c['evidence_id']} | {text}")
    lines.append("请按 schema 返回 JSON。")
    return "\n".join(lines)


def gold_coords(cid):
    g = dev_golds[cid]
    coords = set()
    for doc, items in g["gold_evidence"].items():
        for it in items:
            for sid in it["sentences"]:
                coords.add((int(doc), int(sid)))
    return sorted(coords)


def text_of(doc, sid):
    arr = corpus.get(int(doc), {}).get("abstract", [])
    if 0 <= int(sid) < len(arr):
        return str(arr[int(sid)])
    return ""


bm = load_builder()
claims = {int(x["id"]): x for x in read_jsonl(CLAIMS)}
corpus = {int(x["doc_id"]): x for x in read_jsonl(CORPUS)}
dev_inputs = {int(x["claim_id"]): x for x in read_jsonl(DEV_INPUTS)}
dev_golds = {int(x["claim_id"]): x for x in read_jsonl(DEV_GOLD)}

rows = []
for subset, path in [("main", MAIN_CSV), ("sens", SENS_CSV)]:
    for r in read_csv(path):
        r["_subset"] = subset
        rows.append(r)

a_records = []
b_records = []
list_rows = []
b_skipped = []
reconstruction = []

for r in rows:
    cid = int(r["citation_id"])
    subset = r["_subset"]
    claim_obj = claims[cid]
    dev = dev_inputs[cid]
    coords = gold_coords(cid)

    all_candidates = bm.build_candidates(claim_obj, corpus)
    ranked20 = bm.compact_evidence_ids(bm.bm25_rank(claim_obj["claim"], all_candidates)[:20])

    top10_rebuilt = [(int(x["doc_id"]), int(x["sentence_id"])) for x in ranked20[:10]]
    top10_frozen = [(int(x["doc_id"]), int(x["sentence_id"])) for x in dev["candidate_evidence"]]
    top10_match = top10_rebuilt == top10_frozen
    reconstruction.append({
        "citation_id": cid,
        "subset": subset,
        "top10_match_frozen_dev_inputs": top10_match,
        "rebuilt_candidate_count": len(ranked20),
        "gold_doc_in_top20": any(d in {int(c["doc_id"]) for c in ranked20} for d, _ in coords),
    })

    texts = []
    missing = []
    for doc, sid in coords:
        t = text_of(doc, sid)
        if not t:
            missing.append(f"{doc}:S{sid}")
            t = "[TEXT_MISSING]"
        texts.append(t)
    gold_block = "\n".join(texts)

    common = {
        "claim_id": cid,
        "source_input_sha256_top10": dev.get("input_sha256", ""),
        "source_sample_id": dev_golds[cid].get("source_sample_id", ""),
        "gold_coords": [{"doc_id": d, "sentence_id": s} for d, s in coords],
        "order_basis": "DOC_ID_SENTENCE_ID",
        "position_fallback": True,
        "fallback_reason": "source record provides doc_id and sentence_id only; page/block_id/char_start absent",
        "top10_reconstruction_match": top10_match,
        "text_missing": missing,
    }

    # A: inject gold block at first position; original top20 blocks unchanged.
    a_candidates = [{
        "evidence_id": NEUTRAL_A_ID,
        "doc_id": coords[0][0] if coords else None,
        "sentence_id": None,
        "text": gold_block,
        "injected": True,
        "injection_mode": "A_GOLD_BLOCK_FIRST",
        "source_coords": [{"doc_id": d, "sentence_id": s} for d, s in coords],
    }]
    a_candidates += [dict(c) for c in ranked20]
    a_user_prompt = build_user_prompt({"claim_id": cid, "claim": claim_obj["claim"]}, a_candidates)
    a = dict(common)
    a.update({
        "row_id": f"{subset}_A_{cid}",
        "citation_id": cid,
        "subset": subset,
        "mode": "A",
        "prompt_version": PROMPT_VERSION,
        "source_group": r["group"],
        "gold": r["gold"],
        "gap_type": r["gap_type"],
        "source_batch": r["source_batch"],
        "original_preds": {
            "ckpt100": r["ckpt100_original_pred"],
            "ckpt134": r["ckpt134_original_pred"],
        },
        "original_correct": {
            "ckpt100": r["ckpt100_correct"] == "True",
            "ckpt134": r["ckpt134_correct"] == "True",
        },
        "system_prompt": dev["system_prompt"],
        "user_prompt": a_user_prompt,
        "candidate_evidence": a_candidates,
        "allowed_evidence_ids": [c["evidence_id"] for c in a_candidates],
        "injection": {
            "mode": "A_GOLD_BLOCK_FIRST",
            "neutral_evidence_id": NEUTRAL_A_ID,
            "insert_position": 1,
            "gold_block_text": gold_block,
            "gold_block_char_len": len(gold_block),
            "original_candidate_count": len(ranked20),
        },
    })
    a["input_sha256"] = input_sha256(a)
    a_records.append(a)

    list_rows.append({
        "row_id": a["row_id"],
        "subset": subset,
        "citation_id": cid,
        "mode": "A",
        "status": "READY" if not missing else "WARN_TEXT_MISSING",
        "gold": r["gold"],
        "gap_type": r["gap_type"],
        "gold_sentence_count": len(coords),
        "gold_block_char_len": len(gold_block),
        "candidate_count": len(a_candidates),
        "insert_position": 1,
        "order_basis": "DOC_ID_SENTENCE_ID",
        "position_fallback": "true",
        "top10_reconstruction_match": str(top10_match),
        "input_sha256": a["input_sha256"],
        "note": "A 方案：在重建 top20 上，gold 块固定插首位；D00:S00 为中性编号。",
    })

    # B: neighbor expansion, replace the closest original top20 candidate from the gold doc.
    candidate_by_doc = {}
    for idx, c in enumerate(ranked20):
        candidate_by_doc.setdefault(int(c["doc_id"]), []).append((idx, c))

    chosen = None
    for doc in sorted({d for d, _ in coords}):
        if doc not in candidate_by_doc:
            continue
        gold_sids = [s for d, s in coords if d == doc]
        for idx, c in candidate_by_doc[doc]:
            dist = min(abs(int(c["sentence_id"]) - s) for s in gold_sids)
            key = (dist, idx)
            if chosen is None or key < chosen[0]:
                chosen = (key, doc, idx, c, gold_sids)

    if chosen is None:
        b_skipped.append({
            "row_id": f"{subset}_B_{cid}",
            "subset": subset,
            "citation_id": cid,
            "reason": "E4_DOC_MISS_NO_GOLD_DOC_IN_TOP20",
            "gap_type": r["gap_type"],
        })
        continue

    _, doc, idx, base_c, gold_sids = chosen
    neighbor_sids = set()
    for sid in gold_sids:
        for s in range(int(sid) - 1, int(sid) + 2):
            if 0 <= s < len(corpus.get(doc, {}).get("abstract", [])):
                neighbor_sids.add(s)
    neighbor_sids = sorted(neighbor_sids)
    neighbor_texts = []
    b_missing = []
    for sid in neighbor_sids:
        t = text_of(doc, sid)
        if not t:
            b_missing.append(f"{doc}:S{sid}")
            t = "[TEXT_MISSING]"
        neighbor_texts.append(t)
    b_block = "\n".join(neighbor_texts)

    b_candidates = [dict(c) for c in ranked20]
    b_candidates[idx]["text"] = b_block
    b_candidates[idx]["injected"] = True
    b_candidates[idx]["injection_mode"] = "B_NEIGHBOR_EXPAND_REPLACE"
    b_candidates[idx]["block_sentence_ids"] = neighbor_sids
    b_candidates[idx]["source_coords"] = [{"doc_id": doc, "sentence_id": s} for s in neighbor_sids]
    b_user_prompt = build_user_prompt({"claim_id": cid, "claim": claim_obj["claim"]}, b_candidates)

    b = dict(common)
    b.update({
        "row_id": f"{subset}_B_{cid}",
        "citation_id": cid,
        "subset": subset,
        "mode": "B",
        "prompt_version": PROMPT_VERSION,
        "source_group": r["group"],
        "gold": r["gold"],
        "gap_type": r["gap_type"],
        "source_batch": r["source_batch"],
        "original_preds": {
            "ckpt100": r["ckpt100_original_pred"],
            "ckpt134": r["ckpt134_original_pred"],
        },
        "original_correct": {
            "ckpt100": r["ckpt100_correct"] == "True",
            "ckpt134": r["ckpt134_correct"] == "True",
        },
        "system_prompt": dev["system_prompt"],
        "user_prompt": b_user_prompt,
        "candidate_evidence": b_candidates,
        "allowed_evidence_ids": [c["evidence_id"] for c in b_candidates],
        "injection": {
            "mode": "B_NEIGHBOR_EXPAND_REPLACE",
            "replaced_evidence_id": base_c["evidence_id"],
            "replaced_position": idx + 1,
            "gold_doc_id": doc,
            "gold_sentence_ids": gold_sids,
            "neighbor_sentence_ids": neighbor_sids,
            "block_text": b_block,
            "block_char_len": len(b_block),
            "original_candidate_count": len(ranked20),
        },
        "text_missing": sorted(set(missing + b_missing)),
    })
    b["input_sha256"] = input_sha256(b)
    b_records.append(b)

    list_rows.append({
        "row_id": b["row_id"],
        "subset": subset,
        "citation_id": cid,
        "mode": "B",
        "status": "READY" if not (missing or b_missing) else "WARN_TEXT_MISSING",
        "gold": r["gold"],
        "gap_type": r["gap_type"],
        "gold_sentence_count": len(coords),
        "gold_block_char_len": len(b_block),
        "candidate_count": len(b_candidates),
        "insert_position": idx + 1,
        "order_basis": "DOC_ID_SENTENCE_ID",
        "position_fallback": "true",
        "top10_reconstruction_match": str(top10_match),
        "input_sha256": b["input_sha256"],
        "note": f"B 方案：邻句扩展后替换 {base_c['evidence_id']}；块数保持 20。",
    })


def write_jsonl(path, records):
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")


write_jsonl(A_JSONL, a_records)
write_jsonl(B_JSONL, b_records)

with LIST_CSV.open("w", encoding="utf-8-sig", newline="") as f:
    cols = list(list_rows[0].keys())
    w = csv.DictWriter(f, fieldnames=cols)
    w.writeheader()
    w.writerows(list_rows)

manifest = {
    "version": 2,
    "built_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    "prompt_version": PROMPT_VERSION,
    "retriever": "BM25 over all abstract sentence blocks in cited_doc_ids; top_k=20; same builder as frozen top10",
    "source": {
        "claims_dev_model": str(CLAIMS),
        "claims_dev_model_sha256": sha256_file(CLAIMS),
        "corpus": str(CORPUS),
        "corpus_sha256": sha256_file(CORPUS),
        "dev_inputs_top10": str(DEV_INPUTS),
        "dev_inputs_top10_sha256": sha256_file(DEV_INPUTS),
        "dev_gold": str(DEV_GOLD),
        "dev_gold_sha256": sha256_file(DEV_GOLD),
        "main_subset": str(MAIN_CSV),
        "main_subset_sha256": sha256_file(MAIN_CSV),
        "sens_subset": str(SENS_CSV),
        "sens_subset_sha256": sha256_file(SENS_CSV),
        "bm25_builder": str(BM25_BUILDER),
        "bm25_builder_sha256": sha256_file(BM25_BUILDER),
    },
    "outputs": {
        "A_jsonl": {"path": str(A_JSONL), "sha256": sha256_file(A_JSONL), "count": len(a_records)},
        "B_jsonl": {"path": str(B_JSONL), "sha256": sha256_file(B_JSONL), "count": len(b_records)},
        "list_csv": {"path": str(LIST_CSV), "sha256": sha256_file(LIST_CSV), "count": len(list_rows)},
    },
    "counts": {
        "main_A": sum(1 for x in a_records if x["subset"] == "main"),
        "sens_A": sum(1 for x in a_records if x["subset"] == "sens"),
        "main_B": sum(1 for x in b_records if x["subset"] == "main"),
        "sens_B": sum(1 for x in b_records if x["subset"] == "sens"),
        "B_skipped": len(b_skipped),
    },
    "top10_reconstruction": {
        "all_match": all(x["top10_match_frozen_dev_inputs"] for x in reconstruction),
        "rows": reconstruction,
    },
    "b_skipped": b_skipped,
    "hash_definition": "input_sha256 = SHA256(canonical JSON of {claim_id,system_prompt,user_prompt,candidate_evidence,allowed_evidence_ids})",
    "position_basis": "DOC_ID_SENTENCE_ID; page/block_id/char_start absent in source; position_fallback=true",
}

MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

md = f"""# 第 4 组 A/B 可跑输入与评价说明

日期：2026-12-07
状态：输入已生成，实验仍未启动；第 4 组仍为“保留预算、暂缓启动”。

## 一、关键修正：top20 已重建并核对

此前预检只用了 `dev.inputs.jsonl` 的 top10 候选，无法支撑 A/B 的“块级覆盖不变”。本次用项目原有 BM25 构建器（`build_sarol_bm25_top10_inputs_v1.py`）在同一 `claims-dev-model.jsonl`、同一 `corpus.jsonl`、同一分词与排序规则上重建 top20。

核对结果：{len(reconstruction)} 条子集记录的**重建 top10 与冻结 `dev.inputs` 的候选 (doc_id, sentence_id) 及顺序完全一致**，`all_match = {manifest['top10_reconstruction']['all_match']}`。因此本批 top20 可以视为同一检索器、同一参数下的确定性扩展；不是另换检索器或改参数。

## 二、生成结果

| 文件 | 条数 | 说明 |
| --- | ---: | --- |
| `{A_JSONL.name}` | {len(a_records)} | A 方案：在 top20 基础上，gold 块固定插在候选证据第 1 位，中性编号 `D00:S00`；原 20 个候选块编号、顺序、文本不变。 |
| `{B_JSONL.name}` | {len(b_records)} | B 方案：在 top20 基础上，以 gold 句为中心取前后各 1 句，合成块后替换原候选块；总块数保持 20。 |
| `{LIST_CSV.name}` | {len(list_rows)} | 逐条清单：row_id、子集、citation_id、mode、块长、候选数、top10 核对、input_sha256。 |
| `{MANIFEST.name}` | — | 源文件与输出文件 SHA256、重建核对、条数、跳过原因、哈希定义。 |

A 共 20 条：主集 15 + 敏感性集 5。B 共 {len(b_records)} 条：只对 top20 中能找到 gold 文档的记录生成；{len(b_skipped)} 条 `E4_DOC_MISS` 因 top20 没有 gold 文档、没有原块可替换而跳过，清单在 manifest 的 `b_skipped`。

## 三、排序口径

源记录只有 `doc_id` 与 `sentence_id_zero_based`，没有 `page`、`block_id`、`char_start`。按 12-03 方案第 3 条第 3 款，缺少页码或块号时按标注记录中的顺序保留，并在运行日志记 `POSITION_FALLBACK`。因此本批输入的排序口径写为：

- `order_basis = DOC_ID_SENTENCE_ID`
- `position_fallback = true`
- 顺序键：`(doc_id, sentence_id)`，同文档内按句序升序。

这适用 Sarol 摘要句场景，不宣称已满足全文 PDF 的 `(page, block_id, sentence_index, char_start)` 四元键。若后续把这批样本映射到全文 PDF，再补四元键并重排；当前不得把 `DOC_ID_SENTENCE_ID` 写成四元键已满足。

## 四、A 与 B 的差别

- A：新增一个独立块，放在证据序列第 1 位；原 20 个候选块不动，总块数 21。用于回答“gold 句进入输入后判断会不会变”。
- B：不新增块，选 top20 中与 gold 句同文档、句号最接近的候选块，把它的文本替换为“前 1 句 + gold 句 + 后 1 句”；块数保持 20。用于在 A 出现改善后检查是否只是位置效应。
- A 是主实验；B 只在 A 出现由错转对且复现一致后运行。当前已生成 B 输入，但不代表 B 已获准运行。

## 五、哈希与复现

- `input_sha256` 定义：对 `{{claim_id, system_prompt, user_prompt, candidate_evidence, allowed_evidence_ids}}` 做 `sort_keys=True`、`ensure_ascii=False`、紧凑分隔符的 canonical JSON，再取 SHA256。
- 文件级 SHA256 见 `{MANIFEST.name}`；运行时必须先核对 A/B JSONL 与 manifest 一致，再加载模型。
- 改变 prompt、候选顺序、gold 块文本、块编号或 allowed_evidence_ids 中任何一项，都会改变 `input_sha256`；不得在运行后手改输入再声称同一配置。

## 六、评价脚本

配套脚本：`eval_group4_ab.py`。

预期预测格式（JSONL 或 CSV，一行一条）：

```json
{{"row_id":"main_A_63","citation_id":63,"subset":"main","mode":"A","tier":"ckpt100","pred":"NOT_ACCURATE","raw":"..."}}
```

`tier` 只接受 `ckpt100` / `ckpt134`；`pred` 只接受 `ACCURATE` / `NOT_ACCURATE` / `IRRELEVANT` / `INVALID`。缺少某条预测时，该条记 `MISSING`，不静默从分母剔除。

输出：

1. `逐条变化表.csv`：原预测、新预测、gold、变化类型、是否正确。
2. `汇总.csv`：按 mode × tier × 子集统计变化条数、错→对、对→错、净变化、Accuracy、Macro-F1。
3. `混淆矩阵.csv`：gold × pred。
4. `停止规则判定.md`：按 12-03 方案第七节给出 `NO_CHANGE` / `NO_IMPROVEMENT` / `NET_NONPOSITIVE` / `NEED_REPLICATION`。
5. `复现核对.csv`（可选，传第二次预测时）：同一 mode、tier、row_id 的转移是否一致。

## 七、仍未闭环

1. checkpoint 权重哈希、原始预测文件哈希、prompt/截断/top-k/温度/seed 快照、评价脚本哈希、A/B 输出目录。
2. 目标模型 tokenizer 与 5,120 token 上限的精确复算；当前只有字符数与粗略估算。
3. 双方书面启动确认。

以上未闭环前，A/B 只能作为“可跑输入 + 评价口径”交付，不能写成实验已运行或有结果。
"""

MD.write_text(md, encoding="utf-8")

print(json.dumps({
    "A": len(a_records),
    "B": len(b_records),
    "B_skipped": len(b_skipped),
    "top10_all_match": manifest["top10_reconstruction"]["all_match"],
    "A_sha": manifest["outputs"]["A_jsonl"]["sha256"],
    "B_sha": manifest["outputs"]["B_jsonl"]["sha256"],
}, ensure_ascii=False, indent=2))
