"""
Consolidation regression gate — 记忆整合后的自动回归门。

动机（对应 Nemotron-Cascade 的「每加一个阶段，把之前所有域重跑一遍」）：
    `MemoryManager.consolidate_memories` 会删除被整合的原始记忆并写入摘要记忆。
    如果整合丢信息或把相邻模块改坏，旧记忆会悄悄退化。本门在整合完成后自动：

      1) 重跑 eval 子集（eval/cases.jsonl 的 15 条：api-core / retrieval /
         procedural / forgetting / conflict），判定逻辑完全复用 eval/run_cases.py
         （不改任何 case 的期望值或比较逻辑）；
      2) 保留检查：整合前该类型 store 里的每条记忆，若它已被删除，则其内容 token
         必须仍能在整合后的 store 内容里找到（token recall >= retention_threshold，
         默认 0.99）。当前 MockLLMConsolidator 的 `_simple_summarize` 在 200 字符
         处截断 —— 超长合并组会被这条抓成红。
         该判据可配置：`retention_criterion="semantic"` 使用 LCS 归一化覆盖率
         （容忍改写摘要；阈值 semantic_threshold=0.45），并可用 semantic_matcher
         注入 embedding 余弦 / LLM judge 等真正的语义判据；默认仍是精确的
         token_recall（兼容 Mock consolidator）。

报告写入 `manager.last_consolidation_gate_report`；不通过只 logger.warning，
不抛异常、不改变 consolidate_memories 的返回类型。

自测（证明门会红、不是装饰）：
    cd engineering/memory-system && python3 -m manager.consolidation_gate --selftest
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

DEFAULT_AXES: tuple[str, ...] = (
    "api-core",
    "retrieval",
    "procedural",
    "forgetting",
    "conflict",
)
DEFAULT_RETENTION_THRESHOLD = 0.99
DEFAULT_SEMANTIC_THRESHOLD = 0.45
RETENTION_CRITERIA: tuple[str, ...] = ("token_recall", "semantic")


def repo_root() -> Path:
    # manager/consolidation_gate.py -> engineering/memory-system/manager -> ... -> 仓库根
    return Path(__file__).resolve().parents[3]


def load_rows(axes: tuple[str, ...] = DEFAULT_AXES, cases_path: Optional[Path] = None) -> list[dict]:
    """读 eval/cases.jsonl 并按 axis 过滤（不改 cases 本身）。"""
    path = Path(cases_path) if cases_path else repo_root() / "eval" / "cases.jsonl"
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        row = json.loads(line)
        if row.get("axis") in axes:
            rows.append(row)
    return rows


def _load_eval_runner():
    """按文件路径加载 eval/run_cases.py（不改它、也不要求仓库根在 sys.path）。"""
    import importlib.util

    path = repo_root() / "eval" / "run_cases.py"
    spec = importlib.util.spec_from_file_location("_eval_run_cases_for_gate", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _aggregate(rows: list[dict], results: list[tuple[bool, str]]) -> dict:
    failed = []
    failed_by_axis: dict[str, list[str]] = {}
    for row, (ok, detail) in zip(rows, results):
        if not ok:
            failed.append({"id": row["id"], "axis": row["axis"], "detail": detail})
            failed_by_axis.setdefault(row["axis"], []).append(row["id"])
    total = len(rows)
    passed = total - len(failed)
    ok = total > 0 and not failed  # 空集不算通过
    return {
        "ok": ok,
        "total": total,
        "passed": passed,
        "failed": [f["id"] for f in failed],
        "failed_detail": failed,
        "failed_by_axis": failed_by_axis,
    }


def _error_payload(axes: tuple[str, ...], detail: str, judge: str) -> dict:
    return {
        "ok": False,
        "total": 0,
        "passed": 0,
        "failed": ["__eval_error__"],
        "failed_detail": [{"id": "__eval_error__", "axis": "gate", "detail": detail}],
        "failed_by_axis": {"gate": ["__eval_error__"]},
        "axes": list(axes),
        "judge": judge,
    }


def run_eval_subset(axes: tuple[str, ...] = DEFAULT_AXES, rows: Optional[list[dict]] = None) -> dict:
    """重跑 eval 子集。

    - rows 为 None：子进程跑 eval/run_cases.py --json（cwd=仓库根），再按 axis 过滤。
    - rows 给定（自测 / 注入退化用例用）：在当前进程里调用同一个 run_case() 判定。
    """
    if rows is not None:
        try:
            mod = _load_eval_runner()
            old_cwd = os.getcwd()
            os.chdir(repo_root())
            try:
                results = [mod.run_case(row) for row in rows]
            finally:
                os.chdir(old_cwd)
        except Exception as exc:  # noqa: BLE001 — 门自己出错必须显红，不能静默通过
            return _error_payload(axes, f"{type(exc).__name__}: {exc}", "in-process: eval/run_cases.py::run_case")
        payload = _aggregate(rows, results)
        payload["axes"] = sorted({r.get("axis", "") for r in rows})
        payload["judge"] = "in-process: eval/run_cases.py::run_case"
        return payload

    runner = repo_root() / "eval" / "run_cases.py"
    judge = "subprocess: eval/run_cases.py --json (axes filtered)"
    if not runner.is_file():
        return _error_payload(axes, f"找不到 {runner}", judge)
    try:
        proc = subprocess.run(
            [sys.executable, str(runner), "--json"],
            cwd=str(repo_root()),
            capture_output=True,
            text=True,
            timeout=120,
        )
    except Exception as exc:  # noqa: BLE001
        return _error_payload(axes, f"{type(exc).__name__}: {exc}", judge)
    if proc.returncode not in (0, 1):
        return _error_payload(axes, f"exit={proc.returncode} stderr={proc.stderr[-200:]}", judge)
    try:
        raw = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return _error_payload(axes, f"stdout 不是 JSON：{exc}", judge)

    selected = [r for r in raw.get("results", []) if r.get("axis") in axes]
    rows_like = [{"id": r["id"], "axis": r["axis"]} for r in selected]
    results = [(bool(r["ok"]), str(r.get("detail", ""))) for r in selected]
    payload = _aggregate(rows_like, results)
    payload["axes"] = list(axes)
    payload["judge"] = judge
    return payload


def _item_field(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _content_tokens(text: str) -> list[str]:
    return [t for t in (text or "").lower().split() if t]


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").lower())


def _lcs_length(a: str, b: str) -> int:
    """最长公共子序列长度（2 行滚动；a、b 为短文本，二次方可接受）。"""
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    for ch in a:
        cur = [0] * (len(b) + 1)
        for j, cj in enumerate(b, 1):
            cur[j] = prev[j - 1] + 1 if ch == cj else max(prev[j], cur[j - 1])
        prev = cur
    return prev[-1]


def lcs_similarity(content: str, after_texts: list[str]) -> float:
    """内建 semantic 代理：归一化 LCS 覆盖率（0–1）。

    不是真正的 embedding/LLM 语义判据，但能容忍改写（同义替换、语序调整）：
    对被删记忆的压缩文本在每条整合后文本上取 LCS 长度 / 原文本长度 的最大值。
    真实 LLM 改写摘要建议注入 semantic_matcher（embedding 余弦 / LLM judge）。
    """
    a = _compact(content)
    if not a:
        return 1.0
    best = 0.0
    for t in after_texts or []:
        b = _compact(t)
        if not b:
            continue
        best = max(best, _lcs_length(a, b) / len(a))
    return best


def check_retention(
    before_items: Optional[list[Any]],
    after_items: Optional[list[Any]],
    threshold: float = DEFAULT_RETENTION_THRESHOLD,
    *,
    criterion: str = "token_recall",
    semantic_threshold: float = DEFAULT_SEMANTIC_THRESHOLD,
    semantic_matcher: Optional[Any] = None,
) -> dict:
    """整合前后的保留检查。

    criterion:
      - "token_recall"（默认）：抽取式口径，被删记忆的 token 在整合后 store 里还能找到；
      - "semantic"：语义口径，被删记忆内容与整合后 store 内容的相似度 >= semantic_threshold
        （默认用 lcs_similarity 代理，可用 semantic_matcher(content, after_texts)->float 覆盖）。

    未在整合中被删除的条目（id 仍在 after 里）不检查，视为保留。
    """
    if criterion not in RETENTION_CRITERIA:
        raise ValueError(f"未知 retention criterion: {criterion!r}（可选 {RETENTION_CRITERIA}）")
    after = list(after_items or [])
    after_ids = {_item_field(m, "id") for m in after}
    after_tokens: set[str] = set()
    after_texts: list[str] = []
    for m in after:
        content = _item_field(m, "content", "") or ""
        after_tokens.update(_content_tokens(content))
        after_texts.append(str(content))

    lost = []
    checked = 0
    before = list(before_items or [])
    for m in before:
        mid = _item_field(m, "id")
        content = _item_field(m, "content", "") or ""
        if mid in after_ids:
            continue  # 未被整合，仍原样存在
        if criterion == "token_recall":
            toks = _content_tokens(content)
            if not toks:
                continue
            checked += 1
            hits = sum(1 for t in toks if t in after_tokens)
            score = hits / len(toks)
            limit = threshold
        else:
            if not content.strip():
                continue
            checked += 1
            matcher = semantic_matcher or lcs_similarity
            score = float(matcher(content, after_texts))
            limit = semantic_threshold
        if score < limit:
            lost.append({"id": mid, "score": round(score, 4), "content_prefix": content[:80]})
    return {
        "ok": not lost,
        "before_total": len(before),
        "checked": checked,
        "lost": lost,
        "threshold": threshold if criterion == "token_recall" else semantic_threshold,
        "criterion": criterion,
    }


class ConsolidationRegressionGate:
    """整合后自动回归门：eval 子集（代码级） + 保留检查（状态级）。"""

    def __init__(
        self,
        axes: tuple[str, ...] = DEFAULT_AXES,
        retention_threshold: float = DEFAULT_RETENTION_THRESHOLD,
        run_eval: bool = True,
        retention_criterion: str = "token_recall",
        semantic_threshold: float = DEFAULT_SEMANTIC_THRESHOLD,
        semantic_matcher: Optional[Any] = None,
    ):
        if retention_criterion not in RETENTION_CRITERIA:
            raise ValueError(f"未知 retention criterion: {retention_criterion!r}（可选 {RETENTION_CRITERIA}）")
        self.axes = tuple(axes)
        self.retention_threshold = retention_threshold
        self.run_eval = run_eval
        self.retention_criterion = retention_criterion
        self.semantic_threshold = semantic_threshold
        self.semantic_matcher = semantic_matcher

    def check(
        self,
        *,
        before_items: Optional[list[Any]] = None,
        after_items: Optional[list[Any]] = None,
        rows: Optional[list[dict]] = None,
    ) -> dict:
        if rows is not None:
            eval_report = run_eval_subset(self.axes, rows=rows)
        elif self.run_eval:
            eval_report = run_eval_subset(self.axes)
        else:
            eval_report = {"ok": True, "skipped": True, "total": 0, "passed": 0,
                           "failed": [], "failed_detail": [], "failed_by_axis": {},
                           "axes": list(self.axes), "judge": "skipped"}
        retention_report = check_retention(
            before_items,
            after_items,
            self.retention_threshold,
            criterion=self.retention_criterion,
            semantic_threshold=self.semantic_threshold,
            semantic_matcher=self.semantic_matcher,
        )
        ok = bool(eval_report.get("ok")) and bool(retention_report.get("ok"))
        return {
            "ok": ok,
            "status": "pass" if ok else "fail",
            "eval": eval_report,
            "retention": retention_report,
            "checked_at": time.time(),
        }

    def failure_summary(self, report: dict) -> str:
        parts = []
        failed_ids = report.get("eval", {}).get("failed") or []
        if failed_ids:
            parts.append(f"eval failed: {', '.join(failed_ids)}")
        lost = report.get("retention", {}).get("lost") or []
        if lost:
            parts.append("retention lost: " + ", ".join(f"{x['id']}(score={x['score']})" for x in lost))
        return "; ".join(parts) or "unknown"


def _cli() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="consolidation regression gate")
    ap.add_argument("--selftest", action="store_true", help="证明门会红：篡改一条 case 期望值必须判 fail")
    args = ap.parse_args()

    gate = ConsolidationRegressionGate()
    if args.selftest:
        rows = load_rows()
        good = gate.check(rows=rows)
        bad_rows = [dict(r) for r in rows]
        bad_rows[0]["expected"] = "__selftest_impossible_value__"
        bad = gate.check(rows=bad_rows)
        ok = bool(good["ok"]) and not bool(bad["ok"])
        print(json.dumps({
            "selftest_ok": ok,
            "checked": good["eval"]["total"],
            "good_ok": good["ok"],
            "bad_ok": bad["ok"],
            "bad_failed": bad["eval"]["failed"],
        }, ensure_ascii=False))
        return 0 if ok else 1

    report = gate.check()
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(_cli())
