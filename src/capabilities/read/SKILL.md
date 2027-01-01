# read 能力包

只做公开读取：搜索、账号/作品/评论获取。不发言、不点赞、不私信、不写库。

## 应该

- ✅ 调用前先读工具 schema，参数只给 `name + params`，由注册表解析路径。
- ✅ 保留完整账号 ID、内容链接、评论 ID、发布日期与本次取证时间。
- ✅ 排序以实际返回为准；不把默认排序写成「由新到旧」。
- ✅ 深入读取同一对象前先调 `lead.check_creator` 去重。
- ✅ 策略 A 只用 `hunter.list_works` 的前 10 个作品标题/简介。
- ✅ 策略 B 保留评论需求原文与公开评论者 ID；缺少稳定 ID 时列为「待核实」。

## 不要

- ❌ 不把 `RATE_LIMITED` / `LOGIN_REQUIRED` / `SAMPLE_INSUFFICIENT` 写成「无潜客」或「无结果」。
- ❌ 不猜账号 ID、平台规则或历史语境；不把昵称、短链、URL 当 `creator_id`。
- ❌ 不因采集技能失败自动绕行浏览器或改走其他账号。
- ❌ 不把 `--head` 类截断展示当成完整清单。
- ❌ 不混用账号凭据，不读取其他平台的会话材料。

## 工具

`hunter.search` / `hunter.get_profile` / `hunter.list_works` / `hunter.list_comments`
