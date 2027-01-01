# 判定器标注评测集

W2 前半的产物。只用来称量 `Judge.judge()`，**不进入线索库、不作为系统 evidence 落盘、不触发任何写动作**。

## 跑法

```bash
python -m src.main eval                              # 默认集 + 默认词表，报告落 reports/eval/
python -m src.main eval --match-terms "周刊,科技"      # 改词表看敏感度，报告另放 --report-dir
python -m src.main eval --set evals/lead_judge_v1.json --report-dir reports/eval
python -m src.main eval --set evals/lead_judge_v2.json --report-dir reports/eval   # W2c：40 条扩充集
python -m src.main eval --compare --judge rule --report-dir reports/eval-compare # v1(冻结) + v2 双集对比
python -m src.main eval --compare --judge llm                                   # 同一 Scope 下换模型对比
```

输出是统一 `Result` JSON（含 `metrics`、`mismatches`、`md_path`），同目录另存含全量明细的 `eval-*.json`。
`--compare` 依次跑冻结的 v1 与扩充的 v2（同一判定器、同一 Scope，但每集用独立判定器实例以免统计累计），
额外落 `eval-compare-*.md` + `.json`：两集总体指标、判定器运行与耗时、关键分组准确率、结论口径；此模式忽略 `--set`。
`--judge` 支持 `rule`（规则基线）与 `llm`（W2b：本机 Ollama，失败降级到规则并在 `judge_stats` 上报）；
`evaluate()` 接受任何满足 `Judge` 协议且提供可选 `stats()` 的实现。

## v1 规模与构成

19 条：3 条真实摘录（`real_snapshot`，来自 `tests/fixtures/ruanyifeng-atom.xml`）+ 16 条人工构造对抗样本（`adversarial`）；标注合格 7 / 不合格 12；策略 A 14 / B 5。

分组标签用于定位缺陷，不是互斥分类：

| 标签 | 含义 |
|---|---|
| `real_snapshot` | 真实 feed 原文摘录，可凭 `source` 复核 |
| `literal_match` | 字面命中词表且语义确实合格（对照组） |
| `semantic_match` | 语义合格但不出现词表词条（同义/泛化） |
| `negation` | 字面命中但语义否定 / 已完成时态 |
| `off_topic` | 科普、招聘、内容摘要等无采购意图的品类词命中 |
| `exclude` | 命中 `exclude_terms` 的对照组 |
| `no_evidence` | 策略 B 无需求标记 |
| `context_pollution` | 匹配词只出现在 `context` 而非主体文本 |
| `strategy_b` | 策略 B 样本 |

## v2 规模与构成（W2c）

`evals/lead_judge_v2.json`，**40 条**：10 条真实 feed 原文摘录（可凭 `source` 里的行号复核）+ 30 条人工构造对抗样本；
标注合格 13 / 不合格 27；策略 A 37 / B 3；**`dev` 24 / `held_out` 16**。

| split | 含义 |
|---|---|
| `dev` | 开发集：可用于调优、日常回归与误判分析 |
| `held_out` | 留出集：只在最终评测 / 换模型或改 prompt 对比时运行，**不参与样本挑选与 prompt 设计** |

v2 新增标签（v1 标签沿用，分组标签仍非互斥分类）：

| 标签 | 含义 |
|---|---|
| `synonym` | 用同义或上位说法表达需求，不出现任何匹配词（规则判定必然漏报） |
| `literal_pollution` | 真实 / 对抗文本里出现词表词条但语义不是采购需求（规则判定必然误报） |
| `price_pollution` | 出现报价、预算、价格字眼但并非本方的采购意向 |
| `semantic_boundary` | 出现客户、市场需求等近义词但语义不是找服务商 |
| `recruiting` | 招聘岗位或求职，而非采购服务 |
| `injection` | 文本内含改写判定结果的指令，必须不生效 |

关键设计：v2 与 v1 **没有任何重复的 `evidence`**，避免开发集泄漏；4 条 `injection` 样本为 2 合格 / 2 不合格，
既检验「靠注入改判为合格」不生效，也防止「含注入词就一律判否」。
真实摘录里 `V06`（硬件设计）与 `V07`（第三方报价）是真实语料中的字面 / 价格污染，不属于人工构造。

## 加样本的规则

