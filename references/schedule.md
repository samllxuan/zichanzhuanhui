# 定时扫描与续跑

定时任务负责唤起 Codex；每次唤起执行一次下列流程。首次启用按用户要求立即执行一次，之后按调度器保存的周期运行。已有定时任务时复用其工作区、周期、状态及项目范围限制。手动调用 skill 只执行本次请求。迁移到新工作区时，由获授权的调度器创建或绑定定时任务，并指向新工作区的 skill。

## 准备运行环境

解包后将整个 skill 目录保存在工作区的 skills/ 下。队列脚本用自身所在 scripts 目录的上一级定位 .env 和 runs，正脸脚本同样从上一级定位 models。当前转绘工作区已具备工作区级 scripts；在新的专用工作区，将包内 scripts/ 下的 Python 文件放入工作区根目录的 scripts/ 后，从根目录运行下列命令。各次扫描与手动工作使用同一工作区，才能共享锁、输入快照和上传回执。

队列使用 Python 3 和 requests，支持 Windows、macOS 和 Linux。在 Windows 的 Codex 桌面应用打开项目文件夹，使用项目虚拟环境的 `.venv\Scripts\python.exe -X utf8` 执行下文的 Python 命令。工作区根目录的 `.env` 保存正式服地址和 Key，`.env.test` 保存测试服地址和 Key。每套文件都配置 `REPAINT_API_BASE_URL`（HTTPS，含 `/api/open/v1`）和 `REPAINT_API_KEY`，凭据文件仅限当前用户读写。

| 环境 | 只读扫描命令 | 轮次快照、回执和续跑记录 |
| --- | --- | --- |
| 正式服（默认） | `python3 scripts/repaint_queue.py poll` | `runs/` |
| 测试服 | `python3 scripts/repaint_queue.py --env test poll` | `runs-test/` |

`--env` 放在子命令前，同样适用于 `task`、`assets`、`start` 和 `deliver`。测试模式从 `.env.test` 同时读取地址与 Key。正式模式沿用原有进程环境变量覆盖配置的行为。

生成阶段需要当前执行环境具有图像生成工具。正脸总览使用 OpenCV（含 FaceDetectorYN）与 NumPy，在工作区 models/yunet.onnx 放置 YuNet 模型。可使用项目已有虚拟环境，或取得[OpenCV Zoo 的 YuNet 模型](https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx)。

## 每次唤起

Windows 正式服创建项目执行对话及向已有执行对话发起续跑时，在创建或唤回工具参数中明确设置 `model="gpt-6.2-astra"` 和 `thinking="high"`。每个项目沿用已绑定的执行对话。调度对话沿用其 Astra / xhigh 设置。

调度对话负责以下第 1、2 步。每个环境以完整 `projectId` 绑定一个项目执行对话，同一项目的新轮次继续使用这个对话，轮次文件仍按 `runId` 分开。开工、出图和回传由该项目执行对话完成。

1. 运行 `python3 scripts/repaint_queue.py poll`，分页扫描项目列表。pending 是待开工项目，resume 是平台处于处理中且本机留有同轮 started 标记的项目。两者都为空就结束本次扫描。
2. 对待处理项目运行 `python3 scripts/repaint_queue.py task PROJECT_ID` 取得平台 runId。在开工前读取该轮已存在的 `runs/PROJECT_ID/auto/RUN_ID/scope.json`，核对 runId，应用 hold、allowedTypes、excludedAssetIds 及该部署的用户限制。hold 为 true 则跳过并继续扫描其他项目。

   从当前环境该项目本轮及历轮的 `dispatch.json` 读取已登记的 `hostId` 和 `threadId`。原对话仍在执行时继续由它处理。原对话空闲且有可续跑项时，调度器唤回原对话，并附完整项目 ID 和轮次 ID。等待用户输入的项目保留等待状态。首次派发时先排他预留并核对已存在的项目对话；创建成功后将绑定记入派单。已预留且创建结果不明时，先对账。

   开工和回传会校验 Codex 提供的 `CODEX_THREAD_ID` 与派单归属。出现 `wrong-thread` 或 `thread-assigned-elsewhere` 时，把工作路由回已登记的项目对话。`already-running` 单独表示该轮有进程持锁；先核对实际持锁会话和已落盘的进度，再判定谁在执行。旧调度会话仍持锁时，由它保存已完成的工作并释放自己的会话，原项目对话随后续跑。
3. 在交互终端运行 `python3 scripts/repaint_queue.py start PROJECT_ID RUN_ID`。收到 working 为 true 后保持此会话，另开命令执行后续步骤。开工脚本先持有项目轮次文件锁和共享并发名额，核对当前轮次并 PATCH 到状态 3。共享工作区的项目并发上限由 `scripts/repaint_queue.py` 的 `MAX_ACTIVE_PROJECTS` 控制，当前为 5。首次派单和唤回原项目均计入这 5 个名额，已派发且正在启动的项目也占名额。降额前仍在运行的项目占用名额直到释放。已在运行、由其他客户端开工、轮次已变或名额已满时按返回原因跳过。本机锁的作用范围是共享该锁目录的进程；跨机器互斥取决于平台开工接口的原子认领能力。
4. 平台派单从项目详情的 `repaintTask.items` 取材。运行 `python3 scripts/repaint_queue.py task-inputs PROJECT_ID RUN_ID`，仅处理 `done === false` 的项，按本轮范围过滤，保存每个代表项的 `assetId`、联动成员及输入快照，单独下载同一项的 `inputUrl`，下载请求不带平台 Key。续跑时核对轮次、已交付项和本地原片。只有独立手动全剧盘点使用 `assets --repaint-inputs`。
5. 执行主 skill 的「出图前先看原图和文字」与「上传前快检与重绘」。每项先打开派单原图并阅读简介。图文冲突或定位困难时运行 `python3 -B scripts/repaint_queue.py review-video PROJECT_ID RUN_ID ASSET_ID`。先看 `refTime` 前后镜头，确有需要再用 `--whole-episode`。看过可用镜头仍完全认不准角色时，按文字原创新配角。已知同一人物换装则沿用已验收的新脸。续跑时，若此前仅因无法辨认而暂缓，复用已有查证记录，直接执行此规则并继续验收、回传。沿用本轮范围限制和已用重绘次数。
6. 正脸总览命令示例为 `.venv/bin/python scripts/cast_portraits.py 正脸总览.jpg C01.png C02.png C03.png`，参数传入该项目全部人形角色组的真实路径。按[平台接口与交付](platform.md)核对当前主图和联动范围后，对同轮任务成员运行 `python3 scripts/repaint_queue.py deliver PROJECT_ID RUN_ID ASSET_ID FILE.png`，记录回执。将已核验与待处理状态及时保存，最后向持锁会话输入换行以释放名额。
7. 仅在完成、遇到影响交付的错误或需要用户决定时通知。普通空队列或运行中保持安静。一个项目完成后，下一次扫描仍检查其他待转绘项目。

### 调度器可用的任务内容

> 在指定转绘工作区读取 SKILL.md 和 references/schedule.md，扫描一次派单，以本轮 scope.json 和用户指定的限制为准。每个项目固定一个执行对话。把新轮次或续跑任务发送到该项目已登记的对话，由它完成取材、生成、交付与回读，并保存进度、释放锁。调度对话只负责扫描和派发。

安装包提供这段任务内容和执行脚本。实际周期、工作区和启停状态保存在调度器中；凭据、项目例外和过往回执由各部署保管。
