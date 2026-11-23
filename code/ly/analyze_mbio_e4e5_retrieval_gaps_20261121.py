"""Read-only frozen BM25 replay; gold is used only after ranking for diagnosis.

Writes one diagnostic JSON, never model inputs, predictions, labels or weights.
Uses Python's standard library and the hash-verified existing retrieval builder.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import sys

sys.dont_write_bytecode = True


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def read_jsonl(path):
    return [json.loads(s) for s in Path(path).read_text(encoding="utf-8-sig").splitlines() if s.strip()]


def scores_and_terms(query, candidates, tokenize):
    """Independently expose the frozen BM25 scores, with the same stable tie rule."""
    query_tf = Counter(tokenize(query))
    docs = [Counter(tokenize(x["text"])) for x in candidates]
    lengths = [sum(x.values()) for x in docs]
    avg = sum(lengths) / len(lengths)
    df = Counter(t for d in docs for t in d)
    result = []
    for terms, length in zip(docs, lengths):
        contributions = {}
        for term, qtf in query_tf.items():
            tf = terms.get(term, 0)
            if tf:
                idf = math.log(1.0 + (len(docs) - df[term] + 0.5) / (df[term] + 0.5))
                contributions[term] = idf * (tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / avg))) * qtf
        result.append((sum(contributions.values()), contributions))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--check", action="store_true", help="Recompute and compare the existing JSON without writing it")
    args = parser.parse_args()
    root = args.root.resolve()
    week = root / "11.16-11.22"
    repo = root / "_route1_test_pair_publish_20261019"
    run = week / "A100_E4E5_回传/mbio_e4e5_20261118T064653_728085Z"
    source = run / "source"
    manifest_path = source / "inputs/manifest.json"
    manifest = read_json(manifest_path)
    paths = {
        "claims-dev-model.jsonl": repo / "data/quality_v1/sarol/claims-dev-model.jsonl",
        "corpus.jsonl": repo / "data/quality_v1/sarol/corpus.jsonl",
        "builder": repo / "code/ly/build_sarol_inputs_v2.py",
        "scope": source / "inputs/Mbio_E4E5_Dev范围冻结_20261114.json",
    }
    for key, path in paths.items():
        assert sha(path) == manifest["source_files"][key], f"Frozen source differs: {key}"
    protected = {p: sha(p) for p in list(paths.values()) + [p for p in run.rglob("*") if p.is_file()]}
    spec = importlib.util.spec_from_file_location("frozen_sarol_builder", paths["builder"])
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    corpus_rows = read_jsonl(paths["corpus.jsonl"])
    corpus = {int(x["doc_id"]): x for x in corpus_rows}
    claims_rows = read_jsonl(paths["claims-dev-model.jsonl"])
    claims = {int(x["id"]): x for x in claims_rows}
    assert len(corpus) == len(corpus_rows) and len(claims) == len(claims_rows) == 316
    diagnostics = read_json(source / "retrieval_diagnostics.json")
    records, reproduced = [], 0
    for group in ("e4", "e5"):
        input_path = source / f"inputs/{group}.inputs.top20.jsonl"
        gold_path = source / f"inputs/{group}.gold.jsonl"
        assert sha(input_path) == manifest["outputs"][group]["input"]["sha256"]
        assert sha(gold_path) == manifest["outputs"][group]["gold"]["sha256"]
        golds = {x["claim_id"]: x for x in read_jsonl(gold_path)}
        for inp in read_jsonl(input_path):
            cid = inp["claim_id"]
            claim = claims[cid]
            # Retrieval receives only the original claim, corpus and cited pool, never gold.
            candidates = builder.build_candidates(claim["cited_doc_ids"], corpus)
            ranked = builder.bm25_rank(claim["claim"], candidates)
            compact = builder.compact_evidence_ids(ranked[:20])
            assert compact == inp["candidate_evidence"], f"Candidate replay mismatch: {cid}"
            assert builder.SYSTEM_PROMPT == inp["system_prompt"]
            assert builder.render_user_prompt(claim["claim"], compact) == inp["user_prompt"]
            assert builder.model_input_sha256(inp["system_prompt"], inp["user_prompt"]) == inp["input_sha256"]
            assert golds[cid]["gold_evidence"] == claim["evidence"] and golds[cid]["label"] == claim["gold"]
            assert golds[cid]["source_sample_id"] == claim["sample_id"] == f"sarol:dev:{cid}"
            reproduced += 1
            d = diagnostics[group][str(cid)]
            if d["top20_document_hit" if group == "e4" else "top20_sentence_hit"]:
                continue
            # Gold is read only here to locate the already ranked annotated coordinates.
            gold = sorted({(int(doc), int(s)) for doc, anns in claim["evidence"].items() for a in anns for s in a["sentences"]})
            gold_docs = {doc for doc, _ in gold}
            scored = scores_and_terms(claim["claim"], candidates, builder.tokens)
            order = sorted(range(len(candidates)), key=lambda j: (-scored[j][0], j))
            assert [candidates[j] for j in order] == ranked, f"Independent ranking mismatch: {cid}"
            rank_by_coord = {(x["doc_id"], x["sentence_id"]): k + 1 for k, x in enumerate(ranked)}
            candidate_index = {(x["doc_id"], x["sentence_id"]): k for k, x in enumerate(candidates)}
            assert len(candidate_index) == len(candidates), f"Duplicate coordinate: {cid}"
            gold_details = []
            for doc_id, sentence_id in gold:
                assert doc_id in corpus and doc_id in claim["cited_doc_ids"]
                raw_sentences = corpus[doc_id]["abstract"]
                assert isinstance(raw_sentences, list) and 0 <= sentence_id < len(raw_sentences)
                assert all(str(s).strip() for s in raw_sentences[:sentence_id + 1]), f"Coordinate shifts after empty filtering: {cid}"
                k = candidate_index[(doc_id, sentence_id)]
                text = candidates[k]["text"]
                assert text == str(raw_sentences[sentence_id]).strip()
                score, contributions = scored[k]
                equivalents = [
                    {"rank": j + 1, "doc_id": x["doc_id"], "sentence_id": x["sentence_id"]}
                    for j, x in enumerate(ranked[:20])
                    if " ".join(x["text"].split()) == " ".join(text.split())
                ]
                visible_same_doc = [
                    {"rank": j + 1, "sentence_id": x["sentence_id"], "distance": abs(x["sentence_id"] - sentence_id), "text": x["text"]}
                    for j, x in enumerate(ranked[:20]) if x["doc_id"] == doc_id
                ]
                gold_details.append({
                    "doc_id": doc_id, "sentence_id_zero_based": sentence_id,
                    "in_frozen_corpus_and_cited_pool": True, "source_coordinate_stable": True,
                    "text": text, "bm25_rank": rank_by_coord[(doc_id, sentence_id)], "bm25_score": score,
                    "query_term_contributions": dict(sorted(contributions.items(), key=lambda x: (-x[1], x[0]))),
                    "top20_same_text_normalized_whitespace": equivalents,
                    "top20_sentences_in_same_doc": visible_same_doc,
                })
            first_doc_rank = next(k + 1 for k, x in enumerate(ranked) if x["doc_id"] in gold_docs)
            first_gold_rank = min(x["bm25_rank"] for x in gold_details)
            distances = [v["distance"] for x in gold_details for v in x["top20_sentences_in_same_doc"]]
            assert first_gold_rank > 20
            assert (first_doc_rank > 20) if group == "e4" else (first_doc_rank <= 20)
            records.append({
                "sample_id": claim["sample_id"], "claim_id": cid, "group": group,
                "claim": claim["claim"], "gold_label_unchanged": claim["gold"],
                "candidate_sentence_count": len(candidates), "cited_unit_count": len(claim["cited_doc_ids"]),
                "gold_coordinates_count": len(gold), "first_annotated_doc_sentence_rank": first_doc_rank,
                "first_annotated_sentence_rank": first_gold_rank,
                "rank20_score": scored[order[19]][0],
                "minimum_distance_to_visible_same_doc_sentence": min(distances) if distances else None,
                "observed_failure_stage": "BM25_RANK_BELOW_FROZEN_TOP20",
                "annotated_sentences": gold_details,
            })
    assert reproduced == 34 and len(records) == len({x["sample_id"] for x in records}) == 21
    assert Counter(x["group"] for x in records) == {"e4": 12, "e5": 9}
    for path, before in protected.items():
        assert sha(path) == before, f"Read-only protection failed: {path}"
    e4 = [x for x in records if x["group"] == "e4"]
    e5 = [x for x in records if x["group"] == "e5"]
    result = {
        "analysis_date": "2026-11-21", "analyst": "Codex technical analysis; no new human semantic labels",
        "scope": "E4 top20 annotated-document misses=12; E5 top20 annotated-sentence misses=9; sarol:dev only",
        "script_sha256": sha(__file__),
        "sources": {str(p.relative_to(root)).replace("\\", "/"): h for p, h in protected.items()},
        "checks": {"frozen_source_hashes_matched": 4, "frozen_model_inputs_reproduced": reproduced,
                   "independent_full_ranks_matched": len(records), "all_annotation_coordinates_stable": True,
                   "original_files_unchanged": True, "model_inference_performed": False,
                   "gold_used_in_candidate_generation_or_scoring": False, "new_model_inputs_written": False,
                   "new_human_or_joint_labels": False, "train_or_test_modified": False},
        "counts": {"e4": len(e4), "e5": len(e5), "all_gold_coordinates": sum(x["gold_coordinates_count"] for x in records),
                   "source_or_coordinate_absent_records": 0,
                   "records_with_annotated_text_already_visible_under_other_coordinate": sum(any(g["top20_same_text_normalized_whitespace"] for g in x["annotated_sentences"]) for x in records),
                   "e4_first_doc_rank_min_max": [min(x["first_annotated_doc_sentence_rank"] for x in e4), max(x["first_annotated_doc_sentence_rank"] for x in e4)],
                   "e4_first_gold_sentence_rank_min_max": [min(x["first_annotated_sentence_rank"] for x in e4), max(x["first_annotated_sentence_rank"] for x in e4)],
                   "e5_first_gold_sentence_rank_min_max": [min(x["first_annotated_sentence_rank"] for x in e5), max(x["first_annotated_sentence_rank"] for x in e5)],
                   "e5_minimum_sentence_distance_histogram": dict(sorted(Counter(x["minimum_distance_to_visible_same_doc_sentence"] for x in e5).items()))},
        "interpretation_limits": [
            "doc_id denotes an existing corpus record/block, not necessarily a distinct complete paper.",
            "Observed cutoff exclusion is established; underlying semantic causes and optimal remedies are not proven.",
            "Gold is used for retrospective diagnosis only. Neighbor distances are not a tested input variant or performance result.",
            "No assumption that literal gold presence proves claim support or model evidence use.",
            "No change to frozen top20, E2/E3 configuration, training membership or official results.",
        ],
        "records": records,
    }
    output = week / "Mbio_E4E5_检索缺口逐条分析_20261121.json"
    data = (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if args.check or output.exists():
        assert output.read_bytes() == data, "Existing diagnostic differs; investigate before creating any new version"
    else:
        with output.open("xb") as f:
            f.write(data)
    print(json.dumps({"status": "PASS", "check_only": args.check, "counts": result["counts"], "output": str(output)}, ensure_ascii=False))
    for x in records:
        print(x["group"], x["claim_id"], x["first_annotated_doc_sentence_rank"], x["first_annotated_sentence_rank"], x["minimum_distance_to_visible_same_doc_sentence"])


if __name__ == "__main__":
    main()
