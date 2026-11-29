# Codex短剧规则与技能

默认分级流程已更新：**Codex负责制作和返修，Antigravity独立审核站位图与完整视频提示词是否匹配；当前版本真实PASS和适用机器检查通过后，才可写视频节点，随后回读，默认不生成视频。**详见[共享审核规范](skills/universal-storyboard-breakdown/references/antigravity-review.md)、[交接流程图](workflows/antigravity/流程图.md)及[交接清单模板](workflows/antigravity/交接清单_模板.md)。本机完整全局规则按字节保存在[config/codex/AGENTS.md](config/codex/AGENTS.md)；仓库根AGENTS保留原有无关编码原则。

当前项目标准为[《重生》7–18工业级定稿验收标准R5](projects/重生7-18/工业级定稿验收标准.md)。[默认30秒分镜技能](skills/chaifen-fenjing-30s/SKILL.md)、[两轮交付流程](skills/universal-storyboard-breakdown/references/two-round-delivery.md)与[资产提取2](skills/script-visual-asset-compiler/SKILL.md)沿用已确认模板。

本次优化：分阶段逐镜事实、全部字段核对、逐人图审覆盖、独立复核、依赖版本失效与写前证据检查。[写前检查用法](skills/universal-storyboard-breakdown/references/industrial-admission.md)；[站位图工具与复用规则](tools/standing-maps/references/blocking-map-prompts.md)。实际场景模式须显式使用已登记机位，保留旧任务默认兼容。

本地写前检查核版本、记录覆盖和候选一致性，不自动判断图文语义，未接管LibTV全部MCP/CLI写入权限，不能称平台全局门禁已部署。具体剧本、分镜、图像与视频不因规则同步自动验收或生成。

仓库原文与本机来源按字节核对；Windows绝对链接属于本机工作环境，仓库阅读按上方相对入口。R4及更早标准保留历史备查。同步清单见[sync-manifest.json](sync-manifest.json)；Obsidian原文由本机后台worker同步，GitHub按明确同步请求发布。



## 默认流程与部署文件

全部新短剧项目默认采用 [Codex按组后台制作与Ant审核](skills/universal-storyboard-breakdown/references/codex-background-pipeline.md)：Codex制作/返修，程序执行固定校验与等待，当前版本真实Ant PASS及生产门禁通过后才写回并逐项回读，默认不生成视频。新项目先登记真实原文、资产、状态和受审适配器，不套用示例项目配置。

- [部署代码与使用说明](tools/codex-group-pipeline/README.md)
- [新项目模板](tools/codex-group-pipeline/templates/project.example.json)
- [公开代码压缩包](tools/codex-group-pipeline/codex-group-pipeline.zip)

D盘为本机实际运行位置；此仓库及Obsidian为同步副本。受控写入门禁已接入指定流程，其他MCP/CLI直接写路径未全局隔离。token降耗比例仍待同规模生产验证。

