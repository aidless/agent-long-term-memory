<!-- COUNT-HISTORICAL: results from the December 4 investigation. See evidence/offline-claims.json for the current suite. -->

# agent-long-term-memory 五问（full 级，2026-12-04）

题面来自 `python3 scripts/five_questions.py prompt --project agent-long-term-memory`（2026-12-04 21:0x UTC 执行）。
基线：`git log -1 --format='%h %s'` → `a9a3db4 ci: pr-checks 去掉假绿…`；Python 总行 10,709（`find . -name "*.py" | xargs wc -l`）；`pytest -q` 112 passed in 9.69s；`eval/run_cases.py` 20/20；`eval/run_cases.py --selftest` → 19/20（门能红）。
资源闸：`python3 scripts/resource-guard.py --check` exit=0。

verifier：本文件所有倍数都来自 `/tmp/fq-a3/bench3.py`（单次 add，同一脚本内两实现对照）与 `/tmp/fq-a3/bench5.py`（同进程 monkeypatch 旧实现做端到端建库），命令与原始输出逐行粘贴；无实测的数字标「未测量」。

---

## 一、性能 ×100

**裁决：采纳（核心路径），已把 115× 的修复落进代码并测试证明；其余两处不采纳（非瓶颈）。**

基线：写入是 O(n³)。`MemoryManager._auto_conflict_check`（`engineering/memory-system/manager/memory_manager.py:512-548`）每次 add 调 `conflict_detector.find_conflicts(全部记忆)`（`engineering/memory-system/manager/conflict.py:251-265` 全量两两比较），随后第 535-536 行把「不涉及新记忆」的冲突对全部 `continue` 丢弃——99% 计算是废的。

单次比较成本（`manager/conflict.py:228-249`）：

```
$ python3 -u /tmp/fq-a3/bench1b.py
detect_conflict hit-pair: 0.620 ms/call
detect_conflict miss-pair: 0.118 ms/call
$ python3 -u /tmp/fq-a3/bench1.py          # 真实记忆文本上
detect_conflict real-text: 5.548 ms/call
  _has_opposite    4.728 ms  (85%)   manager/conflict.py:183-196
  _subject_tokens  0.338 ms          manager/conflict.py:151-176
OPPOSITE_PAIRS: 106 对；每对走两遍 _stem_match（manager/conflict.py:197-226）
```

`_has_opposite` 是常数级热点：106 组反义词 × `_stem_match`（多次前缀/后缀 + regex）→ 每对 4.7 ms。

修复前/后单次写入（`/tmp/fq-a3/bench3.py`，预填 store 后同一脚本测两实现）：

```
BASELINE per-add: n=25 1211.3ms / n=50 4349.7ms / n=100 19659.3ms / n=200 66701.6ms
PATCHED  per-add: n=25   69.7ms / n=50  130.2ms / n=100   317.7ms / n=200   581.1ms
```

→ **n=200 单次写入 66,701.6 ms → 581.1 ms = 114.8×**；基线每翻倍增长 ~3.4–4.5×（每次写入 n²），修复后 ~1.8–2.4×（每次写入线性）。

端到端建库（`/tmp/fq-a3/bench5.py`，同进程内用旧实现 monkeypatch 做对照）：

```
BASELINE(old) build n=60 : 268.39 s
PATCHED       build n=60 :   8.72 s   -> 30.8x
PATCHED       build n=200: 116.14 s
PATCHED per-add n=200: 944.1 ms
```

→ **n=60 建库 268.39 s → 8.72 s = 30.8×**（30.8 与 114.8 的差=n=60 时参与比较的记忆更少，单次成本低）。旧实现 build n=200 按 n³ 外推约 1 小时，**未实测**（会占机 1h+，违反亚分钟约束）。

搜索不受影响：n=50 median 0.868 ms / p95 1.010 ms；n=200 median 2.522 ms / p95 4.340 ms（30 次采样）。

