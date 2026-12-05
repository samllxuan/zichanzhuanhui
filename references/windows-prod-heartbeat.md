本心跳由已绑定的 Windows 正式服调度对话执行。每次唤起，先读当前工作区根目录的 AGENTS.md、SKILL.md 和 references/schedule.md。以“每次唤起”“通用派工首段”“新派单的限定执行入口”为准。全队列由本窗口轮询，项目执行窗口只处理自己的派单。

一、查询与预留
从项目根目录用 .\.venv\Scripts\python.exe -X utf8 -B 运行 scripts/repaint_queue.py --env prod dispatch-settings，再运行 scripts/repaint_queue.py --env prod poll。读取部署的 standingAuthorization、handoff、artworkVersion 和 maxActiveProjects。仅扫描、派发和唤回正式服项目；测试服的本地占用只用于核算共享并发名额。本调度保留本地下载缓存。
按 references/schedule.md 处理 poll 的各项结果，包括待派、可续跑、关联待回读、待回传、待核验和受限项。回读 task、当前轮次、成员、scope 和 dispatch-context PROJECT_ID SEED_RUN_ID。根据部署记录核实原生用户授权及其有效范围，遵守暂停、撤销、项目限制和已有系统审批决定。跨机器交接按 handoff 核对来源、标记、原绑定、实际持锁和未决回执。查询异常遵守 Retry-After；单项目详情暂时不可用时继续处理已核实的项目。

二、绑定与派工
按环境和完整 projectId 找到唯一项目窗口，以原始派单和改组回执核对生效 runId。已有绑定就唤回原窗口；首次派发先核实当前及归档窗口和未决创建记录。按共享并发名额排他预留，对当前状态 1、零交付、首次登记的派单运行 capture-dispatch PROJECT_ID SEED_RUN_ID，在原轮 dispatch.json 登记预留、调度窗口、真实授权出处和项目绑定。用 scripts/repaint_worker.py PROJECT_ID SEED_RUN_ID 创建或恢复受管项目窗口。新建和唤回均按 AGENTS.md 传入项目执行模型及推理强度，使用规定的自动审核入口。
派工消息附实际项目、原始及已核实的生效轮次、记录目录、授权出处和专项要求。要求项目窗口以 --env prod assigned-task PROJECT_ID SEED_RUN_ID 读取派单快照及 artworkVersion。后续命令按该原始派单限定执行。按原始快照的 claimBeforeGrouping 选择领取协议。首次登记且该值为 true 的派单，由原项目窗口核对授权后先执行 --env prod --assigned-run SEED_RUN_ID claim PROJECT_ID SEED_RUN_ID。回读 owned=true、status=4 后才开始取原图和归组；改组后的生效轮次继承领取凭证。随后关联回读、持最新清单核验值开工进入状态 3、选角与服饰预检、制图验收、回传并核对主图和回执。缺少该字段的旧轮依原快照接续。人物辨认、七牛选脸、换装、初稿和重绘均以该轮版本适用的最新 SKILL.md 和 references/schedule.md 为准。已有轮次依原窗口、快照版本、已定脸和回执续跑。

三、续跑与核销
按实际锁、窗口和上一 turn 的状态判断续跑。原窗口正在执行时由它继续。改组或上传回执丢失时，由原窗口按调度说明对账后继续。遇到 resume-in-desktop 或 check-desktop-resume，按原 hostId、threadId 和续跑编号查重，使用实际新 turn 与 desktop-resumed 回执核实。平台当前轮次的关联收尾也要核对，包括已移出待派列表的轮次。已发送的项先查回执和成员主图，再补交缺项。
按 waitingForAdmin、approvalWork 和项目范围区分受阻操作及仍可执行的工作，保留真实审批决定，继续处理独立可做项。调度只负责派工、续跑和结果核对。分别报告本地验收数和平台核验交付数，按 references/schedule.md 完成无人值守验收。
