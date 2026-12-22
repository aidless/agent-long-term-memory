"""
Consolidation regression gate 测试（选 C：整合后自动重跑 eval 子集 + 保留检查）。

覆盖：
1. 默认子集 = 15 条（api-core / retrieval / procedural / forgetting / conflict）且当前仓库全绿；
2. 注入坏 case（篡改期望值）→ 门必须报红；
3. 注入代码退化（get_stats 返回错值）→ 门必须报红；
4. 注入整合丢信息（有损 consolidator）→ 保留检查必须报红；
5. 正常整合 → 门绿、报告挂在 manager.last_consolidation_gate_report；
6. run_regression_gate=False → 不跑门。
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from manager.consolidation_gate import (
    DEFAULT_AXES,
    ConsolidationRegressionGate,
    check_retention,
    load_rows,
)
from manager.memory_manager import MemoryManager
from memory.base import MemoryItem

COHESIVE = [
    "user prefers dark theme interface design",
    "user prefers dark theme code editor",
    "user prefers dark theme terminal app",
]


class TestGateDefault:
    def test_default_subset_is_15_and_green(self):
        gate = ConsolidationRegressionGate()
        report = gate.check()
        assert report["ok"] is True, report
        assert report["eval"]["total"] == 15
        assert report["eval"]["passed"] == 15
        assert report["eval"]["failed"] == []
        assert report["retention"]["ok"] is True
        assert report["retention"]["checked"] == 0
        assert set(DEFAULT_AXES) == {"api-core", "retrieval", "procedural", "forgetting", "conflict"}

    def test_default_rows_are_the_expected_axes(self):
        rows = load_rows()
        assert len(rows) == 15
        assert {r["axis"] for r in rows} == set(DEFAULT_AXES)


class TestGateCanGoRed:
    def test_tampered_case_expectation_turns_gate_red(self):
        rows = load_rows()
        tampered = [dict(r) for r in rows]
        tampered[0]["expected"] = "__injected_impossible_value__"
        report = ConsolidationRegressionGate().check(rows=tampered)
        assert report["ok"] is False
        assert report["status"] == "fail"
        assert tampered[0]["id"] in report["eval"]["failed"]

    def test_injected_code_regression_turns_gate_red(self, monkeypatch):
        # 在进程内跑同一个 run_case()；把 get_stats 改坏，api-01 必须变红
        monkeypatch.setattr(
            MemoryManager,
            "get_stats",
            lambda self: {"semantic_count": 0},
        )
        rows = load_rows()
        report = ConsolidationRegressionGate().check(rows=rows)
        assert report["ok"] is False
        assert "api-01-stats-count" in report["eval"]["failed"]

    def test_lossy_consolidation_turns_gate_red(self):
        class LossyConsolidator:
            def find_consolidatable(self, memories, **kwargs):
                return [list(memories)] if len(memories) >= 2 else []

            def consolidate(self, memories, topic=None):
                first = memories[0]
                return MemoryItem(
                    id=f"lossy_{int(time.time() * 1000)}",
                    content=first.content,  # 故意只留第一条，丢掉其余记忆
                    memory_type="semantic",
                    metadata={"consolidated_from": [m.id for m in memories]},
                    importance=max(m.importance for m in memories),
                )

        manager = MemoryManager()
        manager.consolidator = LossyConsolidator()
        for content in COHESIVE:
            manager.add_semantic(content)
        consolidated = manager.consolidate_memories("semantic")
        assert consolidated, "整合未发生，测试前提不成立"
        report = manager.last_consolidation_gate_report
        assert report is not None
        assert report["ok"] is False
        assert report["retention"]["ok"] is False
        assert len(report["retention"]["lost"]) >= 1


class TestGateIntegration:
    def test_healthy_consolidation_gate_green_and_report_saved(self):
        manager = MemoryManager()
        for content in COHESIVE:
            manager.add_semantic(content)
        consolidated = manager.consolidate_memories("semantic")
        assert consolidated, "整合未发生（关键词重叠不足？）"
        report = manager.last_consolidation_gate_report
        assert report is not None
        assert report["ok"] is True, report
        assert report["eval"]["passed"] == 15
        assert report["retention"]["checked"] == 3
        assert report["retention"]["lost"] == []

    def test_gate_can_be_disabled(self):
        manager = MemoryManager()
        for content in COHESIVE:
            manager.add_semantic(content)
        manager.consolidate_memories("semantic", run_regression_gate=False)
        assert manager.last_consolidation_gate_report is None


class TestRetentionUnit:
    def test_untouched_items_are_not_checked(self):
        a = MemoryItem(id="a", content="alpha beta", memory_type="semantic")
        report = check_retention([a], [a])
        assert report["ok"] is True
        assert report["checked"] == 0

    def test_deleted_item_content_missing_is_lost(self):
        a = MemoryItem(id="a", content="alpha beta gamma", memory_type="semantic")
        b = MemoryItem(id="b", content="alpha beta", memory_type="semantic")
        report = check_retention([a, b], [b])
        assert report["ok"] is False
        assert report["lost"][0]["id"] == "a"
        assert report["lost"][0]["score"] < 0.99
        assert report["criterion"] == "token_recall"

    def test_unknown_criterion_raises(self):
        a = MemoryItem(id="a", content="alpha", memory_type="semantic")
        try:
            check_retention([a], [], criterion="bogus")
        except ValueError:
            pass
        else:
            raise AssertionError("未知 criterion 应抛 ValueError")


class RewriteConsolidator:
    """模拟真实 LLM 改写式摘要：不保留原文 token，只保留语义。"""

    def __init__(self, summary, min_group_size=3):
        self.summary = summary
        self.min_group_size = min_group_size

    def find_consolidatable(self, memories, **kwargs):
        return [list(memories)] if len(memories) >= self.min_group_size else []

    def consolidate(self, memories, topic=None):
        return MemoryItem(
            id=f"rewrite_{time.time_ns()}",
            content=self.summary,
            memory_type="semantic",
            metadata={"consolidated_from": [m.id for m in memories]},
            importance=0.6,
        )


SUMMARY_EN = (
    "The user likes dark-themed interfaces and uses dark mode across their "
    "code editor, terminal, and design tools."
)
ZH_MEMORIES = [
    "用户喜欢深色主题界面设计",
    "用户喜欢深色主题的代码编辑器",
    "用户喜欢深色主题的终端应用",
]
SUMMARY_ZH_LOSSY = "用户偏好深色界面，在代码编辑器中使用深色模式。"


class TestSemanticCriterion:
    def test_mock_summaries_pass_semantic_criterion(self):
        manager = MemoryManager()
        manager.consolidation_gate = ConsolidationRegressionGate(retention_criterion="semantic")
        for content in COHESIVE:
            manager.add_semantic(content)
        consolidated = manager.consolidate_memories("semantic")
        assert consolidated
        report = manager.last_consolidation_gate_report
        assert report["ok"] is True, report
        assert report["retention"]["criterion"] == "semantic"
        assert report["retention"]["lost"] == []

    def test_rewrite_summary_has_no_false_positive_under_semantic_criterion(self):
        manager = MemoryManager()
        manager.consolidator = RewriteConsolidator(SUMMARY_EN)
        manager.consolidation_gate = ConsolidationRegressionGate(retention_criterion="semantic")
        for content in COHESIVE:
            manager.add_semantic(content)
        consolidated = manager.consolidate_memories("semantic")
        assert consolidated
        report = manager.last_consolidation_gate_report
        assert report["retention"]["checked"] == 3
        assert report["retention"]["lost"] == []
        assert report["ok"] is True, report

    def test_rewrite_summary_flags_loss_under_token_criterion(self):
        # 精确 token 判据会在改写摘要上误报——这正是需要 semantic 判据的原因
        manager = MemoryManager()
        manager.consolidator = RewriteConsolidator(SUMMARY_EN)
        for content in COHESIVE:
            manager.add_semantic(content)
        consolidated = manager.consolidate_memories("semantic")  # 默认 token_recall
        assert consolidated
        report = manager.last_consolidation_gate_report
        assert report["retention"]["ok"] is False
        assert report["ok"] is False

    def test_semantic_criterion_still_flags_a_lossy_rewrite(self):
        manager = MemoryManager()
        manager.consolidator = RewriteConsolidator(SUMMARY_ZH_LOSSY, min_group_size=2)
        manager.consolidation_gate = ConsolidationRegressionGate(retention_criterion="semantic")
        ids = [manager.add_semantic(content).id for content in ZH_MEMORIES]
        consolidated = manager.consolidate_memories("semantic")
        assert consolidated
        report = manager.last_consolidation_gate_report
        assert report["retention"]["ok"] is False
        assert report["ok"] is False
        lost_ids = {x["id"] for x in report["retention"]["lost"]}
        assert ids[2] in lost_ids  # 终端应用被摘要丢掉了

    def test_custom_semantic_matcher_is_pluggable(self):
        manager = MemoryManager()
        manager.consolidator = RewriteConsolidator(SUMMARY_ZH_LOSSY, min_group_size=2)
        manager.consolidation_gate = ConsolidationRegressionGate(
            retention_criterion="semantic",
            semantic_matcher=lambda content, after_texts: 0.9,  # 假设 embedding/LLM 判官认为语义都在
            semantic_threshold=0.8,
        )
        for content in ZH_MEMORIES:
            manager.add_semantic(content)
        manager.consolidate_memories("semantic")
        report = manager.last_consolidation_gate_report
        assert report["retention"]["ok"] is True
        assert report["ok"] is True, report