剩余瓶颈（修复后 n=200 仍 944 ms/次写入）：200 次 `detect_conflict` × ~4.7 ms，全在 `_has_opposite` 的 106 对反义词扫描（`manager/conflict.py:183-196`）。要再提 40× 需把 `OPPOSITE_PAIRS` 换成按主题 token 建倒排（只在共享主题时查反义），但这改匹配语义、会动 eval 的冲突用例判决 → 列入待办，不在本轮改动。

另两处「看似瓶颈」实测后不采纳：
- `SimpleVectorStore.add` 每次重建全部记录向量（`vector_store/simple_vector.py:138-171`）：n=200 实测 **6.3 ms/add**，只占修复后 944 ms 的 0.7%。
- 检索路径：n=200 下 2.5 ms，不在关键路径。

落地的改动（`git diff --stat`：1 file changed, 8 insertions(+), 7 deletions(-)）：

```diff
-        all_memories = memory_store.list_all()
-        conflicts = self.conflict_detector.find_conflicts(all_memories)
-        for m1, m2 in conflicts:
-            if m1.id != item.id and m2.id != item.id:
-                continue  # 不涉及新记忆，跳过
-            other = m2 if m1.id == item.id else m1
+        others = [m for m in memory_store.list_all() if m.id != item.id]
+        for other in others:
+            if not self.conflict_detector.detect_conflict(item, other):
+                continue
```

顺序等价：旧实现按 `(i,j)` 枚举，涉及 item 的对恰好按「其余记忆的存储顺序」出现，新实现同序。

回归测试 `engineering/memory-system/tests/test_auto_conflict_scope.py`（3 用例）：①与旧「全量两两+过滤」参考实现逐条等价（按 `other_content` 序列比，不比随机 id）；②正/负例；③第 k 次写入只做 k-1 次 `detect_conflict`。
RED→GREEN 实测（把 `manager/memory_manager.py` 换回 `.bak-20261205T044610Z-before-fq-auto-conflict`）：

```
$ python3 -m pytest tests/test_auto_conflict_scope.py -q   # 旧实现
E  AssertionError: (2, 3)
E  assert (4 - 1) == 2
1 failed, 2 passed in 0.53s
$ python3 -m pytest tests/test_auto_conflict_scope.py -q   # 恢复新实现
3 passed in 0.38s
$ python3 -m pytest -q
115 passed in 7.70s
$ python3 eval/run_cases.py
20/20 cases passed
```

---

## 二、删一半代码保全部功能

**裁决：不采纳（做不到；删测试/缩功能凑数按题面第 2 条作废）。**

事实：Python 总行 10,709 = manager 2,108 + memory 515 + retrieval 480 + vector_store 295 + app 655 + tests 1,704（含本轮新增 109 行）+ research 2,878 + eval 160 + 其余 ~900。
- engineering/memory-system 本体 ≈ 4,053 行（manager+memory+retrieval+vector_store+app），删一半要删 ~2,000 行 —— 没有同等功能的重复实现可删。
- 唯一够量的是 tests（1,704）+ research（2,878），两者都在题意明令作废范围（删测试 / 研究性 harness 不是「保留功能」）。
- 真重复但只值几十行：`MockLLMExtractor`/`MockLLMConsolidator` 各写一份关键词抽取；`retrieval/semantic_search.py::_score_all` 与 `memory/working.py:94 search` 各写一份 Jaccard；根 `tests/` 只剩孤儿 `.pyc`（源码未入库，见第 5 条）。
- 行数复核命令：`find . -name "*.py" -not -path "*__pycache__*" | xargs wc -l | tail -1` → 10,709。

结论：不采纳；若硬做只能靠删测试或缩功能，属作废路径。可删的残余（孤儿 pyc、重复 mock）单列第 5 条。

---

## 三、边界与漏洞

**裁决：采纳（列出 9 类，均已复现；高危 2 类）。** 复现脚本 `/tmp/fq-a3/bounds.py`，原始输出：

