#!/usr/bin/env python3
"""
V2.4 顺序写入留存实验（Cascade 式分阶段整合 vs 一次性联合整合 vs 只追加）。

动机（对应 Nemotron-Cascade, NeurIPS 2026 的「每加一个阶段，把所有既有域重测一遍」）：
    `consolidate_memories` 会删除原始记忆、写入摘要记忆。外存记忆按域顺序写入时，
    「每写完一个域就立即整合（cascade）」和「全写完再一次性整合（joint）」是否
    对旧域留存有不同影响？本实验用真实 MemoryManager（MockLLMConsolidator）做对照。

设计（可证伪）：
    - 4 个域 D1 通用偏好 → D2 格式约束 → D3 领域知识 → D4 程序性技能，各 3 条记忆。
    - 每个域 3 条记忆共享 4 个模板词 + 1 个域词 + 1 个唯一 marker：
      同域 Jaccard = 5/7 ≈ 0.71（可被整合），跨域 Jaccard = 4/8 = 0.50（恰好达到
      MockLLMConsolidator 的相似度阈值 0.5）。
    - 探针：每个 marker 一条查询（query=marker），在 top_k=3 结果里找 marker。
      域得分 = 3 条探针命中比例（0–1）。
    - 策略：
        append_only     跨 4 域顺序写入，从不整合（基线：全量内容永远在）；
        cascade         每写完一个域就 consolidate_memories("semantic")；
        cascade_reverse 同 cascade 但域顺序反向（顺序对照）；
        joint           4 域全写完，最后一次性 consolidate_memories("semantic")。
    - 每个阶段后对「已写入的所有域」重测（阶段表）；最终对 4 域重测（主指标）。

假设（写死，不看完结果再改）：
    H1: cascade 的最终 4 域平均得分 > joint 的最终平均得分。
    若 cascade 与 joint 的最终平均得分差异 ≤ 0（或可忽略），H1 不成立——
    说明在这个外存记忆系统里「顺序整合」没有带来旧域留存优势。

复现：python3 research/02-memory-vs-retrieval/experiments/v2_4_sequential_ingest_retention.py
自测：python3 research/02-memory-vs-retrieval/experiments/v2_4_sequential_ingest_retention.py --selftest
      （注入有损 consolidator，必须报红；正向 append_only 必须全 1.0）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "engineering", "memory-system"))

from manager.memory_manager import MemoryManager  # noqa: E402
from memory.base import MemoryItem  # noqa: E402

TEMPLATE = ["agent", "memory", "policy", "rule"]
DOMAINS = [
    {"name": "D1-general", "token": "concise", "markers": ["u11", "u12", "u13"]},
    {"name": "D2-format", "token": "format", "markers": ["u21", "u22", "u23"]},
    {"name": "D3-knowledge", "token": "database", "markers": ["u31", "u32", "u33"]},
    {"name": "D4-procedure", "token": "deploy", "markers": ["u41", "u42", "u43"]},
]
POLICIES = ("append_only", "cascade", "cascade_reverse", "joint")
TOP_K = 3


def memory_content(domain: dict, marker: str) -> str:
    return " ".join(TEMPLATE + [domain["token"], marker])


def score_domain(manager: MemoryManager, domain: dict, top_k: int = TOP_K) -> float:
    hits = 0
    for marker in domain["markers"]:
        results = manager.search(marker, memory_types=["semantic"], top_k=top_k)
        if any(marker in r.memory.content for r in results):
            hits += 1
    return round(hits / len(domain["markers"]), 6)


def evaluate(manager: MemoryManager, domains: list[dict]) -> dict:
    return {d["name"]: score_domain(manager, d) for d in domains}


def _gate_brief(manager: MemoryManager, stage: int) -> dict | None:
    report = manager.last_consolidation_gate_report
    if not report:
        return None
    return {
        "stage": stage,
        "gate_ok": report["ok"],
        "eval_ok": report["eval"]["ok"],
        "retention_ok": report["retention"]["ok"],
        "retention_lost": len(report["retention"]["lost"]),
    }


def run_policy(policy: str, consolidator=None, with_gate: bool = True) -> dict:
    """运行一个策略，返回阶段表 / 最终得分 / 留存率。"""
    if policy not in POLICIES:
        raise ValueError(f"未知 policy: {policy!r}")
    manager = MemoryManager()
    if consolidator is not None:
        manager.consolidator = consolidator
    if not with_gate:
        manager.consolidation_gate.run_eval = False

    order = list(DOMAINS)
    if policy == "cascade_reverse":
        order = list(reversed(DOMAINS))

    stages: list[dict] = []
    gate_reports: list[dict] = []

    if policy == "joint":
        for t, domain in enumerate(order, 1):
            for marker in domain["markers"]:
                manager.add_semantic(memory_content(domain, marker), importance=0.5)
            stages.append({
                "stage": t,
                "event": f"write {domain['name']}",
                "scores": evaluate(manager, order[:t]),
            })
        consolidated = manager.consolidate_memories("semantic")
        gate = _gate_brief(manager, len(order) + 1)
        if gate:
            gate_reports.append(gate)
        stages.append({
            "stage": len(order) + 1,
            "event": f"joint consolidate（生成 {len(consolidated)} 条）",
            "scores": evaluate(manager, order),
        })
    else:
        for t, domain in enumerate(order, 1):
            for marker in domain["markers"]:
                manager.add_semantic(memory_content(domain, marker), importance=0.5)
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
                "scores": evaluate(manager, order[:t]),
            })

    final_scores = evaluate(manager, DOMAINS)
    per_domain = {}
    for d in DOMAINS:
        own = None
        for st in stages:
            if d["name"] in st["scores"]:
                own = st["scores"][d["name"]]
                break
        final = final_scores[d["name"]]
        per_domain[d["name"]] = {
            "own_stage_score": own,
            "final_score": final,
            "retention_ratio": round(final / own, 6) if own else None,
        }

    mean_final = round(sum(final_scores.values()) / len(DOMAINS), 6)
    worst_final = min(final_scores.values())
    ratios = [v["retention_ratio"] for v in per_domain.values() if v["retention_ratio"] is not None]
    return {
        "policy": policy,
        "final_scores": final_scores,
        "mean_final": mean_final,
        "worst_final": worst_final,
        "min_retention_ratio": min(ratios) if ratios else None,
        "per_domain": per_domain,
        "stages": stages,
        "gate_reports": gate_reports,
    }


def summarize(results: dict) -> dict:
    casc = results["cascade"]
    joint = results["joint"]
    app = results["append_only"]
    rev = results["cascade_reverse"]
    delta = round(casc["mean_final"] - joint["mean_final"], 6)
    return {
        "h1_statement": "cascade 最终均值 > joint 最终均值",
        "h1_delta": delta,
        "h1_supported": delta > 0,
        "h1_negligible_delta_abs_le_0.05": abs(delta) <= 0.05,
        "append_only_mean_final": app["mean_final"],
        "cascade_mean_final": casc["mean_final"],
        "cascade_reverse_mean_final": rev["mean_final"],
        "joint_mean_final": joint["mean_final"],
        "reverse_direction_same_as_cascade": (rev["mean_final"] - joint["mean_final"]) > 0,
    }


class LossyConsolidator:
    """自测用：把一组记忆压成第一条的内容（明显丢信息）。"""

    def find_consolidatable(self, memories, **kwargs):
        return [list(memories)] if len(memories) >= 2 else []

    def consolidate(self, memories, topic=None):
        first = memories[0]
        return MemoryItem(
            id=f"lossy_{time.time_ns()}",
            content=first.content,
            memory_type="semantic",
            metadata={"consolidated_from": [m.id for m in memories]},
            importance=first.importance,
        )


def selftest() -> int:
    """注入退化：有损 consolidator 必须让得分掉下来；正向 append_only 必须全 1.0。"""
    red = run_policy("cascade", consolidator=LossyConsolidator(), with_gate=False)
    green = run_policy("append_only", with_gate=False)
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
    ap = argparse.ArgumentParser(description="V2.4 顺序写入留存实验")
    ap.add_argument("--selftest", action="store_true", help="注入有损 consolidator，证明指标会红")
    args = ap.parse_args()
    if args.selftest:
        return selftest()

    results = {p: run_policy(p) for p in POLICIES}
    summary = summarize(results)

    print("=" * 78)
    print("V2.4 顺序写入留存实验（Cascade 式分阶段整合 vs 联合整合 vs 只追加）")
    print("=" * 78)
    for p in POLICIES:
        r = results[p]
        print(f"\n[{p}] mean_final={r['mean_final']} worst={r['worst_final']} min_retention={r['min_retention_ratio']}")
        print("  final:", r["final_scores"])
        for st in r["stages"]:
            print(f"  stage {st['stage']}: {st['event']} -> {st['scores']}")
    print("\n[summary]")
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    evidence = {
        "experiment": "V2.4 顺序写入留存（Cascade 式分阶段整合 vs 一次性联合整合 vs 只追加）",
        "date": "2026-12-22",
        "motivation": (
            "Nemotron-Cascade（NeurIPS 2026）每加一个阶段就把所有既有域重测一遍；"
            "本实验把该协议搬到外存记忆：依次写入 4 个域，每阶段测所有已写域，"
            "比较分阶段整合（cascade）与全写完再一次性整合（joint）。"
        ),
        "hypothesis_h1": "cascade 的最终 4 域平均得分 > joint 的最终平均得分",
        "design": {
            "domains": DOMAINS,
            "template_tokens": TEMPLATE,
            "memories_per_domain": 3,
            "probe": "每个 marker 一条检索查询（top_k=3），内容含 marker 即命中；域得分=命中比例",
            "policies": list(POLICIES),
            "consolidator": "MemoryManager 默认 MockLLMConsolidator（Jaccard>=0.5, min_group_size=3, 摘要 200 字符截断）",
            "cross_domain_similarity": "4/8 = 0.50（达到 Mock 阈值，joint 会把 12 条并成 1 组）",
            "same_domain_similarity": "5/7 ≈ 0.714",
        },
        "policies": results,
        "summary": summary,
        "limitations": [
            "合成 harness（MockLLMConsolidator + TF-IDF 检索），不是生产 agent 实测；",
            "跨域 Jaccard=0.50 是构造出来的边界场景（共享模板措辞的域）；",
            "joint 的损失来自 Mock 摘要 200 字符截断；真实 LLM 改写式摘要是否同样退化需另测（见 consolidation_gate 的 semantic 判据与 semantic_matcher）。",
        ],
        "selftest": "python3 research/02-memory-vs-retrieval/experiments/v2_4_sequential_ingest_retention.py --selftest",
        "reproduce": "python3 research/02-memory-vs-retrieval/experiments/v2_4_sequential_ingest_retention.py",
    }
    evidence_path = os.path.join(REPO_ROOT, "evidence", "2026-12-22-v2_4-sequential-ingest-retention.json")
    os.makedirs(os.path.dirname(evidence_path), exist_ok=True)
    with open(evidence_path, "w", encoding="utf-8") as f:
        json.dump(evidence, f, ensure_ascii=False, indent=2)
    print(f"\n证据已落盘: {evidence_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
