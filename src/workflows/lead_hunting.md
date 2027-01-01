# Lead Hunting 工作流（P1）

从公开账号和评论证据筛选潜在客户，交付可追溯线索与判定理由。仅交付线索，不代表已授权发送。

## 编排顺序

1. 确定范围：策略（A / B / AB）、平台与关键词、匹配与排除标准、最大探索量、报告形式。
2. 采集候选并写 `collection_runs`；保留完整标识、链接、发布日期与本次取证时间。
3. 逐对象 `lead.check_creator` 去重，已记录对象不重复探索。
4. 策略 A：公开简介 + 最多前 10 个作品的标题/简介，判断定位、业务、需求与合作适配度；排除同行。
5. 策略 B：按约定数量读评论，提取需求原文、公开评论者 ID/昵称、时间与来源；只有明确需求证据才列为潜客。
6. `lead.record_creator` 写入，notes 记录来源、需求证据与判定理由。
7. `report.write` 落盘 `reports/YYYY-MM-DD/` 的 Markdown + JSON 双份。

## 应该

- ✅ 报告必列探索量 / 匹配量 / 跳过量 / 不可核实量；两策略分别统计，同时使用时明确各自样本。
- ✅ 每条线索给出目标 ID 与主页、需求原文及来源、判定理由、信息缺口、建议话题。
- ✅ `evidence` 只摘录原文或公开简介，模型可摘录不可创作。
- ✅ 采集状态（`rate_limited` / `blocked` / `insufficient_sample`）单列，并写入 `collection_runs`。
- ✅ 取得真实主页 URL 后再写库；策略 B 的评论不含主页，须另行取得。

## 不要

- ❌ 不把限频、不可访问、采样不足写成线索结论。
- ❌ 缺少稳定 ID 时不写库、不猜测账号，保留在本轮「待核实」。
- ❌ 不把原帖当成主页 URL，不把昵称或短链当成 `creator_id`。
- ❌ 不因个别评论推断整体市场；不把 `--head` 类截断展示当完整清单。
- ❌ 本流程不发送消息、不写已联络状态；联络按 P2 的 `interaction` 执行。

## 调用

```bash
python -m src.main discover --strategy A --keyword 品牌设计
python -m src.main discover --strategy B --post-url https://fake.example.com/p/7001
python -m src.main discover --strategy AB --report-dir /tmp/reports
```
