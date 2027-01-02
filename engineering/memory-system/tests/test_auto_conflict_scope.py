"""
自动冲突检查的作用域与等价性测试（五问 2026-12-04 第 1 条）。

背景：`MemoryManager._auto_conflict_check` 在每次写入后做冲突检测。旧实现调用
`find_conflicts(全部记忆)`（O(n^2)/次），随后把「不涉及新记忆」的冲突对全部丢弃，
于是总代价 O(n^3)、99% 结果被扔掉（n=200 实测 66.7 s/次写入）。

本文件钉住两件事：
1. **作用域**：每次写入只做 n-1 次两两比较（新记忆 vs 每条已有记忆），不再全量两两；
2. **等价性**：产生的冲突标记序列与「旧实现的全量两两 + 过滤」逐条相同，
   包括多条冲突时 `conflict_with` 的覆盖顺序。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from memory.base import MemoryItem
from manager.conflict import ConflictDetector
from manager.memory_manager import MemoryManager


CORPUS = [
    "模型A 性能提升显著",
    "模型A 性能下降显著",
    "模型B 很稳定",
    "模型B 很不稳定",
    "检索 有效",
    "检索 失效",
    "记忆 可靠",
    "记忆 不可靠",
    "完全无关的天气记录",
]


def _reference_marks(manager, item):
    """旧实现（全量两两 + 过滤）的参考实现，用于等价性对照。"""
    store = manager._get_memory_store(item.memory_type)
    all_memories = store.list_all()
    conflicts = manager.conflict_detector.find_conflicts(all_memories)
    marks = []
    for m1, m2 in conflicts:
        if m1.id != item.id and m2.id != item.id:
            continue
        other = m2 if m1.id == item.id else m1
        meta = dict(item.metadata or {})
        meta["conflict_candidate"] = True
        meta["conflict_with"] = other.id
        store.update(item.id, metadata=meta)
        marks.append({
            "memory_id": item.id,
            "conflict_with": other.id,
            "other_content": other.content,
        })
    return marks


def _build(manager, corpus):
    """按语料写入，返回每次写入的新记忆与 (新实现 marks, 参考 marks)。"""
    rows = []
    for text in corpus:
        item = manager.semantic.add(text, importance=0.5)
        got = manager._auto_conflict_check(item)
        want = _reference_marks(manager, item)
        rows.append((text, got, want))
    return rows


class TestAutoConflictScope:
    def test_marks_match_bruteforce_reference(self):
        """新实现与旧实现（全量两两 + 过滤）逐条等价。"""
        new_mgr = MemoryManager()
        new_rows = _build(new_mgr, CORPUS)
        # 两个管理器各自生成 id，故按 (other_content, 出现顺序) 比对，不比对 id 字面量。
        old_mgr = MemoryManager()
        for text, got, _ in new_rows:
            item = old_mgr.semantic.add(text, importance=0.5)
            want = _reference_marks(old_mgr, item)
            assert [m["other_content"] for m in got] == [m["other_content"] for m in want], (
                f"{text}: 新实现 {got} != 参考 {want}")

    def test_conflict_detected_both_directions(self):
        """正例：同主题 + 反义 → 至少一条冲突；负例：无关主题 → 无冲突。"""
        mgr = MemoryManager()
        mgr.add_semantic("模型A 性能提升显著")
        marks = mgr._auto_conflict_check(mgr.semantic.add("模型A 性能下降显著"))
        assert len(marks) == 1, marks
        assert marks[0]["other_content"] == "模型A 性能提升显著"

        mgr2 = MemoryManager()
        mgr2.add_semantic("模型A 性能提升显著")
        assert mgr2._auto_conflict_check(mgr2.semantic.add("完全无关的天气记录")) == []

    def test_comparisons_are_linear_not_all_pairs(self):
        """作用域：第 k 次写入只做 k-1 次 detect_conflict（不是 k(k-1)/2 次）。"""
        mgr = MemoryManager()
        counter = {"n": 0}
        real = mgr.conflict_detector.detect_conflict

        def counting(a, b):
            counter["n"] += 1
            return real(a, b)

        mgr.conflict_detector.detect_conflict = counting
        for i in range(6):
            before = counter["n"]
            mgr.add_semantic(f"实体{i%3} 指标提升 第{i}条")
            assert counter["n"] - before == i, (i, counter["n"] - before)