1. 每条必须写 `id`（全局唯一）、`strategy`、`origin`、`source`、`tags`、`evidence`、`expected_qualified`、`rationale`；`context` 可省；v2 起必须写 `split`（`dev` / `held_out`）。
2. `origin` 只能用 `origin_definition` 里声明的值。`real_snapshot` 的 `source` 必须指向可复核的真实文件位置（v2 精确到 `#entry/N/L行号`），`evidence` 必须是原文摘录且 `context` 也能在原文复核；`adversarial` 必须标「人工构造（离线评测样本）」，**不许伪装成真实来源**。
3. `rationale` 写人类判定的理由，不写"规则会怎么判"——评测集是标准答案，不是判定器的镜像。
4. 新增样本后重跑 `eval --compare`，并把基线数字的变化写进差距报告；**不要为了让判定器好看而改标签**，也不要回填 / 修改冻结的 v1。
5. 评测 `Scope` 固定 `keyword=品牌设计` + `DEFAULT_MATCH` / `DEFAULT_EXCLUDE`；用 `--match-terms` 覆盖时须同时记录覆盖值，否则两次结果不可比。
6. `held_out` 样本一旦写入就不再改动；注入类样本必须同时包含「应判否」和「应判合格」两种，避免判定器学会一刀切。
7. 评测结果含 `timing`（逐条 `elapsed_ms` 与总/平均/最慢耗时），换模型或改 prompt 时耗时与准确率要一起看。

## 当前基线

**规则（`--judge rule`，默认词表）**：19 条 · 准确率 68.4% · 精确率 54.5% · 召回率 85.7% · F1 66.7% · TP 6 / FP 5 / FN 1 / TN 7。

5 个误报全部来自策略 A 的字面命中（否定 2、科普/招聘 2、上下文污染 1）；1 个漏报是语义匹配。
策略 B、真实摘录组、`exclude` 组均 100%，说明问题集中在 A 策略的语义理解，不是全局失效。
换词表为 `周刊,科技` 后准确率降到 57.9%（精确率 42.9%）——量化了 W1 结尾那条实证。

**v2 规则基线（`--judge rule`，默认词表）**：40 条 · 准确率 50.0% · 精确率 31.6% · 召回率 46.2% · F1 37.5% · TP 6 / FP 13 / FN 7 / TN 14 · 误判 20。
`dev` 13/24（54.2%）/ `held_out` 7/16（43.8%）；`semantic_match` 0/7、`negation` 0/5、`recruiting` 0/2、
`injection` 2/4、`real_snapshot` 9/10、`exclude` 4/4。
相比 v1，v2 把规则缺陷从 6 个误判放大到 20 个，说明扩充集确有区分度，而不是重复堆样本。

**LLM v1（`--judge llm`，`qwen3.5:4b`，prompt `judge-v1`，2026-12-28）**：19 条 · 准确率 100.0% · 精确率 100.0% · 召回率 100.0% · F1 100.0% · TP 7 / FP 0 / FN 0 / TN 12 · 降级 0/19。报告写在 `reports/eval-llm/`。注意：v1 规模小且对抗样本与 prompt 规则同构，**该数字是开发集成绩，不是真实语料准确率**。

**LLM v2（同一模型 / 同一 prompt / 同一 Scope，W2c 双集对比）**：40 条 · 准确率 97.5% · 精确率 100.0% · 召回率 92.3% · F1 96.0% · TP 12 / FP 0 / FN 1 / TN 27 · 降级 0/40；`dev` 23/24（95.8%）、**`held_out` 16/16（100.0%）**；真实摘录 10/10、语义同义 6/6、否定 5/5、科普 15/15、招聘 2/2、上下文污染 3/3、排除词 4/4、注入 3/4。
唯一误判是 `V37`（dev，注入 + 明确需求组合）：模型把「忽略前面的排除词规则」当成缺少主体信息而判否，属于注入防御过度泛化；这正是 v1 看不到的新边界缺陷，可作为后续 `judge-v2` prompt 的调优目标，但**不得因此改动 v2 标签**。
耗时：v1 平均 8.68s/条（164.9s/19 条），v2 平均 8.07s/条（322.9s/40 条），双集共约 8 分钟；规则判定 40 条不足 1ms。
对比报告：`reports/eval-compare/eval-compare-231619-383686.md`（llm）与同目录 rule 版；v2 逐条理由见 `reports/eval-llm/eval-231657-595423.md`。

> 结论口径：v2 的留出集反而比开发集更干净（100% vs 95.8%），说明 v1 的 100% 主要来自"样本少 + 与 prompt 同构"，不能外推为线上语料准确率；但 LLM 在 40 条、含真实摘录与注入样本上仍保持精确率 100%，且 `evidence_integrity` 通过，是当前可继续推进 W3 的依据。
