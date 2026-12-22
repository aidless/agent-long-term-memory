#!/usr/bin/env python3
"""
V2.4-real-llm 复跑：用真实 LLM 改写式摘要重跑顺序写入留存实验。

与 v2_4_sequential_ingest_retention.py 的区别：
  - consolidator 不再用 MockLLMConsolidator（拼接 + 200 字符截断），而是重放 5 条
    真实 LLM 摘要（4 个域各 1 条 + joint 12 条合 1 条），摘要原文见
    evidence/2026-12-23-v2_4-real-llm-summaries.json。
  - 回归门用 semantic 保留判据（LCS 代理，阈值 0.45），不再用精确 token_recall。
  - 除 marker 检索探针分（原 V2.4 口径）外，另报「语义保留」：每条原始记忆与最终
    存留内容的 lcs_similarity。

注意：摘要是真实 LLM 生成（DSH subagent，单样本），但为可离线复现，本脚本重放
已记录的文本，不联网、不调用 API。

复现：python3 research/02-memory-vs-retrieval/experiments/v2_4_llm_rerun.py
自测：python3 research/02-memory-vs-retrieval/experiments/v2_4_llm_rerun.py --selftest
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(REPO_ROOT, "engineering", "memory-system"))

import v2_4_sequential_ingest_retention as base  # noqa: E402
from manager.memory_manager import MemoryManager  # noqa: E402
from manager.consolidation_gate import ConsolidationRegressionGate, lcs_similarity  # noqa: E402
from memory.base import MemoryItem  # noqa: E402

SUMMARIES_PATH = os.path.join(REPO_ROOT, "evidence", "2026-12-23-v2_4-real-llm-summaries.json")
MOCK_EVIDENCE_PATH = os.path.join(REPO_ROOT, "evidence", "2026-12-22-v2_4-sequential-ingest-retention.json")
EVIDENCE_PATH = os.path.join(REPO_ROOT, "evidence", "2026-12-23-v2_4-real-llm-retention.json")
POLICIES = ("append_only", "cascade", "cascade_reverse", "joint")
MARKER_RE = re.compile(r"u\d\d")
DOMAIN_OF = {m: d["name"] for d in base.DOMAINS for m in d["markers"]}
TO_DOMAIN_KEY = {d["name"]: f"d{i}" for i, d in enumerate(base.DOMAINS, 1)}
SEMANTIC_THRESHOLD = 0.45


class ReplayLLMConsolidator:
    """用已记录的 LLM 摘要重放整合（不发网络请求）。"""

    def __init__(self, summaries: dict, mode: str = "cascade"):
        self.summaries = summaries
        self.mode = mode
        self._counter = 0

    def find_consolidatable(self, memories, **kwargs):
        originals = [m for m in memories if "consolidated_from" not in (m.metadata or {})]
        if self.mode == "joint":
            return [originals] if len(originals) == 12 else []
        groups: dict[str, list] = {}
        for m in originals:
            markers = MARKER_RE.findall(m.content)
            if not markers:
                continue
            dname = DOMAIN_OF.get(markers[0])
            if dname:
                groups.setdefault(dname, []).append(m)
        return [g for g in groups.values() if len(g) >= 3]

    def consolidate(self, memories, topic=None):
        markers = sorted({mk for m in memories for mk in MARKER_RE.findall(m.content)})
        if self.mode == "joint":
            key = "joint"
        else:
            dname = DOMAIN_OF.get(markers[0]) if markers else None
            key = TO_DOMAIN_KEY.get(dname, "")
        content = self.summaries.get(key)
        if not content:
            return None
        self._counter += 1
        return MemoryItem(
            id=f"llm_replay_{time.time_ns()}_{self._counter}",
            content=content,
            memory_type="semantic",
            metadata={
                "consolidated_from": [m.id for m in memories],
                "consolidation_method": "llm_replay",
                "domain_key": key,
            },
            importance=min(1.0, sum(m.importance for m in memories) / len(memories) + 0.1 * (len(memories) - 1)),
        )


def _gate_brief(manager: MemoryManager, stage: int) -> dict | None:
    report = manager.last_consolidation_gate_report
    if not report:
        return None
    return {
        "stage": stage,
        "gate_ok": report["ok"],
        "eval_ok": report["eval"]["ok"],
        "retention_ok": report["retention"]["ok"],
        "retention_criterion": report["retention"]["criterion"],
        "retention_lost": len(report["retention"]["lost"]),
    }


def run_policy(policy: str, consolidator: ReplayLLMConsolidator, with_gate: bool = True) -> dict:
    """跑一个策略；返回探针分、语义保留、阶段表与 gate 报告。"""
    if policy not in POLICIES:
        raise ValueError(f"未知 policy: {policy!r}")
    manager = MemoryManager()
    manager.consolidator = consolidator
    manager.consolidation_gate = ConsolidationRegressionGate(
        retention_criterion="semantic",
        semantic_threshold=SEMANTIC_THRESHOLD,
    )
    if not with_gate:
        manager.consolidation_gate.run_eval = False

    order = list(base.DOMAINS)
    if policy == "cascade_reverse":
        order = list(reversed(base.DOMAINS))

    stages, gate_reports = [], []
    if policy == "joint":
        for t, domain in enumerate(order, 1):
            for marker in domain["markers"]:
                manager.add_semantic(base.memory_content(domain, marker), importance=0.5)
            stages.append({
                "stage": t,
                "event": f"write {domain['name']}",
                "scores": base.evaluate(manager, order[:t]),
            })
        consolidated = manager.consolidate_memories("semantic")
        gate = _gate_brief(manager, len(order) + 1)
        if gate:
            gate_reports.append(gate)
        stages.append({
            "stage": len(order) + 1,
            "event": f"joint consolidate（生成 {len(consolidated)} 条）",
            "scores": base.evaluate(manager, order),
        })
    else:
        for t, domain in enumerate(order, 1):
            for marker in domain["markers"]:
                manager.add_semantic(base.memory_content(domain, marker), importance=0.5)
            event = f"write {domain['name']}"
            if policy in ("cascade", "cascade_reverse"):
                consolidated = manager.consolidate_memories("semantic")
                event += f" + consolidate（生成 {len(consolidated)} 条）"
                gate = _gate_brief(manager, t)
                if gate:
                    gate_reports.append(gate)
            stages.append({
                "stage": t,
                "event": event,
                "scores": base.evaluate(manager, order[:t]),
            })

    final_scores = base.evaluate(manager, base.DOMAINS)
    final_contents = [m.content for m in manager.semantic.list_all()]
    originals = [base.memory_content(d, mk) for d in base.DOMAINS for mk in d["markers"]]
    sims = {c: round(lcs_similarity(c, final_contents), 6) for c in originals}
    semantic_retention = {
        "mean": round(sum(sims.values()) / len(sims), 6),
        "min": min(sims.values()),
        "threshold": SEMANTIC_THRESHOLD,
        "below_threshold": [c for c, v in sims.items() if v < SEMANTIC_THRESHOLD],
        "per_memory": sims,
    }

    per_domain = {}
    for d in base.DOMAINS:
        own = next((st["scores"][d["name"]] for st in stages if d["name"] in st["scores"]), None)
        final = final_scores[d["name"]]
        per_domain[d["name"]] = {
            "own_stage_score": own,
            "final_score": final,
            "retention_ratio": round(final / own, 6) if own else None,
        }

    return {
        "policy": policy,
        "final_scores": final_scores,
        "mean_final": round(sum(final_scores.values()) / len(base.DOMAINS), 6),
        "worst_final": min(final_scores.values()),
        "per_domain": per_domain,
        "semantic_retention": semantic_retention,
        "final_contents": final_contents,
        "stages": stages,
        "gate_reports": gate_reports,
    }


def _summaries() -> dict:
    return json.load(open(SUMMARIES_PATH, encoding="utf-8"))["summaries"]


def selftest() -> int:
    summaries = _summaries()
    bad = dict(summaries)
    bad["d4"] = "Agent memory policy rules cover deploy procedures."  # 丢掉 u41–u43
    red = run_policy("cascade", ReplayLLMConsolidator(bad, mode="cascade"), with_gate=False)
    green = run_policy("cascade", ReplayLLMConsolidator(dict(summaries), mode="cascade"), with_gate=False)
    out = {
        "selftest_ok": bool(red["mean_final"] < 1.0 and green["mean_final"] == 1.0),
        "red_mean_final": red["mean_final"],
        "red_final_scores": red["final_scores"],
        "green_mean_final": green["mean_final"],
        "green_final_scores": green["final_scores"],
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out["selftest_ok"] else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="V2.4 real-LLM 摘要复跑")
    ap.add_argument("--selftest", action="store_true", help="注入丢失 u41–u43 的坏摘要，证明探针分能红")
    args = ap.parse_args()
    if args.selftest:
        return selftest()

    summaries = _summaries()
    results = {}
    for p in POLICIES:
        mode = "joint" if p == "joint" else "cascade"
        results[p] = run_policy(p, ReplayLLMConsolidator(dict(summaries), mode=mode))

    c, j = results["cascade"], results["joint"]
    mock_summary = {}
    if os.path.isfile(MOCK_EVIDENCE_PATH):
        mock_summary = json.load(open(MOCK_EVIDENCE_PATH, encoding="utf-8")).get("summary", {})

    summary = {
        "real_llm_h1_statement": "cascade 最终均值 > joint 最终均值（marker 探针口径）",
        "real_llm_h1_delta": round(c["mean_final"] - j["mean_final"], 6),
        "real_llm_h1_supported": c["mean_final"] > j["mean_final"],
        "real_llm_probe_mean_final": {p: results[p]["mean_final"] for p in POLICIES},
        "real_llm_semantic_retention_mean": {p: results[p]["semantic_retention"]["mean"] for p in POLICIES},
        "real_llm_semantic_retention_min": {p: results[p]["semantic_retention"]["min"] for p in POLICIES},
        "mock_probe_mean_final": mock_summary.get("summary", mock_summary) if False else {
            "cascade": mock_summary.get("cascade_mean_final"),
            "joint": mock_summary.get("joint_mean_final"),
            "append_only": mock_summary.get("append_only_mean_final"),
            "cascade_reverse": mock_summary.get("cascade_reverse_mean_final"),
        },
    }

    print("=" * 78)
    print("V2.4-real-llm 复跑（真实 LLM 改写摘要；semantic 保留判据）")
    print("=" * 78)
    for p in POLICIES:
        r = results[p]
        print(f"\n[{p}] probe_mean={r['mean_final']} probe_worst={r['worst_final']} "
              f"semantic_mean={r['semantic_retention']['mean']} semantic_min={r['semantic_retention']['min']}")
        print("  final:", r["final_scores"])
        for st in r["stages"]:
            print(f"  stage {st['stage']}: {st['event']} -> {st['scores']}")
    print("\n[summary]")
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    evidence = {
        "experiment": "V2.4-real-llm 复跑：真实 LLM 改写摘要下的顺序写入留存",
        "date": "2026-12-23",
        "question": "用真实 LLM 改写摘要（而非 Mock 的 200 字符截断摘要）时，cascade 的旧域保留是否仍优于 joint？",
        "summaries_source": {
            "file": "evidence/2026-12-23-v2_4-real-llm-summaries.json",
            "generator": "DSH subagent v24-summarizer（DSH 会话模型，单样本）",
            "note": "真实 LLM 生成；本脚本重放已记录文本，不联网",
        },
        "method": {
            "domains": base.DOMAINS,
            "policies": list(POLICIES),
            "marker_probe": "query=marker，top_k=3 内容含 marker 即命中（与 V2.4 mock 实验同口径）",
            "semantic_retention": "每条原始记忆与最终 store 内容的 lcs_similarity（阈值 0.45）",
            "gate": "ConsolidationRegressionGate(retention_criterion='semantic', semantic_threshold=0.45)",
        },
        "policies": results,
        "summary": summary,
        "limitations": [
            "单样本（每个域一条摘要、joint 一条摘要），由 DSH 会话模型生成并经 subagent 返回，非独立第三方 API；",
            "合成 harness（同 V2.4）；语义保留用 LCS 代理，summary 保留原词顺序时饱和为 1.0，故同时报 marker 探针分；",
            "joint 摘要压缩 12 条为 1 条，实际是否“信息等价”需人工/LLM 判读，本实验只看关键词覆盖与探针是否命中。",
        ],
        "selftest": "python3 research/02-memory-vs-retrieval/experiments/v2_4_llm_rerun.py --selftest",
        "reproduce": "python3 research/02-memory-vs-retrieval/experiments/v2_4_llm_rerun.py",
    }
    with open(EVIDENCE_PATH, "w", encoding="utf-8") as f:
        json.dump(evidence, f, ensure_ascii=False, indent=2)
    print(f"\n证据已落盘: {EVIDENCE_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