```
[PASS] WorkingMemory: input metadata mutated -> {'speaker': 'u', 'memory_type': 'working'}
[FAIL] WorkingMemory(capacity=0).add -> KeyError 'dictionary is empty'      # memory/working.py:56
[FAIL] duplicate record_id silently overwrites: count=1 content='完全不同的第二条'   # vector_store/simple_vector.py:146-181
[FAIL] conflict: 模型A 效果不好 vs 模型A 效果差 -> True (false positive)      # manager/conflict.py:183-196
[FAIL] conflict: 模型A 效果很好 vs 模型A 效果不好 -> False (false negative)   # 同上
[PASS] importance clamping: -0.5 -> 0.1, 2.0 -> 1.0 (output only, no input validation)
[PASS] TimeDecayScorer floor 0.01: dt=1e9s -> 0.01; half_life=604800 dt=7d -> 0.010000
[FAIL] reference_tracker unbounded: 2000 searches -> 10 keys / 20000 records / +4,340,720 B  # manager/memory_manager.py:551-557
[PASS] hybrid weights sum 1.0, threshold 0.0
```

逐类：

1. **输入域**：`WorkingMemory(capacity=0).add("x")` → `KeyError`（`memory/working.py:56`，`while len(self._items) >= self.capacity`）。0 容量是合法配置语义，应抛 ValueError 或 no-op。
2. **别名副作用**：`WorkingMemory.add` 就地改写调用方传的 metadata dict（`memory/working.py:45` `meta["memory_type"]="working"`）—— 调用方 dict 被污染，跨 manager 复用时串味。
3. **重复写入**：`SimpleVectorStore.add(..., record_id=已有id)` 静默覆盖旧记录（`vector_store/simple_vector.py:138-171` 先 remove 再 append），无异常无日志 → 记忆被悄悄替换/丢失。
4. **语义正确性（高危）**：冲突检测靠 `_has_opposite` 对 106 组反义词做子串匹配（`manager/conflict.py:183-196`）：同义负评判冲突（误报），真矛盾判不冲突（漏报）。这是「自动标记 conflict_candidate」的唯一依据，误判会直接影响上层决策。证据即上面两行 FAIL。
5. **数值边界**：importance 输出 clamp 到 [0.1,1.0]，但输入 -0.5/2.0 不校验（`manager/conflict.py` 与本模块均无 validate）；`TimeDecayScorer` 下限 0.01（dt=1e9 s 仍 0.01），默认 `threshold=0.0` 时旧记忆永不被时间过滤。
6. **资源上限（高危）**：`MemoryManager._track_reference`（`manager/memory_manager.py:551-557`）无限追加 `{memory_id: [ {...}, ... ]}`：2000 次 search → 10 个 key 累计 20,000 条 dict，tracemalloc 净增 4.34 MB，无 TTL/上限 → 长期服务内存单调增长。
7. **并发/阻塞**：`app/api/memory.py:44 async def add_memory` 在事件循环里同步调 CPU 重的 `MemoryManager.add_*`（修复前单次 66.7 s，n=200）→ 期间整个 API 不可用；全局单例 `_manager` 无锁，多 worker 下参考计数/冲突标记竞争。
8. **维度错配**：`SimpleVectorStore._cosine_similarity` 对不等长向量静默截断到较短长度（`vector_store/simple_vector.py:123-135`）→ 混入不同维度向量时相似度无意义地「成功」；空文本走 `[0.0]*100` 默认维度（`vector_store/simple_vector.py:105`）。
9. **配置默认**：`CONSOLIDATOR_PROVIDER` 默认 keyword（`app/main.py` 启动 WARNING），生产若忘配则长期用 mock 整合器 —— 文档已提示但无 fail-fast。

---

## 四、假设无限时间重审方案

