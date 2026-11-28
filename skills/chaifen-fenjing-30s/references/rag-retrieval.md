# 拆分分镜30秒：RAG 补充检索

技术技能 ID 固定为 `chaifen-fenjing-30s`。先完整读取本技能正文及本轮适用硬规则，完整阅读、版本复用与岗位派工统一遵循[两轮交付的共享规范](<C:/Users/Administrator/.codex/skills/universal-storyboard-breakdown/references/two-round-delivery.md#完整阅读版本复用与最小任务包>)。RAG 用于补充资料和定位，不替代剧本/台词原文、首读台账、实际站位图或独立语义审核。

本机只读查询入口：

```powershell
& 'E:/Wl rag/project/rag/skill_rag.cmd' query --skill chaifen-fenjing-30s --intent rules --json '原文台词与空间动作连续性'
```

一次查询聚焦当前缺口，默认 `-k 5`；必要时显式指定更小范围。按实际问题替换查询词与 `--intent`：

| intent | 用途与来源边界 |
|---|---|
| `rules` | 本技能独立规则库中的补充定位；命中片段不能代替完整适用硬规则与交付模板。 |
| `cases` | 复用允许的 `universal-storyboard-breakdown` 剧情经验；核对实际来源，不把其他技能模板或案例当本技能法定标准。 |
| `photography` | 摄影与 lighting 专用资料；补充机位、镜头和光色，不改变原生剧情、时长或空间事实。 |
| `wiki` | 知识库二手资料；用于线索定位，关键结论回到原始出处核实。 |

读取结果时记录实际来源路径、内容版本/定位及适用范围；涉及必要依据则打开所指原文核对。当前上下文已加载且版本相同的资料直接复用，不为每组、每镜重复检索。空结果不代表规则不存在；源文件变化、索引过期、证据不全或结论冲突时回读真实源并向主 agent 记录影响范围。检索不替代逐字回拼、时长/语速核算、双轨复核或当前项目写前写后准入。
