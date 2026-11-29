# Codex 按组后台调度

本目录将程序等待与模型制作分开。现有 Antigravity 监听器仍只审核、保存回执；新增 Codex 调度器负责已授权组的机械检查、送审、等待、工业准入、受控写入及实际回读。视频生成始终关闭。

## 已部署的默认执行方式

1. Codex 首次完整读剧本、适用硬规则和原件，维护真实阅读记录及剧情/空间/持物/首末态台账。同版本可按既有规则复用；不能用 hash 代替首次阅读。
2. 制作岗位按组交接最小完整任务包。新制作或返修用新的 Codex CLI 会话；不恢复旧长会话，不重复发送聊天历史，不降低用户选择的模型或推理档。
3. 人工批准的费用范围、确定资产和实际图审保持原要求。图错时独立重出；程序不自动花费生图、音频或视频积分。
4. 已授权组完成资料准备后，Codex 建立任务清单并 `enqueue`，后续固定步骤交给后台程序。只轮询状态和等待 Ant 时不调用 Codex。
5. 当前版本真实 Ant PASS、三个适用校验、工业包和写前门禁都通过后，才由现有受控 writer 写正文；它在 edit 前再次调用真实门禁，写后核对全文、原生 @、引用顺序、参数、位置和实际资源。
6. FAIL/缺证形成 `NEEDS_REPAIR`，Codex 依据实际问题制作新版本和新任务；不循环重审同一失败版本，不通过不写。需要新增媒体费用时仍遵守明确预算。

这替换 Codex 用长会话反复轮询和手工执行固定命令的执行方式，不替换任何语义验收标准。本流程现为所有新短剧项目的默认执行方式，详见 [默认流程](DEFAULT_WORKFLOW.md)。当前已登记 `yunsi-episode1`；新项目由Codex完成真实熟读、项目授权及受审适配器登记后执行同一链路，不能直接复用示例项目的硬编码目标或台账。

## 常用命令

```powershell
& 'D:\cd with ant\pipeline\manage_pipeline.ps1' -Action Status
& 'D:\cd with ant\pipeline\manage_pipeline.ps1' -Action Preflight
& 'D:\cd with ant\pipeline\manage_pipeline.ps1' -Action Start
& 'D:\cd with ant\pipeline\manage_pipeline.ps1' -Action Stop
& 'D:\cd with ant\pipeline\manage_pipeline.ps1' -Action Disable
```

`Install` 创建当前用户隐藏自启并启动；`Disable` 取消自启并请求停止。停止请求不强杀正在提交的平台动作，当前阶段结束后退出。实际运行看 `Status` 的 `running`、心跳与分组阶段；空队列只表示待机，不代表审核通过。

任务入队由 Codex 执行：

```powershell
& 'E:\Wl rag\project\.venv-bge\Scripts\python.exe' -X utf8 -B `
  'D:\cd with ant\pipeline\controller.py' --config 'D:\cd with ant\pipeline\config.json' `
  enqueue --job '<本组实际任务清单绝对路径>'
```

不要把示例任务反复入队；jobId 唯一且不可变。当前已完成项目无需再次制作或生成视频。

## 两种任务入口

- **prepared**：`requestPath` 指向已准备好的真实就绪包。复制该包的原版本并校验后，程序接管送审至写回。部署集成测试使用原G3包和原updateId，不能称为重新审图。
- **author**：`authorTask` 指向独立制作任务，包含完整适用规则、必要原文/图片与前后状态、带版本的首读证明和输出schema。Worker只返回本地结构化草稿，不可调用工具或操作平台。当前第1集适配器要求完整 `storyboard` 文本和 `shots` 对象，运行现有校验和打包器；目标不为空、资料不足或范围不符时阻断，不能借此覆盖旧片。

制作任务契约见 `codex_worker.py`，已注册项目与路径见 `projects/yunsi-episode1.json`。跨组依赖必须列入清单；新作者任务也必须带 `requestId`、当前 `revision` 和已授权 `target`。该第1集现有打包器的四组校验范围保持原样，不能为缩短上下文省略它需要的完整源稿。

## 失败、恢复和冻结

- 状态保存在 `.state/jobs`，原始运行证据在 `.state/runs`，短事件在 `.state/events.jsonl`。AUTHOR正文独立保存，后续状态只携带路径/hash/usage。
- 工具、项目配置、源资料、请求或候选变版会阻断；旧通过标签不能沿用。
- 阶段先记 `inFlight` 再执行。进程中断或写入结果未知时标 `BLOCKED`，必须对账，不自动重试写入。新任务也不能占用结果未知的同一目标。
- 对账使用显式 `reconcile --job-id <原任务> --evidence <实际证据清单>`；只能解除已证明未派发新写入的目标占用，原任务仍保留BLOCKED及原错误，不伪造通过、不自动续跑。
- 目标实际正文、原生 @、有序引用和参数已与当前获审候选完全相同时，执行 `already-applied-noop`，不再edit，随后仍回读实际素材和位置。用户已经生成的视频原样保留；这不等于部署程序生成过视频。
- WAIT每30秒实际检查回执；间隔只由Python维持心跳，不调用模型，也不反复hash大文件。新独立任务可以继续推进。
- 当前 `toolchain-lock-20261129-r3.json` 冻结显式代码、配置和工具，r1保留作部署历史。备份不包含登录凭据、签名密钥。升级后先验证、再创建新冻结版本；不自动接纳工具漂移。
- 停止并确认无在途动作后，可用 `manage_pipeline.ps1 -Action Rollback` 恢复该冻结清单中的文件；不是撤销画布历史的命令，也不保证全批文件事务回滚。使用规范完整路径，不混用Windows短文件名。

受控入口不隔离其他MCP/CLI的直接写权限，也不能防御有权修改本机代码和冻结清单的人。部署验证不代表尚未生成的成片一定无穿帮。

## token记录与验收边界

每次独立制作保存原始JSONL、实际usage、会话ID、输入与输出hash；等待与CLI步骤由程序执行，模型调用为零。实际节省比例须在相同任务、同样返修范围与同样验收标准下比较，缓存输入token不直接等于账单金额。

部署报告区分：代码测试、独立CLI冒烟、真实旧回执/同版本门禁复用、幂等写回和实际回读。没有新Ant请求时不得写“本轮重新外审通过”。

## 新项目登记

复制 `templates/project.example.json` 后填写真实项目与证据，显式指定本项目受审 `adapterPath`。停止调度器并确认无在途/未知写入后，用 `register_project.py --config <实际配置> --project <实际项目JSON>` 登记；程序验证真实文件hash、增加冻结适配器及项目配置，默认不排队、不创建节点、不生成媒体。全部项目输入和上游状态必须写入分组任务依赖；按本平台适配器完成预检与真实图文审核后才能写回。占位模板不能直接登记。
