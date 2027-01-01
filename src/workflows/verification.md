# Verification 企业核验工作流（#9，P3 启用）

按需核验企业潜客的主体、经营状态或合作风险。独立可选工具，`tyc-cli` 默认不装、不随其他能力启用；默认 `fake` 适配器零外部动作，`cli` 适配器需显式选择。

## 应该

- ✅ 顺序固定：`verify.quote` →（未安装时展示额度与计费）→ 取得明确同意 `verify.install` → 按需 `verify.login` → `verify.query` → `verify.status` 只读。
- ✅ 先检查本机 `command -v tyc`；**已安装直接复用**现有 CLI 与登录配置，跳过额度、计费与安装问询。
- ✅ 仅未安装时展示官方[免费额度与计费规则](https://www.tianyancha.com/ai/developer-docs#faq-quota)：当前免费日/月额度、不同会员的数据权益、额度用完后等待重置/升级/增购方式；无法读取最新数值时只给链接并说明无法确认，**不编造价格或额度**。展示后再提供[官方 CLI 安装文档](https://www.tianyancha.com/ai/developer-docs#cli)并征求同意。
- ✅ 得到明确同意后才 `npm install -g tyc-cli`；未同意不安装、不用 `npx` 临时下载，核验标为 `unfinished`（`install_declined`），继续任务中不依赖它的部分。**安装同意 ≠ 同意升级会员或购买额度**。
- ✅ 查询返回未登录或认证失效时按需 `tyc login --no-open --no-block`，向用户展示 CLI 返回的授权链接与验证码；网页授权后显式 `verify.login --resume`（`tyc login --resume`）。登录中间状态由 CLI 保存，不手工复制 token、不拼接会话文件、不因认证失败重装 CLI。
- ✅ 输入用已确认企业全称或 18 位统一社会信用代码；保留企业全称、信用代码、来源（天眼查及命令）、查询时间与结果，落 `logs/verification/YYYY-MM-DD.md` 与 `verification_records`。
- ✅ 同 `(company, dimension)` 复用本轮已有结果，不重复消耗查询额度；只查任务需要的维度。

## 不要

- ❌ 不凭品牌名、账号昵称推断法律主体；主体不明标 `subject_unclear` 待核实，`--head` 只限展示行数，不能把截断结果当完整风险清单。
- ❌ 主体不明、无权限、额度不足、无数据、未登录、未安装分别标注为不同 `unfinished_reason`；**不写成「核验通过」**，也不凭风险摘要判定「无风险」。
- ❌ 额度不足或无对应数据权限时如实说明并按官方规则提示处理方式，不自动升级或购买。
- ❌ 核验结果不替代需求证据；企业与账号之间的对应关系需另附证据。
- ❌ 不把原始回包正文写进对话或报告，只留 `raw_ref` 与结构化摘要（§7 上下文预算 / #10）。

## 工具

`verify.quote` / `verify.install` / `verify.login` / `verify.query` / `verify.status`

## 调用

```bash
python -m src.main verify quote
python -m src.main verify install --confirm
python -m src.main verify login
python -m src.main verify login --resume      # 用户网页授权后
python -m src.main verify query --company "某某科技有限公司" --dimension registration --head 80
python -m src.main verify status
python -m src.main verify quote --adapter cli  # 显式启用真实 tyc-cli（默认 fake）
```
