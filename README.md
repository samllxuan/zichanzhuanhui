# 剧集资产自动转绘 · 接手指南

这个仓库包含 Codex 转绘 Skill、平台队列客户端和资产审核站。调度对话发现派单，一个项目固定由一个执行对话负责归组、出图、验收和回传。平台按交付项计数，同组多个资产只上传一张图。

## 正式窗口接手测试分支

收到 `codex/test-costume-category` 的交接消息后，可以在正式机上用本机 Git SSH 身份取回分支，直接阅读该版本。下面的命令保留当前检出分支和工作文件。

```powershell
git status --short --branch
git fetch git@github.com:samllxuan/zichanzhuanhui.git refs/heads/codex/test-costume-category
git rev-parse FETCH_HEAD
git show FETCH_HEAD:AGENTS.md
git show FETCH_HEAD:SKILL.md
git show FETCH_HEAD:references/schedule.md
```

1. 将 `FETCH_HEAD` 与交接消息里的完整提交号比对。Git 提供代码、Skill 和调度说明。实际心跳绑定的对话、工作目录、启停状态和凭据由各机保存。正式调度和新建专窗都应从各自的实际工作目录核对 Git 根目录、提交号和本地改动；已有项目按原窗口、原派单、定脸和回执续跑。
2. 正式服已采用制作流程版本 2 的派单，以原始派单快照中的 `artworkVersion` 为准。主角和高频角色按项目定脸与选角记录处理，七牛使用正式机私有的 `runs/七牛素材库配置.env`。服饰预检由执行窗口结合原帧、文字与剧情完成，初稿和重绘均要核对。具体命令见[生成前服饰检查](references/schedule.md#生成前服饰检查)和[素材库选角](references/schedule.md#素材库选角)。
3. 正式服新剧由用户在 14000 的平台页面发起一次派单。调度配置 `runs/.dispatch/scheduler.json` 中的 `artworkVersion=2`、`claimBeforeGrouping=true` 和 `lookReviewVersion=2` 在首次登记时写入派单快照。执行窗口领取、归组并回读关联后，与测试服共用服饰品类、配色及群像人数验收。新项目以 `palettePolicy=redesign` 选新配色，剧情必留色和识别纹样按衣件保留。已登记的派单按原快照续跑。

另一台机器接手同一套规则时，用 `--env prod dispatch-settings` 核对上述版本与领取开关，以及 `groupMarketReview`、`individualMarketReview` 和 `readableTextReview`。当前正式部署的三个开关均为 `true`。它们分别启用群像目标市场造型、单人角色目标市场造型和道具／场景的目标语言验收。领取、改组和断线后都按原派单快照续跑。当前部署的五分钟调度提示可在[正式服心跳全文](references/windows-prod-heartbeat.md)查看。

## 新机器的第一次检查

1. 从仓库根目录打开 Codex。先读 [项目约定](AGENTS.md)、[出图与验收标准](SKILL.md) 和 [调度与续跑](references/schedule.md)。以下命令在仓库根目录运行，示例使用 Windows PowerShell。
2. 准备 Python 3.12 或 3.13。查询队列需要 `requests`。下面安装审核站和回归测试使用的依赖，以及正脸比对用的 OpenCV 和 NumPy。执行出图的 Codex 对话还需要可用的图像生成工具。用原视频查证时需能运行 `ffmpeg` 和 `ffprobe`。人脸检测模型的下载位置和本地路径见调度文档。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -X utf8 -m pip install -r review_web/requirements.txt opencv-python numpy
.\.venv\Scripts\python.exe -X utf8 -B -m unittest discover -s tests
```

3. 通过部署负责人取得对应环境的 Key，将配置放在本机仓库根目录。测试用 `.env.test`，正式用 `.env`。两个文件的字段相同，地址和 Key 分别填写。以下是测试配置示例。

```dotenv
REPAINT_API_BASE_URL=https://local.zhihuixing.cc:14553/api/open/v1
REPAINT_API_KEY=<该环境的平台转绘Key>
```

4. 先只读查询测试队列。返回 JSON 就可以核对待领取项目和本机可续跑轮次。macOS 和 Linux 使用 `.venv/bin/python` 替换下列命令中的 Python 路径。

```powershell
.\.venv\Scripts\python.exe -X utf8 scripts\repaint_queue.py --env test poll
```

部署参数见 [repaint-settings.ini](scripts/repaint-settings.ini)。测试环境可在取得对应 Key 后按上面的命令验证。审核站使用 SQLite，前台、后台、首次设置码、图片直连和部署步骤见[审核站 README](review_web/README.md)。

## 在另一台机器启用正式服调度

1. 在已登录的 Codex 桌面端打开这个仓库。Windows 执行入口使用本机 Codex 的 `app-server` 和图像生成工具。安装完依赖后，下面三条命令可在配置平台 Key 前运行，检查 CLI、派工入口和本地调度设置。

```powershell
codex --version
.\.venv\Scripts\python.exe -X utf8 -B scripts\repaint_worker.py --help
.\.venv\Scripts\python.exe -X utf8 -B scripts\repaint_queue.py --env prod dispatch-settings
```

2. 通过私有渠道配置正式服 `.env`，接口地址取自部署参数的 `prod.assigned_api_base`。正式调度使用 `runs/.dispatch/scheduler.json`，其中 `environment` 为 `prod`。`standingAuthorization` 内的 `authorizationThreadId`、`authorizationTurnId`、`authorizationUserItemId` 分别定位本部署可读取的真实用户授权；原话引用前文提议时再填 `authorizationProposalTurnId`。接手同一部署时一并核对适用的项目限制。首次克隆看到 `standingAuthorization: null` 表示本机尚未登记授权出处。
3. 每个环境由一个调度对话负责全队列。当前 Windows 正式服部署每五分钟检查一次。迁移执行机时先完成下方的在途交接、停用来源机器的同环境心跳，再将[正式服心跳提示](references/schedule.md#调度器可用的任务内容)绑定到目标机器的调度对话。模型与推理强度见 [AGENTS.md](AGENTS.md)。按项目 ID 和轮次核对原对话绑定；桌面端持有原对话时按调度说明接续。新增机器用于开发或审核站时，只启动对应组件即可。

## 按平台状态接续

| 平台状态 | 接手人或项目执行对话该做什么 |
| --- | --- |
| 0 · 尚无轮次 | 收到明确的项目转绘需求后，运行 `begin-preparation PROJECT_ID`。看原图、核对剧情、完成本地分组。用 `prepare-links PROJECT_ID PLAN.json --repaint` 写回并回读。启用自动派单的部署会核对预览并创建轮次。 |
| 1 · 待领取 | 14553 和 14000 的领取型新派单由项目专窗运行 `claim PROJECT_ID SEED_RUN_ID`。正式服使用 `--env prod --assigned-run SEED_RUN_ID` 前缀，依原始快照的 `claimBeforeGrouping` 选择协议。应答丢失时原窗口用同一命令恢复。 |
| 4 · 已领取 | `claim-status PROJECT_ID RUN_ID` 确认本机 `owned=true` 后，从本轮清单和原图归组，用 `prepare-links PROJECT_ID PLAN.json --repaint` 写回关联。逐批回读代表和成员，再用生效轮次开工。 |
| 3 · 进行中 | 先核对本机的派单归属、执行范围和实际持锁进程。由已绑定的专窗保持 `start PROJECT_ID RUN_ID` 会话，执行 `resume-uploads PROJECT_ID RUN_ID` 核对未决上传，按组继续出图和验收。 |
| 2 · 已交付 | 用 `verify-uploads PROJECT_ID RUN_ID` 检查回执和生效主图。另做跨集角色验收。已结轮项目需要更换主图时，先核对授权范围，再使用平台的结轮修图快照。 |

表中子命令均接在 `scripts/repaint_queue.py --env test` 之后。平台上的项目 ID 标识整部剧；有效的轮次 ID 用于开工和交付。改组可能替换轮次，继续使用同一个项目专窗。接口字段、快照和错误处理见 [平台接口与交付](references/platform.md)。

## 接管在途项目

代码可以从 Git 获取。交接双方还需通过项目的私有交接渠道移交运行记录和素材。测试目录为 `runs-test/PROJECT_ID/`，正式目录为 `runs/PROJECT_ID/`。

| 要确认的事 | 去哪里查 |
| --- | --- |
| 谁在执行、能处理哪些资产 | `auto/RUN_ID/dispatch.json` 的宿主与对话，适用的 `scope.json`，源机器的实际持锁进程。先让原进程保存进度并释放自己的锁，再由接手方恢复。 |
| 分组做到哪一批、有效轮次是什么 | `pre-dispatch/plan.json`、`latest.json` 和使用待接单改组时的 `pending-links.json`，再与平台项目详情逐项对照。 |
| 人物定脸和成图能否复用 | `pre-dispatch/artwork/` 中的人物表、正脸参考、取材记录及验收图。按项目、成员和版本匹配。 |
| 哪些图已真正交付 | `auto/RUN_ID/` 下的 `upload-pending/`、`upload-acks/`、`upload-verified/` 和 `upload-verification.json`。未收到上传回执时先对账，再决定是否重传。 |

**跨集验收还要看派单外的已有主图。** 从全剧角色列表按别名和原帧确认同一人物，比较平台当前主图与本次已验收的新正脸。把发现的冲突记到具体集数、资产和版本。轮次外如需换图，核准受影响的整组成员后再修正。最终分别记录本轮回执核验和跨集画面核验结果。

审核站的部署、持久数据和独立回归方法见 [审核站 README](review_web/README.md)。