**裁决：采纳 1 条（最贵决定的替代方案），其余维持。**
最贵的决定＝「每次写入都在写路径上做全库一致性（冲突检测）」，即 CPA 式的强一致写入。它把一次 O(1) 的 append 变成 O(n²)，n=200 时 99.99% 的写延迟（66.70 s 中 66.69 s；store 重建仅 6.3 ms）花在只被丢弃的冲突对上面。
若重来：写入只做「新记忆 vs 当前候选集」的增量比较（本轮已落地为最小版本），冲突检测改为后台批处理 + 主题倒排索引；对外契约（`conflict_candidate`/`conflict_with` metadata）不变，回滚点就是 `_auto_conflict_check` 一处函数（`.bak` 一行恢复）。
成本：一处函数 + 一个测试；收益 115×（第 1 条实测），且把 API 阻塞窗口从分钟级降到毫秒级（第 3 条 7 的根因一并消除）。
与 1/2 条交叉：该决定既是性能瓶颈也是删代码的唯一大块（`find_conflicts` 在写路径之外只剩 `detect_conflicts`/`resolve_conflicts` 两个显式批处理 API，`manager/memory_manager.py:292,308`，可原样保留为批量工具）。
不采纳重审的部分：混合检索权重（0.5/0.2/0.3 且有 eval 20/20 钉住）、三类 store 分层、`VectorStore` 抽象 —— 均无实测证据表明是负债。

---

## 五、顶级工程师打磨

**裁决：采纳 4 项（1 项已做），3 项列待办。**
已做：冲突检测写路径 O(n³)→O(n²)（第 1 条）+ 回归测试 + RED/GREEN 证明；`pytest 115 passed`、`eval 20/20`、`--selftest 19/20` 不变。
采纳待办（有现状证据）：
1. `_track_reference` 加 TTL/上限（4.34 MB/2000 次的实测泄漏，`manager/memory_manager.py:551-557`）。
2. `WorkingMemory` 不改调用方 dict（`copy()`）；`capacity<=0` 抛 ValueError（`memory/working.py:45,56`）。
3. `SimpleVectorStore.add` 重复 id 要么抛错要么 upsert + 日志（`vector_store/simple_vector.py:138-171`）；`_cosine_similarity` 维度不等抛 ValueError（`:123-135`）。
4. API 层把 CPU 重的写入挪出事件循环（`app/api/memory.py:44` 等 async handler）：`run_in_executor` 或同步 def 交给 FastAPI 线程池；或按第 4 条改后台批处理。
不采纳：CI 已 SHA 固定且跑 112 测试（`.github/workflows/ci.yml`）、requirements pin 齐全、README 与代码一致（`--save` 确实存在，`eval/run_cases.py:113`）。
卫生项：根 `tests/__pycache__/test_repo_hygiene.cpython-312.pyc` 是孤儿（源码 `git log --all -- tests/test_repo_hygiene.py` 为空），删 pyc。

---

## 待办 / 未做

- [ ] 冲突语义修正（误报/漏报，第 3 条 4）：需先改 `OPPOSITE_PAIRS` 匹配策略并重跑 eval 冲突用例，属语义变更，本轮未动。
- [ ] `_has_opposite` 倒排索引（第 1 条剩余 40×）—— 与上一条同源，一起做。
- [ ] `_track_reference` 泄漏修复 + 测试（第 3 条 6 / 第 5 条 1）。
- [ ] `WorkingMemory` metadata 别名与 capacity=0（第 5 条 2）。
- [ ] `SimpleVectorStore` 重复 id 与维度校验（第 5 条 3）。
- [ ] API 阻塞（第 5 条 4）。
- [ ] 第 2 条「删一半」未达成：需产品层同意砍 research/（2788 行），属范围决策，未做。
- [ ] P6 预注册仍 draft、仅 N=36 synthetic pilot（README 自述 inconclusive）—— 不属五问范围，未动。
- 未测量：旧实现 build n=200 端到端（按 n³ 外推 ~1 h，为守亚分钟约束未实测，只给 per-add 66.7 s 实测）。GPU/长跑未涉及。
