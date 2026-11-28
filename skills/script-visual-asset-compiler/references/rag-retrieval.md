# 资产提取2：RAG 补充检索

技术技能 ID 固定为 `script-visual-asset-compiler`。先完整读取本技能正文及本轮适用硬规则，完整阅读、版本复用与岗位派工统一遵循[两轮交付的共享规范](<C:/Users/Administrator/.codex/skills/universal-storyboard-breakdown/references/two-round-delivery.md#完整阅读版本复用与最小任务包>)。RAG 用于补充资料和定位，不替代剧本原文、首读台账、资产原件或独立语义审核。

本机只读查询入口：

```powershell
& 'E:/Wl rag/project/rag/skill_rag.cmd' query --skill script-visual-asset-compiler --intent rules --json '人物场景道具的连续性与返修来源'
```

一次查询聚焦当前缺口，默认 `-k 5`；必要时显式指定更小范围。按实际问题替换查询词与 `--intent`：

| intent | 用途与来源边界 |
|---|---|
| `rules` | 本技能独立规则库中的补充定位；命中片段不能代替完整适用硬规则。 |
| `cases` | 从允许的剧情/资产经验中寻找相似案例；核对返回来源，不将案例当本剧事实或新增规则。 |
| `photography` | 摄影与 lighting 专用资料；用于镜头、光线和材质表现，不改资产身份或空间事实。 |
| `wiki` | 知识库二手资料；用于线索定位，关键结论回到原始出处核实。 |

读取结果时记录实际来源路径、内容版本/定位及适用范围；涉及必要依据则打开所指原文核对。当前上下文已加载且版本相同的资料直接复用，不为每个资产重复检索。空结果不代表规则不存在；源文件变化、索引过期、证据不全或结论冲突时回读真实源并向主 agent 记录影响范围。检索结果不授予生成、画布写入或外部交接权限。
