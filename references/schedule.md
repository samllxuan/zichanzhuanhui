# 定时扫描与续跑

定时任务负责唤起 Codex；每次唤起执行一次下列流程。首次启用按用户要求立即执行一次，之后按调度器保存的周期运行。已有定时任务时复用其工作区、周期、状态及项目范围限制。手动调用 skill 只执行本次请求。迁移到新工作区时，由获授权的调度器创建或绑定定时任务，并指向新工作区的 skill。

全队列的周期扫描、并发分配和唤回原窗口由这一个调度窗口负责。项目执行窗口只处理自身派单并回读本轮回执。维护对话修代码和配置，按用户点名的范围做一次性核查。

## 准备运行环境

解包后将整个 skill 目录保存在工作区的 skills/ 下。队列脚本用自身所在 scripts 目录的上一级定位 .env 和 runs，正脸脚本同样从上一级定位 models。当前转绘工作区已具备工作区级 scripts；在新的专用工作区，将包内整个 scripts/ 目录（含 `repaint-settings.ini`）放到工作区根目录后，从根目录运行下列命令。各次扫描与手动工作使用同一工作区，才能共享锁、输入快照和上传回执。

队列使用 Python 3 和 requests，支持 Windows、macOS 和 Linux。在 Windows 的 Codex 桌面应用打开项目文件夹，使用项目虚拟环境的 `.venv\Scripts\python.exe -X utf8` 执行下文的 Python 命令。工作区根目录的 `.env` 保存正式服地址和 Key，`.env.test` 保存测试服地址和 Key。每套文件都配置 `REPAINT_API_BASE_URL`（HTTPS，含 `/api/open/v1`）和 `REPAINT_API_KEY`，凭据文件仅限当前用户读写。

| 环境 | 只读扫描命令 | 轮次快照、回执和续跑记录 |
| --- | --- | --- |
| 正式服（默认） | `python3 scripts/repaint_queue.py poll` | `runs/` |
| 测试服 | `python3 scripts/repaint_queue.py --env test poll` | `runs-test/` |

队列从 `scripts/repaint-settings.ini` 读取部署参数。`worker` 节指定共享并发上限与锁目录，各环境段指定凭据文件、运行目录、操作方标识和自动派单开关。正式服审核回执使用其 `review_receipt_url`。平台 Key 保存在独立的私有凭据文件中。

`--env` 放在子命令前，同样适用于 `task`、`assets`、`start` 和 `deliver`。测试模式从 `.env.test` 同时读取地址与 Key。正式模式沿用原有进程环境变量覆盖配置的行为。

生成阶段需要当前执行环境具有图像生成工具。正脸总览使用 OpenCV（含 FaceDetectorYN）与 NumPy，在工作区 models/yunet.onnx 放置 YuNet 模型。可使用项目已有虚拟环境，或取得[OpenCV Zoo 的 YuNet 模型](https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx)。

## 派单前准备

获得待派单项目 ID 或该项目的准备通知后，由项目执行窗口先盘点资产、看原图和剧情，按能否共用同一张定妆图归组。项目状态 0 时可准备首次派单。上轮状态 2 时可为下一轮准备，方案的 `afterRunId` 填入已结束轮次的实际 ID。状态 1 时清单已经生成。

全剧自动关联从 `begin-preparation PROJECT_ID` 开始。该命令在读取原片前登记本次准备，返回入选资产和跳过原因，并保存本次应覆盖的资产 ID。测试服在子命令前加 `--env test`。测试服状态 0 的项目使用 `prepare-links PROJECT_ID PLAN.json --repaint` 时，执行窗口在关联核验通过后自动获取派单预览，核对平台组号、成员及单项，提交该预览的 token，回读正式清单。返回的 `dispatch.runId` 供本项目持锁开工。仅要求建组时省略 `--repaint`。正式服继续领取平台已发起的派单。

若预览为空或分组有差异，按错误原因核对本项目的派单范围和关联，再由原专窗续跑。网络中断后，测试轮询的 `prepareDispatch` 由原专窗执行 `dispatch-prepared PROJECT_ID`。它从项目详情和已保存的 token 核对创建结果，已存在的轮次须与预览匹配。轮次被撤回或替换后，保留本次记录。将 `prepareInventory`、`prepareLinks`、`prepareDispatch`、`prepareArtwork` 和已派单的 `pending`、`resume` 按项目合并调度；`poll` 只读。

在尚未派单、专窗已登记且方案待编写时，轮询在 `prepareInventory` 返回该项目，由原专窗接续盘点和看图归组。写关联前会复查入选成员及原图版本。取材后发生变化的项目须刷新盘点并复核受影响分组。为拆旧组纳入方案的范围外独立成员无需出图。已经授权出图的组若暂时缺素材，会保留在 `prepareArtwork` 的待核数量中。

### 正式服新派单先领取

14000 和 14553 均提供独占领取接口。正式部署在 `runs/.dispatch/scheduler.json` 设置 `claimBeforeGrouping: true` 后，只在首次 `capture-dispatch` 时写入原始派单快照；字段缺失或为 false 的旧轮保留原协议。调度负责快照、窗口和续跑路由，由绑定的项目窗口执行领取。

读取 `assigned-task` 并核对授权后，先运行 `repaint_queue.py --env prod --assigned-run SEED_RUN_ID claim PROJECT_ID SEED_RUN_ID`。确认 `owned=true` 和状态 4 后取原帧、归组、按原方案写回关联。收到领取应答前断线，在原窗口重放原请求号。改组后的状态 4 使用继承的凭证核对代表及成员，再用实际轮次运行 `start PROJECT_ID EFFECTIVE_RUN_ID --no-deliver`。服务端核对最新 manifestToken 后转为状态 3。后续回传带同轮凭证；凭证不写入派工消息。

### 测试服领取与开工

14553 的状态顺序是 1 待领取、4 已领取、3 转绘中、2 已交付。以下命令均使用 `scripts/repaint_queue.py --env test` 前缀。

1. 调度窗口用 `poll` 只读列出待领取派单，路由到本项目执行窗口。执行窗口先运行 `claim PROJECT_ID SEED_RUN_ID`。平台原子处理多机竞争，本机在发送前保存随机请求号。超时后原窗口用同一命令恢复。只有 `claim-status PROJECT_ID RUN_ID` 返回本机 `owned=true`、状态 4 才继续。
2. 读本轮全部成员、原片和主图，从原始轮次编写方案。执行 `prepare-links PROJECT_ID PLAN.json --repaint`，对照每批预检和提交结果。移出成员时同时传领取凭证和当前轮次，归组刷新清单后，新轮次继承领取凭证。原窗口用返回的生效轮次逐组核对代表、成员、原图及主图版本。
3. 执行 `start PROJECT_ID EFFECTIVE_RUN_ID`。脚本持证回读归属和清单核验值，核对当前清单后携带该值开工。只要求验证到开工时加 `--no-deliver`。以状态 3、对应轮次的开工回执和 `working=true` 为准。开工应答丢失时，原窗口持证回读恢复回执。
4. 领取冲突先查归属。清单冲突先回读项目和成员，保留本轮方案与领取权。后续调度从 `prepareLinks` 接续持证轮次，`resume` 中有 `readyToStart` 表示清单已按本地方案核验。请求号、领取凭证和清单核验值均限本机使用。释放和接管按平台文档由有交接授权的持证方执行。

已领取的轮次若有一批上传遭命令审批拒绝，原窗口用测试环境的 `record-denial PROJECT_ID RUN_ID DECISION.json` 登记。改组换轮且窗口绑定在原始派单时，加全局参数 `--assigned-run SEED_RUN_ID` 定位原绑定。调度在状态 4 继续核对领取归属与清单，按 `approvalWork` 唤回原窗口。开工后，独立图继续使用当前领取凭证和本批正常审批，已拒图按原决定保留。回包丢失时先回读已交回执及关联成员的主图。

采用原开工协议的部署收到状态 1、零交付的新派单时，项目执行对话直接从这一轮的成员和原图开始本地归组。将项目、环境、原始 `runId` 和覆盖本轮成员的 `groups` 一起存入方案，然后执行 `prepare-links PROJECT_ID PLAN.json --repaint`。轮次外成员沿用原关联。命令向建组接口提交本轮 ID，每批最多 50 组，先预检再提交，以回执返回的 ID 处理下一批。全部通过后逐项回读代表、成员和原图及主图版本。按结果的 `dispatch.runId` 开工、出图和回传。同一项目继续使用已绑定的执行对话，窗口中断可使用原方案重试。

如果平台已开工、有交付、轮次被其他操作替换，或改组接口不支持所需的拆分，按实际回执处理冲突。提前派单、出现单成员项或本机尚无归组记录本身都不构成撤单理由。对缺少应交成员的清单保留已做的本地盘点和分组，向用户报告具体差异。

先按主 Skill [复核错并和漏并](../SKILL.md#写回关联前复核分组)，再把确认的成员归属保存到对应环境的 `runs-test/PROJECT_ID/pre-dispatch/plan.json` 或 `runs/PROJECT_ID/pre-dispatch/plan.json`。例如测试服方案为 `{"environment":"test","projectId":"PROJECT_ID","groups":[{"assetIds":["A","B"]},{"assetIds":["C"]}]}`。正式服环境值为 `prod`。单成员组表示该项应独立。拆旧组时，将整个旧组的成员归属一起列清，包括这次无需出图的成员。

同一场景组出现多个不同的已知时段时，先对照各自原帧拆分需要不同照明的状态。若画面中固定灯光、窗外和布景都支持共用一张图，在该组的 `sharedLightingEvidence` 写明观察到的依据，供写回和核验时查看。

测试服执行 `python3 scripts/repaint_queue.py --env test prepare-links PROJECT_ID PLAN.json`，把 `PLAN.json` 换为本次方案的实际路径。正式服省略 `--env test`。命令预检建组方案、提交变更、按需移出独立成员，最后回读成员、组号和主图版本。中断后用相同方案续跑，已符合的组直接回读。轮询的 `prepareLinks` 列出本机已登记、仍待准备的项目及其方案路径，调度窗口将其交给对应项目窗口处理。普通项目列表中的状态 0 本身不表示该项目已要求准备转绘。

一个旧组要拆成多个共图组时，脚本保留旧组里最大的一部分，显式移出转往其他组的成员，再按方案重建这些组。网络中断后重新读取当前成员，只执行尚缺的操作。最终逐项核对平台成员、组号以及原主图版本。

已获转绘授权时，回读返回 `verified: true` 即按组使用已核对的原图、项目和分集资料生成并验收。尚无轮次时，成图保存在项目的 `pre-dispatch/artwork/`，逐组记录平台组号、成员 ID、原图版本、提示词和成图摘要。独立项按自身资产 ID 记录。平台派单可与本地出图并行。回传时才需要有效的 `runId` 和清单代表项；按实际成员和原图版本匹配已验收图片，来源或造型有变化的组重新核对。

下面三步是测试服流程，命令前缀为 `python3 scripts/repaint_queue.py --env test`。正式服按下文「新派单的限定执行入口」和「执行步骤」交付。

1. 项目要求出图时，建组命令使用 `prepare-links PROJECT_ID PLAN.json --repaint` 登记转绘授权。建组核验通过后直接执行 `group-inputs PROJECT_ID`。轮次尚未发起且有未验收组时，`poll` 的 `prepareArtwork` 会提示原项目窗口续跑。仅要求建组时省略 `--repaint`。
   从 `items` 取各组的 `inputId`、成员资料及 `sourceUrls`，使用各成员自己的原图看图设计。已有 `acceptedImage` 的组直接复用；`skipped` 中的组按原因复核。执行 `group-prompt PROJECT_ID INPUT_ID DESIGN.txt` 取得完整提示词，默认合入全组成员资料；已目视确定参考成员时，可用 `--reference-asset` 传入它的实际资产 ID。将提示词交给图像工具，按主 Skill 要求出图并验收。用户暂停项目时，在该项目的 `pre-dispatch/artwork/scope.json` 记录 `projectId` 与 `hold: true`，并停止当前窗口正在派发的图像调用。
2. 项目执行窗口完成目视验收后，运行 `accept-group PROJECT_ID INPUT_ID FILE.png`。人形角色另加 `--face-review REVIEW.json`，文件由执行窗口根据实际比对填写，格式见下文。命令先按摘要保存 PNG 和验收记录。本机已开工且本轮成员、原图与创作资料匹配时，它立即把这一组交给平台派定的代表项，返回的 `delivery.delivered` 含平台回执。
3. 验收图先于派单就绪时，原项目窗口在派单到达后照常运行 `start PROJECT_ID RUN_ID`。开工确认后，命令自动匹配并回传已验收图，平台可以另选组内代表。恢复工作时运行 `resume-uploads`，先核对未决的上传，再扫描尚未回传的验收图。检查 `delivery.skipped` 和 `deferred`，按原因重新核对、重绘或等待退避；继续其他可交的组。单独需要批量重查时可运行 `deliver-groups`。结轮以 `verify-uploads` 回读为准。

### 生成前服饰检查

制作窗口决定重绘已验收的组时，先执行 `redraw-group PROJECT INPUT_ID --reason "实际原因"`。获取新版组提示词也会撤下这组未交付的旧图；查阅设计用 `group-prompt --preview`。下一次验收须提交新版 PNG。已经发送的请求先对账，已交付项按结轮修图处理。首套生成记录与当次人物、原创或库选决定和所选库图绑定，改选后重新出图。已有验收档案仍可追溯。

测试服新准备和新接单使用 `artworkVersion=2`。正式服窗口先在正式制作机的 `runs/七牛素材库配置.env` 配置只读访问并实测列图和取图。部署方准备启用时，在现有 `runs/.dispatch/scheduler.json` 中保留所有调度与授权字段，增加 `"artworkVersion": 2`。默认值为 1。首次 `capture-dispatch` 将版本写入原始派单快照，`assigned-task` 返回本轮版本；后续改组导致的轮次替换、断线及重复登记均沿用它。无版本字段的旧正式派单继续走原流程，旧测试准备沿用原来的选角和出图前检查。每个新轮次先查项目级人物正脸及历史验收，需要时恢复已通过的同一张脸。

版本 2 的人形组按以下顺序执行（正式服命令均带原始派单的 `--assigned-run`）。

1. `group-prompt PROJECT INPUT_ID DESIGN.txt --costume-review COSTUME.json --json` 返回 `prompt` 和本次 `generationId`。每次调用图像工具前重新取号，包括同一设计的重绘。只把 `prompt` 及其中指定的参考图交给图像工具。
2. 保存本次实际输出的 PNG，立即执行 `record-generation PROJECT INPUT_ID GENERATION_ID FILE.png`，登记成图摘要。重复登记同一文件可安全续跑。生成失败或需重画，重新生成提示词；多组并行时按组保留各自的返回值。
3. 执行窗口目视比较已绑定的 PNG 和该次服饰设计，在原有 `--face-review` JSON 中加入同一 `generationId` 和 `costumeObservation`（写出成图在同一景别的实际可见变化；保留原服或按文字原创时按对应依据核对）。验收、归档与回传核对同一成图摘要。正式服照常按代表项和摘要批量回传并执行 `verify-uploads`。场景、道具及非人形组走对应类型的原验收流程。

测试服及正式服版本 2 的人形角色初稿和重绘都在 `group-prompt` 或 `render-prompt` 后加 `--costume-review COSTUME.json`。执行窗口逐组填写，检查失败就修正本组设计再运行，其他组继续。已有平台关联的组用当前 `group-inputs` 的 `inputId` 作 `scopeId`，仅有旧派单取材清单时用当前 `runId`。填写实际查看的成员 `assetId`，使用 `--reference-asset` 或按派单代表项生成时须与其一致。

```json
{
  "projectId": "<当前项目 ID>",
  "scopeId": "<当前取材编号或旧轮次 ID>",
  "assetId": "<参考成员 ID>",
  "source": "frame",
  "frameFile": "<本项目目录内实际看过的原图或视频截图路径>",
  "evidence": "<实际核实的原帧或分集时间、画面位置和穿戴状态>",
  "originalOutfit": "<这一景别实际看得见的原穿搭>",
  "constraints": "<剧情必须保留什么、为什么；无特殊约束也写明>",
  "outfit": "<本次要画的完整穿搭>",
  "axis": "叠穿",
  "before": "单层",
  "after": "内外两层",
  "visibleDifference": "<在同一景别里如何辨认这个结构变化>"
}
```

只选一个足以影响画面的结构维度，`before` 和 `after` 从该维度的[结构选项](../scripts/repaint_costume.py)各取一个不同的值。上例的叠穿仅用于说明格式。原片、剧情和项目目标决定实际改动。原先合格的新造型派生变体时，以对应原帧比较，延续已确定的新主衣件和穿戴逻辑。仅换颜色、纹样、配饰或改动镜头外的部位，先重做设计。

平台明确指定 `costumeLocalization=keep` 时，记录原穿搭、保留依据及成图穿搭即可。原图错位或遮挡时先核对候选帧和邻镜。确认画面后，`frameFile` 用项目目录下的相对路径或该文件的绝对路径，原图按所选成员的平台原图字节核对。选用平台候选帧时额外填写该成员的 candidateFrameId，程序核对候选版本和实际字节。邻镜直接使用本轮 review-video 返回的截图路径，包含该成员、原图来源、集数、取帧时间和截图摘要的取材记录由命令生成。老截图缺取材记录时重新取帧。查过可用素材仍无法确认衣着或平台无原视频时，使用 `source=description`，在 `evidence` 写采用的文字依据，在 `lookupResult` 记查过的镜头及结论，保留 `constraints` 和 `outfit`，省略帧文件、原穿搭和结构对照字段。已定脸的角色仍沿用该脸。执行窗口将设计和核对记录归档，生成完成后照常目视验收。

### 素材库选角

测试服使用 `scripts/repaint_queue.py --env test` 前缀。正式服版本 2 使用 `scripts/repaint_queue.py --env prod --assigned-run SEED_RUN_ID`。对应环境运行目录中的私有文件为 `七牛素材库配置.env`，填写 `QINIU_ACCESS_KEY`、`QINIU_SECRET_KEY`、`QINIU_BUCKET`、`QINIU_PREFIX` 和 `QINIU_DOWNLOAD_DOMAIN`。前缀是相对于空间的对象前缀。使用七牛限制到目标空间的只读凭据，制作机安装 Pillow。保持凭据文件私有。发生超时、429 或 5xx 时客户端退避重试；仍不可用就保留该人物待选，继续其他组。结轮且各项回执与主图一致后，`clean-cache` 可预览候选原图及联系表的清理范围，`--apply` 才删除；已选参考和人物正脸保存在项目内供续跑。

1. 执行窗口在下方的 `faces/cast.json` 记录全剧人形成员到 personId 的映射，并加上 `"castingRoles": {"人物ID":"lead"}`。取值为 `lead`、`recurring`、`minor`。先执行 `cast-inventory PROJECT` 盘点别名合并后的实际出场集数、平台主角标记和未归属成员，补齐归属后可重查。结合剧情及可核实的场次登记高频配角；同人换装和别名指向同一人物。首次定脸的 minor 若实际跨集，默认走 recurring 的素材库入口。专窗复核为短暂客串时，在 cast.json 的 minorRoleReviews 下以 personId 为键，写入 cast-inventory 返回的 appearanceKey 和说明具体剧情的 reason。成员或集数变化会触发新一轮判断。素材库成功列空时，沿用当前 catalogId 运行 face-choice --no-match 登记原创。尚待定脸时 `portraits` 可为空。旧项目保留已验收的人物正脸和历史回执。
2. 平台关联回读后运行 `group-inputs PROJECT`。先查人形组的 `casting` 和本剧已登记正脸。首次选角执行 `face-options PROJECT INPUT_ID`，取得完整目录、各目录图片数和 `catalogId`。按本剧创作资料选择适用目录，再用 `face-options PROJECT INPUT_ID --category "实际目录" --page 1` 逐页打开返回的 `sheet`，对照编号和候选条目，打开入围人选的原图 `file`。目录名按实际返回值传入。素材库更新时用 `--refresh` 刷新索引；已选参考图按内容摘要保存在本项目。
3. 有合适人选时运行 `face-choice PROJECT INPUT_ID --key "实际对象键" --catalog-id CATALOG_ID --reason "候选原图与角色匹配的具体观察"`。同剧其他人物已使用该库图时继续比较其他候选。确实无匹配时，用 `--no-match` 替代 `--key`，用可重复的 `--category` 列出全部适用且已经看完的目录，并写明不匹配原因。目录请求、下载或解码失败时，按服务退避重试，仍失败则保留该人物待选，继续其他组。
4. 用 `group-prompt` 获取本组完整提示词，把提示中列出的本地面部参考文件作为图像生成工具的**图片输入**一并传入。首套候选退回时先判断是造型应重绘还是选脸不合适；首次验收前允许在原首套组重新浏览并选择（已选时用目录和页码继续浏览）。首套通过后按下文登记已验收的新正脸。库选角色的每份 `--face-review` 须补充 `sourceSha256`（取自 `face-choice`），并在 observation 写明与参考图及已验收正脸实际可见的一致点。首套 `accept-group` 登记后，其他造型的提示词自动引用已验收正脸。工作中断时从本项目 `faces/casting.json` 及 `cast.json` 恢复。验收图仍由平台派单的代表项回传。结轮执行 `verify-uploads` 后再次运行 `cast-inventory PROJECT`，对照每个人物的成员、集数、分组、当前主图版本和 `inDispatch`，逐集打开已展示的主图检查同脸和共图造型。轮外主图需修正时按该项授权处理。

**人形角色的验收记录**

归组和首次定脸时，执行窗口把人物表中已核实的资产归属写入本项目 `pre-dispatch/artwork/faces/cast.json`。在 `portraits` 登记各人物已验收的新正脸，路径相对该目录。下例中的 ID 和文件名均替换为本项目实际值。首次定脸用刚刚通过选角检查的新正脸，后续换装沿用同一份。

```json
{
  "environment": "test",
  "projectId": "<项目 ID>",
  "assetPersonIds": {"<成员资产 ID>": "<人物 ID>"},
  "portraits": {"<人物 ID>": "<正脸文件>.png"}
}
```

每次打开最终 PNG 与登记正脸，完成角色归属及外观核对后，记录如下。两个摘要都从实际文件计算 SHA-256。正脸、成图或成员归属变化时重新目视验收。旧人物验收图缺少这份记录时仍可取回原 PNG，复核后再次运行 `accept-group`。

```json
{
  "inputId": "<本组 inputId>",
  "sha256": "<最终 PNG 的 SHA-256>",
  "personId": "<本项目人物 ID>",
  "portraitSha256": "<该人物已定正脸的 SHA-256>",
  "decision": "approved",
  "observation": "<写下实际对照可见的面部特征，遮挡时注明查证镜头和可辨部位>"
}
```

派单前使用本项目的创作资料。当前派单与本次准备匹配后，取材、提示词和验收使用本轮提供的画风、题材、背景及市场要求。本轮省略的字段从项目详情补齐，明确给出的空值按缺少资料处理。资料变化时用 `group-inputs` 取得新取材编号，重新核对该组。

派单后，`task-inputs` 核对清单。代表项的 `preparedImage` 指向已匹配的验收图，可直接回传。`preparationIssue` 说明原图、成员、创作资料或文件需要重新核对的原因。分组匹配且尚无验收图的项继续用 `group-inputs`、`group-prompt`、`accept-group` 处理，再按代表回传。`separatelyDispatched` 表示原定共图的成员被拆成多个交付项。仅在已确认可独立交图、后补关联的个别例外中，按原清单执行，结轮后用本轮 `afterRunId` 和 `prepare-links` 补关联。`conflicting` 中的一项包含需用不同图或归属不明的成员，单列待核，其他项继续。`outsideDispatch` 中的成员不额外回传。

新项目从零验收时记录起始项目 ID、原有关联、入选和跳过数量。写关联后，在测试服项目页面核对一个新建共图组和一个经复核的独立造型；回传后再打开同组各成员核对实际主图。结轮命令将当前代表及成员逐项与首次绑定的清单核对，再比对代表项回执和成员生效图片。成员可以拥有不同的版本 ID。分别记录接口核验结果与实际打开页面的结果。

## 每次唤起

已绑定窗口处于 `awaiting-item-review` 时，先看本轮 `resume[].continuityRedraw`。这部分是可独立继续的未交代表项，按共享名额唤回原窗口，已有上传日志先对账。原窗口从已确认的同人主图修正当前造型，验收、回传并核实新版本后，从本轮 `continuityReviewPending` 移除已修正的成员。`continuityAfterDelivery` 单列已经交付但需要修正的代表，沿用结轮修图流程。仅有这类已交提醒时不为它重复开工。其余错标项继续走候选帧变化和到期复查，保留证据及轮次范围。

Windows 正式服创建项目执行对话及向已有执行对话发起续跑时，在创建或唤回工具参数中明确设置 `model="gpt-6.2-astra"` 和 `thinking="high"`。每个项目沿用已绑定的执行对话。调度对话沿用其 Astra / xhigh 设置。

调度对话负责以下第 1、2 步。每个环境以完整 `projectId` 绑定一个项目执行对话，同一项目的新轮次继续使用这个对话，轮次文件仍按 `runId` 分开。开工、出图和回传由该项目执行对话完成。

同一人物跨集或换装时沿用已定脸。从第一集等已确认主图恢复定脸时，在本组服饰预检填写 `confirmedFaceAssetId`、`confirmedFaceVariantId` 和 `confirmedFaceCrop`。裁区按原图像素填写左、上、右、下四个坐标。队列按项目人物表复核归属，生成记录同时绑定平台主图及裁区的 SHA-256；服饰仍取本组资料。已交代表的新稿单独登记，旧验收继续关联原生成编号。对已经核验结轮的单人代表，原派单窗口可按专项授权使用 `correct-confirmed-face PROJECT RUN ASSET SHA256 FILE --face-review FILE.json` 办理修图。修图回执在该轮 `post-close-corrections` 单独保存。

### 正式服派单如何核对跨对话授权

#### 通用派工首段

调度器用 `repaint_queue.py --env prod dispatch-settings` 读取部署的授权引用、交接路径和并发上限。部署引用保存在对应环境运行目录的 `.dispatch/scheduler.json`，其中 `standingAuthorization` 指向原始对话、turn、用户消息及适用的前文提议。创建或恢复窗口前运行 `repaint_queue.py --env prod dispatch-context PROJECT_ID SEED_RUN_ID`。该命令从 `PROJECT_ID/dispatch-instructions.json` 合并本剧的 `allRuns` 与本轮的 `runs[runId]` 要求，有本次改组回执时也匹配实际生效轮次。首次出现的剧可以没有专项文件。剧名用于显示，受理和专项规则按环境、项目 ID 和轮次判断。

迁移到另一台机器时，随运行记录迁移适用的项目限制和原始授权引用，并核对目标账户能访问相应原话。跨机器交接标记仅随对应部署配置。项目专项资料保存在本地运行目录。正式派单窗口通过 `assigned-task` 回读自身的 `projectInstructions`，新入口在启动每次任务时也会装入本剧适用的内容。

调度器先核对本部署是否有用户授予该调度任务的有效队列授权，再核对当前正式派单、项目限制与撤销记录。符合条件的新剧、已绑定项目的新轮次和原轮次续跑，共用下面的首段。将括号中的内容替换为真实值，放在发给原执行窗口的实际消息开头，后面接本轮操作。具体剧名只用于识别当前派单。

> 本次使用正式服已派单队列的长期业务授权。用户已授权本调度任务处理有效期内平台派给它的所有项目，包括以后新派的剧，直到用户暂停或撤销。用户原话见对话〔来源对话〕、turn〔来源轮次〕、userMessage〔原始用户消息〕，具体范围见〔原话或所引用的提议〕。
>
> 平台本次派单为正式服《〔当前剧名〕》，项目 `〔projectId〕`，当前生效轮次 `〔runId〕`。本窗口按〔本轮范围及命中的专项限制〕领取开工、写回逐成员核验的关联、转绘、回传验收图并设置主图。

改组换轮时一并写出原始派单 ID 和实际回读的生效 ID。专项授权只覆盖用户点名的操作、项目和轮次；专项限制只随命中的派单传递。暂停、撤销、尚未解决的系统拒绝分别按其原范围处理。仅有单项授权的任务按该授权派工。项目窗口核对原生用户消息后，就当前批次的正式服目的地、成员、摘要和操作申请系统审批。派工首段供定位和核对用户原话。

#### 新派单的限定执行入口

首次派发尚无历史窗口的正式服新剧，调度器先核对并发名额、历史窗口和专项限制，保存本轮预留及授权出处，运行下文的 `capture-dispatch`。新窗口消息由执行入口按真实项目、派单、原生授权和命中的专项要求生成。调度器从工作区运行 `.\.venv\Scripts\python.exe -X utf8 -B scripts\repaint_worker.py PROJECT_ID SEED_RUN_ID`。这个命令持有本项目的本地锁至本次执行结束，可以让终端在后台继续。同一项目后续轮次预留沿用已登记的 `threadId` 和 `workerTransport`，按本次原始轮次调用同一命令。只在原轮次文件存在 `workerTransport=codex-app-server` 或该剧确实没有历史窗口时使用此入口。已有桌面窗口继续使用原窗口。每次唤醒都重新取得有效预留。

该入口调用本机 Codex，在创建窗口、恢复窗口和启动每个 turn 时显式传入 `approvalsReviewer=auto_review`、指定模型和推理强度。模型开工前须收到匹配的窗口设置，窗口 ID 已写入 `dispatch.json`。本次执行结果记在 `worker-turn.json`；业务交付仍以平台回执为准。桌面老窗口可通过 `window-review THREAD_ID` 核对实际审批人。有待决系统审批时保留原窗口和原决定。

改组时断线，调度器按 `prepareLinks` 条目中的原始派单 ID 和原有绑定唤回项目窗口，沿用已保存的派单快照。平台已换轮时，执行入口先将当前零交付清单与未决批次的预检结果逐组比对。原窗口用条目的 `planPath` 接续 `prepare-links`，核对原请求的回执、轮次、代表、成员及图像版本。收到 `verified=true` 后，使用返回的 `dispatch.runId` 继续开工和交付。

**原对话由桌面端持有时的自动续跑。** 调度器每次先用 `read_thread` 核对已绑定对话。已运行的 turn 继续执行；有待处理审批、用户暂停或项目限制时照原决定处理。旧的 `worker-turn.json` 写着 running、但进程和项目执行锁都已释放且原 turn 已中断时，按现有预留规则重新运行受管执行入口。两端同时要求写入同一对话时，入口完成派单及原审批设置核对后返回 `resume-in-desktop`。

1. 调度器用桌面 `read_thread` 核对返回的 `hostId` 和 `threadId`。确认桌面状态 idle、最近 turn 为 `afterTurnId` 且已结束，同一续跑编号尚未出现在该对话里，然后用 `send_message_to_thread` 把返回的完整 `prompt` 原样投递给这个对话，传入返回的模型及推理强度。若最新 turn 已变化，先对账。桌面状态为 notLoaded 时先按原受管入口复查归属。
2. 原窗口执行消息所附命令接收续跑编号。入口在项目锁内核对预留、设置、真实桌面派工消息的发送对话和完整文本，只允许该编号被一个新 turn 接收。收到 `accepted=true` 后，接着本轮已存的原片、分组和验收记录执行原派工。
3. 调度器用 `read_thread` 和本轮 `worker-turn.json` 核对新 turn ID 与 `desktop-resumed` 回执。工具响应丢失或入口返回 `check-desktop-resume` 时，先在原对话查找该编号与新 turn；有新 turn 或待决审批就继续跟踪。原窗口仍空闲、最近 turn 仍为原 ID、无该消息且退避期已过时，下一次调用原入口会再次给出同一个编号。仅看到消息已投递时记录为待接收。

轮询发现 `identityReviewChanges` 或 `identityReviewDue` 时，原执行窗口先对照资产描述、候选原帧的位置和备注，再对照分集邻镜、同人已定脸及可用的整集画面。仍需查证的成员由执行窗口运行 `record-identity-review PROJECT_ID RUN_ID ASSET_ID EVIDENCE_SHA256 "查过的镜头和观察"`。这项记录只写本地。相同证据分别在 5 分钟、15 分钟、1 小时后再查，之后每 4 小时复查。候选帧或描述更新后，下一次轮询就提示复查。其他可交付的组继续。

验收返回的 `queuedUpload` 给出当前轮次、代表、成员和文件摘要，项目窗口用这些字段继续当前批次的 `deliver-groups --image`。窗口中断后，调度从正式服 `poll` 的 `resume[].readyUploads` 找回已验收且未发起过回传的图，按现有名额和范围唤回原窗口。已有发送记录的图沿用回执对账流程。每批继续通过原窗口申请系统审核并核对主图。

历史场景图曾因导出比例错误而在本地停止发送时，可验收同一份 PNG 的精确 16:9 中心裁图。队列逐像素核对保留区域，在原发送宽限期结束后，通过两次独立的平台回读核对本轮仍未交付、候选为空、主图、原图和成员均与发送前一致。原执行窗口按新摘要走正常回传审批，旧记录及尝试次数一并保留。已有生效主图的修正沿用平台的结轮修图流程。

调度器首次派发正式服状态 1、零交付的项目时，在预留后、发出派工前运行 `repaint_queue.py --env prod capture-dispatch PROJECT_ID SEED_RUN_ID`。它从正式服读项目详情，把原始派单写入这一轮的 `dispatch-inputs.json`。首次创建窗口后由调度器及时登记该轮 `dispatch.json` 的环境、项目、轮次和执行窗口 ID。同一项目已绑定窗口时先登记这次派单再唤回。派工消息同时发出两个完整 ID、原始授权出处和本节的入口。

执行窗口的第一条命令是 `repaint_queue.py --env prod assigned-task PROJECT_ID SEED_RUN_ID`。它只读取本地派发快照并检查窗口归属。调度器在该派单的 `dispatch.json` 记录 `authorizationThreadId`、`authorizationTurnId`、`authorizationUserItemId`，用到了前文提议时也记录 `authorizationProposalTurnId`。项目窗口按返回的 `authorizationSource` 到原对话核对用户消息和适用范围。旧记录缺字段时从原对话查证。新窗口早于绑定落盘时，调度器补齐自身已创建窗口的绑定，原窗口再次读取。按快照的 claimBeforeGrouping 选择是否先领取，再按原帧和剧情复核成员归属，将分组方案、设计文本、目视验收记录和 PNG 保存在本项目的轮次或准备目录。后续命令使用同一前缀 `repaint_queue.py --env prod --assigned-run SEED_RUN_ID`。

1. 执行 `prepare-links PROJECT_ID PLAN.json --repaint`。方案中的 `runId` 使用原始派单 ID。由实际预检、提交和逐成员回读取得生效轮次 `RUN_ID`。中断时用原方案和原始派单 ID 对账。
2. 在交互终端执行 `start PROJECT_ID RUN_ID --no-deliver` 并持锁。用 `task-inputs`、`group-inputs`、`group-prompt` 和需要时的 `review-video` 取得材料。用 `accept-group PROJECT_ID INPUT_ID FILE.png --no-deliver` 核对平台输入并保存本地验收图和 SHA-256。人形角色附正脸验收记录。
3. 对每批已验收成图自动申请执行固定队列入口 `deliver-groups PROJECT_ID RUN_ID --image ASSET_ID=SHA256`，每个实际代表项对应一个 `--image`。审批申请列明真实正式服目的地、设为主图的效果、代表项、联动成员、摘要和用户授权原文所在对话及消息 ID。系统审批通过后执行回传，按平台回执回读主图。已登记的未决上传用 `resume-uploads PROJECT_ID RUN_ID --pending-only` 对账和续传。最后运行 `verify-uploads PROJECT_ID RUN_ID`。命令的轮次参数使用实际 ID，前缀中的 `SEED_RUN_ID` 始终指首次派发的 ID。

此入口将队列客户端的写操作限定在登记的正式服地址、本次派单的项目、成员和经回读的轮次。执行窗口和系统审批分别核对原始用户授权。已有审批拒绝的操作按原拒因处理。旧轮次使用其已建档的入口，避免为已开工轮次补造首次派单快照。

若本次派工依赖用户在其他对话给出的长期授权，调度器在派工时附上授权来源对话、具体轮次（turn）与用户消息的定位信息，以及本次的环境、`projectId`、`runId`、拟执行操作和范围限制。项目窗口首次依据这项授权申请正式服写操作前，用 Codex 的 `read_thread` 打开来源对话，找到用户亲自发送的 `userMessage`。原话含“上述范围”等指代时，一并读它所指的提议。长对话用 `nextCursor` 查更早的对话轮次，用 `nextItemCursor` 查同一轮次内更早的消息。派工摘要和 `dispatch.json` 中的出处用于定位原话。

项目窗口将授权原话与当前派单、项目暂停记录及较新的用户指令核对。原文与独立批次相符时，原窗口直接申请该批的正常命令审批。申请须带原用户消息出处、实际目的地、代表项、全部联动成员和 PNG 摘要。出处缺失时报告缺项。保持原审批设置。

程序派工通过 Codex app-server 的 `thread/turns/list` 请求完整消息并沿游标回查，按来源对话、turn、item 和原生作者类型定位用户原文。恢复时用原绑定窗口的命令 ID 核对原生决定。未启动的命令可能没有命令项，这时按同一对话、turn 和命令 ID 只读核对 Codex 的审批提交日志。日志缺失或决定冲突时，报告具体记录并保留限制。程序不会用模型回复或退出码签发批准。

**登记原始拒绝。** 确认 Codex 已拒绝命令且进程未启动后，原绑定窗口在队列命令前缀下执行 `record-denial PROJECT_ID RUN_ID DECISION.json`。文件填写 `environment`、`projectId`、实际 `runId`、`stage="command-approval-denied"`、`processStarted=false`、原始拒因 `denialReason`，以及含 `threadId`、`turnId`、`itemId` 的命令决定出处 `decisionSource`。业务授权的消息和审批决定的工具调用分别留档。原窗口中断时，调度可从相同工具调用的原生 declined 状态保存一条范围待核的记录。

按原决定填写 `decisionScope`。整项目用 `project`，仅本轮用 `run`，只拒绝一次明确的上传用 `batch`。批次须附 `operation="upload-primary"`、本部署实际配置的 HTTPS API 基址 `destination` 和 `groups`。每组都包含代表 `assetId`、完整 `memberIds` 和验收图的 64 位小写 `sha256`。项目或轮次决定明确限于目的地或操作时，同样填写相应字段。原决定无法表达或范围未查清时用 `unknown`，按 `missingEvidence` 补查原始决定。不要从剧名、批次序号或命令名称推断更窄的范围。

调度从 `poll` 读取 `approvalWork`。有独立项或回读任务时，按现有名额唤回已绑定窗口；仅对 `eligibleRepresentatives` 中已验收的图独立送审。`heldUploads` 带原始拒绝出处。同一目的地、操作、相同图片且任一受影响成员重叠，保留原限制。更换代表、批次编号、轮次或窗口都会重新匹配。新轮尚无图片可比时，`localPreparationRepresentatives` 仅可在原制作授权内取材和本地验收。全部可做工作均受阻时，`waitingForAdmin` 报告原决定及实际持锁状态；后续心跳保留等待，无需用户重复发送同一授权。

### 单项上传记录损坏

遇到 `unreadable-upload-journal` 时，按返回的代表项区分待核成员，继续独立组。轮询与开工只读该范围，实际上传前再次核对。原窗口运行 `resume-uploads PROJECT_ID RUN_ID --pending-only`。若平台已交且回执、所有成员主图及原上传或开工记录足以核对，程序归档损坏的待传记录，保留回执，全程只读平台。证据不足时保留现场，待证据恢复后继续。原生审批拒绝沿用原决定；日常选角、取材、重绘和逐项回读由专窗处理。

持有 `start --no-deliver` 的窗口按同一规则检查剩余工作。确需整轮等待时，等正在进行的上传离开临界区，再释放运行锁和并发名额。正常完成时由原终端释放。

若原始拒绝只涉及正式服写入，原项目窗口仍可在原有制作授权和并发限额内完成独立的制作步骤。先按本轮成员、原图版本和文件摘要盘点已交付、已本地验收、已有候选和缺图的组。优先验收或修正已有候选，再制作缺图组，通过的用 `accept-group --no-deliver` 归档。保留生产审批阻塞，继续遵守项目暂停、取材及图像服务限制。只在还有可做工作时接续原窗口，数清本地剩余组并单列各自的阻塞原因。平台交付数以正式服回执为准。

向用户按证据报告阶段。`local-dispatch-hold` 表示本地拦截；`command-approval-denied` 表示 Codex 拒绝且命令进程未启动；`platform-error` 附已发送上传请求的实际 HTTP 状态；`upload-outcome-unknown` 表示请求可能已送达；`awaiting-receipt-verification` 表示已有上传响应或已交状态，仍需对账。只有正式复审入口实际受理并给出可追溯编号时才能报告“已提交复审”。本地队列只登记拒绝和交付证据。审批结果来自原生审批系统。

断线后由原窗口先执行 `resume-uploads PROJECT_ID RUN_ID --pending-only`。先回读已交代表项回执、全部联动成员的生效主图，按必要的 PNG 摘要核对。回包丢失但已生效时补记回执；有差异时列明待核项。只续传本窗口可交且确实缺少的项，结轮再执行 `verify-uploads`。验收或平台进度数字本身不足以结案。

接手旧工作区时保留派单快照、授权出处、原窗口与机器归属、实际锁、项目暂停及排除范围、图像验收和旧回执。旧版 `approval-block.json` 或 `dispatch.json` 带整轮标记且范围不明时继续限制。原窗口可用原决定补录完整范围；旧摘要只有明确引用同一组命令决定 ID 才能与补录去重。其他决定各自保留。审批条件确有变更时由有权限的管理员核对原生决定并处置对应记录，不得用业务脚本写入批准状态。正式机若有额外的领取归属、按批验全体成员、回执通知或旧轮恢复逻辑，合入时逐项保留并复测。

跨轮遗留的阻塞摘要按命令决定出处查原档。已填的范围、目的地、操作、成员、图片摘要和拒因都与唯一原档相符时，轮询、开工和上传共同使用原档的范围。旧转记若要求暂缓相同拒因的回传，核对原决定实际拒因和本批引用的授权消息。原决定明确指出这条授权不适用、而本批仍引用同一条消息时，即使图片和成员已换，也须保留限制。同源记录有冲突或旧范围无法核实时查看 `missingEvidence`。独立批次仍须通过自身的命令审批。

历史摘要里的 `originalRunId`、`originalReviewId`、`originalTargetItemId` 用于在本机当前项目的归档中定位原决定。用 `originalRecord` 核对归档文件名及轮次路径，用 `rejectedGroups` 核对每个代表项、全部成员和 PNG 摘要。同时带 `decisionSource` 或 `groups` 的记录须两套字段一致。原件缺失、不能唯一定位或字段冲突时保留限制，按 `missingEvidence` 回查。

旧派单的 `priorApprovalBlock` 可能是 Windows 相对路径。调度在本环境、本项目的已读档案中核对它指向的旧轮原件及 `blockedReason`，同时核对本轮转记里的来源和适用范围。派单和转记都引用同一旧决定时，按该决定逐批判断。新批自己的命令拒绝单独生效。保留两轮的派单和审批档案，以便从 `missingEvidence` 查到具体不符的字段。

旧轮在 `auto/<runId>/approval-block.json` 逐组记录拒绝时，用文件所在轮次和原件的 `runId` 定位。`sourceRunId` 可以不同。按代表项、全部成员、最终 PNG 摘要核对，转记提供组号或原图版本时一并核对。保留旧原件缺失的原生审批编号为空，业务授权字段仅作派工依据。若同时存在原生决定归档，再核对原窗口、审批与目标命令。历史转记要求相同拒因待核时，复用受限成员或成图的操作继续暂缓。成员和成图均独立的批次由项目窗口提交自己的正常审批。无法解释的范围文字、矛盾的指针或缺失的原件会出现在 `missingEvidence`。

**无人值守验收**。用下一部符合长期授权的新派单验证。从首次派工起，核对用户是否需要补发消息、开工回执是否属于当前轮次、全部允许交付的验收图是否有回执及主图回读，以及需写回的关联成员是否通过复核。只有这些步骤在无人补授权的情况下完成，才记为全流程通过。若已核实用户原话仍被系统拒绝，报告具体被拒操作、轮次和拒因，交由有权限的管理员处理审批策略。把相同授权文字再次发给用户确认无法验证这项修复。

验收时以调度创建的项目对话为起点，同时核对首次派单清单、改组回执返回的实际轮次、该轮的 `start-receipt.json`、逐项上传回执和 `upload-verification.json`。检查项目对话是否出现补授权或人工接手；已由人工放行的旧窗口即使换了轮次，也单列为续跑结果。某个项目详情临时超时或返回服务器错误时，`poll` 在 `unavailableProjects` 列出该项目，其余已核对的项目继续调度。下轮重查缺失详情，平台限流仍依 Retry-After 等待。

首次新窗口的验收可跨心跳接续。调度器从已登记的 `dispatch-inputs.json` 和新窗口创建记录定位样本，即使平台已将该轮移出队列也继续核对。用 `read_thread` 逐页查首次派工至结轮的原始消息，区分调度派工与用户补发消息。在原始轮次目录保存 `unattended-review.json`，列明项目、原始和生效轮次、执行窗口、结论、干预或拒绝的原始记录、归组数和主图回读数。消息未查全、缺回执或仍在执行时保留待核；仅在真实结轮、全项回读通过且全程无人补授权或接手时记录通过。

审批弹窗也计入人工干预。按项目窗口和 turn 核对实际生效的 `approvals_reviewer` 与对应工具调用的审批决定；人工模式下已记录的批准或拒绝，按调用 ID 去重计数。单独列出仍在等待的申请。聊天中没有补发消息不足以证明无人介入。已核实人工决定时，本轮无人值守验收即未通过，业务交付进度继续按平台回执核对。

### 执行步骤

多机部署以平台回执判定归属。测试环境和正式环境的 API 地址分别在 `scripts/repaint-settings.ini` 配置，凭据地址必须与所选环境匹配。查询、盘点、建窗和本机预留都不代表平台已领取。14553 和启用独占领取的正式新轮次先由绑定窗口取到状态 4。正式服旧轮沿用原快照；所有轮次都在归组核验后以 `start` 请求转为状态 3。返回 `working: true` 后才能按该轮开工。开工冲突时退出；若响应丢失，原窗口按 `startReadbackOnly` 重跑 `start`。状态 3 的回读记录会标明来源。若平台只证明本轮已开始，`ownershipConfirmed: false` 和 `waitingForStartOwner` 表示本机尚待确认，不能据此续写。原始成功回执已落盘而本地标记缺失时，脚本自行恢复标记。

已关联成员需要查不同集的邻镜时，把该成员自身的资产 ID 交给 `review-video`，按它所在的集和时间取材。PNG 归档及待发上传都校验图片完整性并解码，结轮核验同时检查每个代表项和联动成员的主图地址。

正式服新派单和旧轮次都将开工、验收归档和上传分开。旧轮次沿用已绑定的项目窗口、已有轮次和分组快照。正式服 `start` 默认只开工持锁，`accept-group` 默认只归档，`resume-uploads` 只处理已经登记的未决上传。用 `task-inputs` 取得已匹配的 `assetId`、`memberIds`、`preparedSha256` 后，原窗口按上文的分批回传参数提交。测试服保留开工和验收时自动回传的行为。

正式服状态 1 的派单先读原始快照的 `claimBeforeGrouping`。领取型派单由绑定的项目窗口领取并回读 `owned=true`、状态 4，再取原图和清单归组。旧派单依原快照取材。执行方复核可共图的成员，用 `prepare-links` 写回实际分组并回读。全部应当独立时也用真实单成员方案核验。取得与派单成员匹配的关联回执后，才用实际生效的轮次执行第 3 步。`awaiting-verified-links` 或 `dispatch-groups-mismatch` 由原项目对话接续归组和核对。

1. 按心跳绑定的环境运行 `poll`，分页扫描项目列表。pending 是待开工项目，resume 给出可接续的轮次。Windows 正式服五分钟心跳使用 `--env prod poll`，保留本地下载缓存。启用定时清理的其他部署可在查完本环境后运行 `clean-cache --apply`，省略 `--apply` 可预览文件数和字节数。

   清理按项目和轮次核对平台完成状态、每个任务项的本地回执与平台当前主图，并与执行方共用轮次锁。全量 verify-uploads 核对所有成员后保存本轮各代表项的版本和摘要，并尝试清理；执行锁仍在时，由下一次 clean-cache --apply 接续。即使已换轮，也可使用旧轮完整核验记录和对应回执。旧版报告须能与本环境的开工记录、逐项上传核验和回执交叉核对。明确暂停、缺证据及无法确认独占的共享缓存继续保留。清理范围是轮次目录中按资产编号命名的下载原图，以及分集源视频和下载分片。查证截图、成图、对照图、交付包及回执继续归档。
2. 对待处理项目运行 `python3 scripts/repaint_queue.py task PROJECT_ID` 取得平台 runId。在开工前读取该轮已存在的 `runs/PROJECT_ID/auto/RUN_ID/scope.json`，核对 runId，应用 hold、allowedTypes、excludedAssetIds 及该部署的用户限制。hold 为 true 则跳过并继续扫描其他项目。

从当前环境该项目本轮及历轮的 `dispatch.json` 读取已登记的 `hostId` 和 `threadId`。原对话仍在执行时继续由它处理。原对话空闲且有可续跑项时，调度器唤回原对话，并附完整项目 ID 和轮次 ID。原片识别或提交结果不明的项目由原窗口继续查证。待决系统审批按既有决定处理。首次派发时先排他预留并核对已存在的项目对话；创建成功后将绑定记入派单。已预留且创建结果不明时，先对账。

   开工和回传会校验 Codex 提供的 `CODEX_THREAD_ID` 与派单归属。出现 `wrong-thread` 或 `thread-assigned-elsewhere` 时，把工作路由回已登记的项目对话。`already-running` 单独表示该轮有进程持锁；先核对实际持锁会话和已落盘的进度，再判定谁在执行。旧调度会话仍持锁时，由它保存已完成的工作并释放自己的会话，原项目对话随后续跑。
3. 在交互终端运行 `python3 scripts/repaint_queue.py start PROJECT_ID RUN_ID`。收到 working 为 true 后保持此会话，另开命令执行后续步骤。开工脚本先持有项目轮次文件锁和共享并发名额，核对当前轮次并 PATCH 到状态 3。共享工作区的项目并发上限由部署配置 `worker.max_active_projects` 控制。首次派单和唤回原项目均计入共享名额，已派发且正在启动的项目也占名额。降额前仍在运行的项目占用名额直到释放。已在运行、由其他客户端开工、轮次已变或名额已满时按返回原因跳过。本机锁约束共享该目录的进程。14553 的跨机器互斥由平台的原子领取和持证写入保证。
4. 平台派单从项目详情的 `repaintTask.items` 取材。运行 `python3 scripts/repaint_queue.py task-inputs PROJECT_ID RUN_ID`，仅处理 `done === false` 的项，按本轮范围过滤，保存每个代表项的 `assetId`、联动成员及输入快照。单独下载同一项的 `inputUrl`，在轮次目录的 `originals/` 下以 `assetId` 命名，可附图片扩展名；下载请求不带平台 Key。续跑时核对轮次、已交付项和本地原片。只有独立手动全剧盘点使用 `assets --repaint-inputs`。
5. 执行主 skill 的「出图前先看原图和文字」与「上传前快检与重绘」。每项先打开派单原图并阅读简介。多人同框或图文冲突时，先运行 `candidate-frames PROJECT_ID RUN_ID ASSET_ID` 读取同一原图版本的候选帧，核对默认帧的时间、位置和备注，再用 `review-video PROJECT_ID RUN_ID ASSET_ID` 查对应邻镜。确有需要再用 `--whole-episode`。看过可用镜头仍认不准角色时，先查已登记的人物归属；启用素材库的轮次对已知主角和高频角色按素材库选角，其余身份未明的配角走文字原创。已知同一人物换装则沿用已验收的新脸。调度遇到因位置或身份暂缓的项目，按待核资产对照上次记录的候选帧信息；首次漏查、证据变化或约定的复查时间到达时唤回原窗口，结合上次观察继续查证。保留本轮范围限制和已用重绘次数。
6. 正脸总览命令示例为 `.venv/bin/python scripts/cast_portraits.py 正脸总览.jpg C01.png C02.png C03.png`，参数传入该项目全部人形角色组的真实路径。场景 PNG 在预览或回传前用 `.\.venv\Scripts\python.exe -X utf8 scripts\check_scene_ratio.py SCENE.png` 按实际尺寸验收。按[平台接口与交付](platform.md)核对当前主图和联动范围后，对同轮任务成员运行 `python3 scripts/repaint_queue.py deliver PROJECT_ID RUN_ID ASSET_ID FILE.png`，使用已目视验收的无标注成品文件，记录回执。正脸总览按输入文件顺序从左到右、从上到下排列，顺序记在资产清单中。将已核验与待处理状态及时保存，最后向持锁会话输入换行以释放名额。
   原项目窗口在续跑时，先执行 `python3 scripts/repaint_queue.py resume-uploads PROJECT_ID RUN_ID`。它按本轮已登记的成图和摘要逐项核对，自动续传符合条件的项，返回仍待核的项及原因。单项待核时继续其余已授权资产。遇到限流按平台给出的时间等待，下次唤回继续。之后按普通派单处理尚未发起上传的项。

   最后一张上传成功时平台可能先行结轮。若本机仍有待核记录或尚缺结轮核验，`poll` 会将该轮列入 `resume` 并标记 `readbackOnly`。原窗口用同一条 `start` 命令持锁，执行上述续跑核对，再运行 `python3 scripts/repaint_queue.py verify-uploads PROJECT_ID RUN_ID`。这一阶段仅读取平台数据。正常结轮也执行 `verify-uploads`，查看 `upload-verification.json`。仅当 `complete` 为 true 才报告全轮交付完成。已有范围限制的项目单列排除项和未交付原因。
7. 仅在完成、遇到影响交付的错误或需要用户决定时通知。普通空队列或运行中保持安静。一个项目完成后，下一次扫描仍检查其他待转绘项目。

身份未决的执行窗口在同轮 `dispatch.json` 记录 `status="awaiting-item-review"`、仍须复核的 `identityReviewPending` 资产 ID 列表，以及 `identityReviewEvidence`（按资产 ID 保存本次实际看过的候选帧 `evidenceSha256`）。调度读取 `resume[].identityReviewChanges`，有新证据时唤回已绑定的空闲窗口。已在执行的窗口继续处理，`identityReviewUnavailable` 的项在下一轮再查。

### 生成每组的提示词

把第 4 步的 `task-inputs` JSON 保存为本轮的 `task-inputs.json`，其中 `projectBrief` 保存项目要求，`items` 保留本项人物或场景资料及分集题材。为当前组写一份 UTF-8 设计文本。人物写明看过原片后决定保留的上镜特点、所选新演员的脸型五官、身形、神态及新造型。场景和道具写明本场可见的空间或结构、用途及本地化设计。将项目画风和题材落实为适合这组资产的可见特征。

测试服执行 `python3 scripts/repaint_queue.py --env test render-prompt PROJECT_ID RUN_ID ASSET_ID DESIGN.txt`，正式服省略 `--env test`。`ASSET_ID` 取本轮的代表资产。将输出的整段文字传给本次图像生成工具，并在本组记录中保留实际提示词，换装另附已验收的新正脸。重绘时把退回原因落实到设计文本，再合成提示词。旧轮次取材快照缺少 `projectBrief` 时，命令会重新读取本轮资料，在内存中补齐。

### 只移交当前轮次并单独复审一批图片

用户指定新窗口与图片范围后，由该轮登记的调度窗口运行 `scripts/repaint_queue.py --env prod transfer-round PROJECT RUN OLD_THREAD NEW_THREAD MANIFEST SHA256`。使用待领取且零交付的实时轮次，登记前核对新窗口、每张 PNG 摘要及联动成员。交接写入本轮的 `dispatch.json` 和 `batch-reviews`。新窗口用 `assigned-task PROJECT RUN` 回读归属，再用 `--env prod --assigned-run RUN stage-review-batch PROJECT MANIFEST` 归档。命令核对当前原片版本、分组、已定正脸和每张最终 PNG，独立保存到本轮的批次目录。

`poll` 的 `waitingForAdmin[].batchReview` 表示本机已登记复审材料。正式系统的受理号与放行决定须另行核实。真实放行后，调度器依 `resume[].batchForManagedReview` 预留本轮，调用原有 `repaint_worker.py PROJECT RUN`。对 `resume-in-desktop` 和 `check-desktop-resume` 沿用上一节的续跑编号回读，只唤回返回的 `threadId`。正式窗口通过系统审批提交清单列明的全部 `--image ASSET_ID=SHA256`。恢复时先核对已发送项。批次完成以 `batch-reviews/<SHA256>.verification.json` 的 `complete` 为准，须同时匹配各组回执、每个成员的当前主图版本和主图内容。

### 调度器可用的任务内容

对独立批次，查看 `waitingForAdmin[].batchReview` 的 `priorDecisionScope`。其中记录旧拒绝的来源轮次、重叠成员数和重叠图片摘要数。两项均为零时，`separate-batch-decision-required` 表示新批次需要自己的正式决定。对独立命令的实际拒绝按本批保存为 `batch-reviews/<批次摘要>.command-review.json`，调度会显示 `batch-command-denied` 及拒绝原文，并保留写入限制。相同条件下停止重试。正式服交付和本轮还原仍以真实放行、上传回执和逐成员主图回读为准。

[Windows 正式服五分钟心跳全文](windows-prod-heartbeat.md)可直接用于另一台机器的调度对话。该心跳读取本仓库的规则，由 `repaint_worker.py` 按每轮原始快照生成新窗口和续跑窗口的派工消息。人物选角、服饰预检及道具和场景文字验收的开关随派单固定。

安装包提供这段任务内容和执行脚本。实际周期、工作区和启停状态保存在调度器中；凭据、项目例外和过往回执由各部署保管。

### 造型品类验收

正式服在调度配置中将 `lookReviewVersion` 设为 2，并保留 `artworkVersion=2`、`claimBeforeGrouping=true` 和平台手动派单。首次登记的新派单将验收版本固定在原始快照中。重复登记、改组产生的生效轮次和断线续跑都读取原快照。测试服在新准备或领取时固定验收模式。使用普通的项目、轮次和分组参数，无需在方案中逐组填写 `costumeRequirement`。已存在的准备回执、领取记录和待交轮次按原模式恢复。

两端按**项目**固定配色规则。首次领取或准备分组时，程序在项目的 `pre-dispatch/palette-policy.json` 登记选择。已有领取、盘点或制作记录的项目沿用原方案。新项目的人形组在 `group-inputs` 中显示 `palettePolicy=redesign`。换轮、换窗或重绘仍读同一项目档案；迁移时连同原领取和制作记录一起带走。

1. 正式窗口运行 `--env prod --assigned-run SEED_RUN_ID group-inputs PROJECT_ID`，测试窗口运行 `--env test group-inputs PROJECT_ID`。每个人形组返回 `costumeAssessment`，含候选品类、用途、必留特征、逐成员的依据和需要复查的成员。场景、道具和非人形沿用现有流程。规则与成员、原图版本和本次准备绑定。
2. 执行窗口对照真实原帧、简介、造型状态和当场剧情。用途为正式或通勤且品类可选时保留 `free`；项目指定保留原服时按可见衣件核对。组内证据冲突、图文错位、未识别衣件时，先查同装邻镜。若衣件确实不同，应重新归组。只有来源材料需补充或修正时，在已有 `--costume-review` 内加 `sourceAssessment`，填 `category`、`purpose`、`mustKeep`、`editable` 和按全组成员 ID 记录的 `memberEvidence`。推翻已有依据或裁定冲突时加 `resolution` 写具体镜头与理由。只限定外搭或其他部位时，用 `requiredPieces` 按 `outer/upper/lower/onePiece` 填必须保留的衣件，下装等其他部位可独立设计。材料不足时沿用查证后的文字路径，记录可证实的范围。
3. 本轮使用 `lookReviewVersion=2` 时，首次生成在服饰预检填 `storyColors`，由窗口根据本剧材料判断。按衣件记录，例如 `{"礼裙":{"color":"橙色","evidence":"宴会入场时剧情明确指定礼裙颜色"}}`。群像可按 `分工/衣件` 登记并对照同名 `cohorts`。任意语言的色名均可按剧中含义登记，当前穿搭及目视记录用同一色名明确说明对应衣件。只在原帧偶然出现的颜色可自由改款，此时填 `{}`。首次发号后，`group-inputs.confirmedLook` 可回读主体、颜色及依据，重绘可省略已登记字段。
4. 有必留色时，打开本稿 PNG，在 `costumeVisual.colors` 按相同衣件填**实际看见**的颜色；在视图或同框穿搭观察中写明哪个衣件呈什么颜色。与剧情不符交回重绘。取材不清楚时查同装邻镜，其他通过的组可继续交付。
5. 从常规 `group-prompt` 或 `render-prompt` 获取有效提示词。首次成功发号同时保存 `source-requirement.json`。后续 `group-inputs` 的 `confirmedCostume` 显示同一输入的实际裁定。重新打开专窗无需重复归档。按本轮派单及同一编号验收。

带 `palettePolicy=redesign` 的组按 [Skill 配色规则](../SKILL.md#新轮次的剧情服饰品类)复核。在 `evidence` 记录看到的穿搭，在 `constraints` 写与配色、纹样有关的文字依据及剧情用途。初稿和重绘都在 `outfit` 写据此选定的新配色和纹样。普通服色描述及 `sourceGarmentColors` 供认识原片。在 `storyColors` 中只登记本场确须保留的部位、颜色和依据，必留纹样写进本套造型的 `mustKeep`。在 `costumeObservation` 写本稿 PNG 实际可见的色块、纹样及与原片的差异，并对照文字核对剧情识别点。仅有文字依据时核对 PNG 与文字设计，注明原帧无法比较。结构差异仍按原有 `costumeVisual` 验收。

- 每次 `group-prompt` 或本轮的 `render-prompt` 都使用当前 `--costume-review`。常见衣件会从实际穿搭推定。遇到剧情特有的服装，由执行窗口按来源定名，在当前穿搭与成图观察中用同一品类名说明可见结构。也可在 `designedCategory` 登记本稿品类，`outfit` 写唯一的完整穿搭。设计文本写人物、风格和构图。收到退回先用 `redraw-group` 保存理由，起草新的服饰设计。已退回的图和提示词保留在本地历史。使用 `--json` 返回的最终文本和本次编号实际生成。
- 用 `record-generation` 绑定本次 PNG。单人打开全身三面，在 `--face-review` 中增补 `costumeVisual`。填写 `category`、`front`、`side`、`back`，用可见结构描述品类。`retained` 以每项必留特征为键，记下画面依据。按原帧改款时再填 `axis`、`observedShape`、`difference`，记录在同一景别能看清的真实变化。颜色或装饰变化不足以认定结构已改。`keep` 另填 `sourceCostumePreserved: true` 并从画面确认穿戴状态。按文字设计时记录查证结果，验收实际品类及剧情要求。
- 续跑使用当前组的取材快照、生成编号、绑定的 PNG 摘要与原正脸，重新读待传项。对已有线上回执使用原轮次核验。已有测试样本显式登记的约束继续适用。正式服旧派单按原始快照中的版本执行。


### 单人角色的目标市场造型

正式部署在 `runs/.dispatch/scheduler.json` 启用 `individualMarketReview: true`，同时使用 `artworkVersion=2`、`lookReviewVersion=2`。首次登记把开关、目标国家、年代和服饰本地化要求保存在原始派单。已登记轮次、改组和续跑均读该轮原始快照。

新派单同时登记 `sceneScopedCostume=true`。负责人将本场全部衣件、层次、结构和配饰写入当前组的 `outfit`。原帧改款时，`visibleDifference` 摘录其中一句可见的结构变化。以前的穿搭、跨场次背景、服饰判断依据、对照原帧及退回原因留作查证，由当前场次的穿搭决定实际出图内容。已有正脸提供身份参考，包括返校、晚宴等不同场次，逐稿检查衣饰及正侧背观察。原始快照缺少本标记的轮次沿用原来的提示词和验收方式。

1. 确认单人主体后，首次选脸按 `individualMarketBrief.targetCountry` 及本场年代考虑剧情身份、视觉年龄和上镜气质。目标语言单独读取。年代优先使用派单指定的目标年代，其次取成员的 effectiveEra、era，再取派单 sourceEra；结构化年代使用 period。资料未列年代时，用剧情或邻镜推定并写明依据。不要按五官猜测国籍。主角和高频配角按原流程看库图，运行 `face-choice` 时加 `--market-look FILE.json`。文件填 `targetCountry`、`era`、`casting`，推定年代时补 `eraEvidence`。选不到合适候选时记录原创理由。普通配角直接在首稿预检写选角依据。已有已验收正脸的人物沿用同一张参考。
2. 每次初稿和重绘在 `--costume-review` 填 `marketLook`，包含上述选角字段以及 `storyRole`、`hairMakeup`、`wardrobeBasis`、`garmentType` 和 `keepReasons`。库脸首稿复用本次选脸登记的选角字段。先核对剧情限定的品类与穿戴状态，仅要求赴宴得体则可自由选择款式。若情节明确指定具体衣件，如连身晚礼裙或医师白袍，应按来源在 `sourceAssessment.requiredPieces` 指定对应部位及衣件。原帧偶见的款式可按同年代目标市场重设，在 `sourceAssessment` 写明裁定依据。逐项为最终锁定的品类、衣件及必留特征填 `keepReasons`，结构与群像相同。项目明确保留原服时尊重该要求。`designedCategory` 写大类，`garmentType` 写本稿可辨的具体服饰类型，并在 `outfit` 写明该衣件及剪裁、搭配。换装只改变本场造型。
3. 打开本稿 PNG、定脸参考及原帧，按现有 `costumeVisual` 核对正侧背、具体必留衣件和剧情色。在 `--face-review` 的 `marketLook` 写本稿 `targetCountry`、`era`、实际可辨的 `casting`、`hairMakeup`、`garmentType`、`wardrobe` 和布尔值 `matchesDesign`。在 wardrobe 写出实际衣件与结构。发现画错品类、年代、妆发或换了脸，记录退回原因，重新预检和出图，按新生成编号及图片摘要验收。

### 道具与场景的可读文字

正式机的 `runs/.dispatch/scheduler.json` 启用 `readableTextReview` 后，首次登记的版本 2 正式派单把开关和目标语言写入原始快照。改组和续跑读同一份快照。以下步骤用于带该标记的 scene 和 prop。

1. 查原帧、描述和上下文，逐处识别有剧情意义的可读文字。译文沿用本剧已确定的译名，核对金额、单位、否定、称呼和语气。标牌与纸面都用目标语言；剧情没有题字的场景保留空间与材质。把物件、构图、年代、光线等写入设计文件，逐字文案单独填写。
2. 初稿和每次重绘用 `group-prompt PROJECT_ID INPUT_ID design.txt --text-review plan.json --json`。plan 包含原始派单的 `targetLanguage`、实际查过的镜头及依据 `sourceReview`、译文的语言和剧情核对依据 `languageReview`、以及 `texts` 数组。每处填写唯一 `placement`、`sourceLanguage`、`sourceText`、`targetText`。原样保留且写法适合目标语言的专名或编号可填写 `invariantReason`。同一文字系统的不同语言也须按语义核对。无剧情文字时填 `texts: []`；若来源引文完全出自画外，按原文在 `offscreenQuotes` 逐处填写依据。有字但派单缺语言时，回查派单资料，保留这一组的待核原因。
3. 用完整提示词出图，再执行 `record-generation PROJECT_ID INPUT_ID GENERATION_ID image.png`。放大打开这份 PNG，独立抄录所有要读的字。用返回的 `inputId`、`generationId`、`sha256` 填写实图验收文件，包含 `targetLanguage`、位置到实图文字的映射 `observedTexts`、其他多出的可读文字数组 `extraReadableText`、语言核对布尔值 `matchesLanguage`、清晰可读布尔值 `legible`、实际所见的 `observation` 和 `decision`。通过填 `approved`，发现错漏填 `rejected` 并如实抄录。无字的实图填空映射和空数组。执行 `accept-group PROJECT_ID INPUT_ID image.png --text-review visual.json --no-deliver`。失败的实图重新走步骤 2；合格图按原派单回传流程核对回执。命令均使用本轮正式派单限定前缀。

### 群像出图与验收

#### 群像的目标市场造型

正式部署的 `runs/.dispatch/scheduler.json` 可启用 `groupMarketReview: true`。只在首次登记新版正式派单时写入原始快照，调度唤回、断线和改组后的项目窗口继续读原始快照。取材项带此标记、主体为群像、`costumeLocalization=auto` 且有目标国家时使用以下规则。目标语言独立于选角和穿搭。

1. 初稿与重绘均在 `--costume-review` 添加 `marketLook`。填派单的 `targetCountry`、目标市场对应的故事年代 `era`、本场身份和动作 `storyRole`、有区别的演员选角 `casting`、可见发式与妆容 `hairMakeup`、符合时代和身份的搭配依据 `wardrobeBasis`。实际穿搭仍按原格式写在 `outfit` 和分工 `cohorts`。跨地域时以目标市场同年代为先。原帧和原片衣着说明供查证，由具体剧情判断哪些要保留。选角结合人物的年龄、职业与戏份，避免用五官判断国籍。
2. 按现有 `sourceAssessment` 核定用途。若原服只是画面里碰巧穿着，按证据将对应品类改为 `free`，清除无依据的锁定并写明 `resolution`。`marketLook.keepReasons` 以最终的每项 `mustKeep`、`requiredPieces` 的衣件值及非 `free` 的品类值作键。每项包含 `source`（`project` 或 `story`）、`reference`（项目指定原文或具体戏份）及 `reason`（换掉会影响什么）；没有必留项填 `{}`。寿宴须正式着装可由仪式佐证，原片出现旗袍本身不足以要求新图保留旗袍。
3. 核对本剧人物表和镜头，`marketLook.knownPeople` 填实际入画的已定脸 personId 列表，纯群演填 `[]`。执行窗口附上提示词列出的每一张正式参考图，初稿和重绘复用同一张脸。记录中只收应入画者。
4. 打开本稿 PNG 与参考图，在原有 `groupVisual` 里增加 `marketLook`。填 `targetCountry`、实际看到的 `casting`、`hairMakeup`、`wardrobe`，以及总体是否符合本稿设计的布尔值 `matchesDesign`。在 `knownFaces` 按入画 personId 填 `sha256`（参考图摘要）和 `observation`（站位、可见的同脸细节）；纯群演填 `{}`。实图不符时记录并重绘。人数、服饰品类和剧情必留色按原有群像要求同时核对。

#### 群像构图与人数

- `group-inputs` 对已识别的群像显示 `layout=groupPortrait`。平台的角色子字段 `character.subjectKind` 区分 group 和 individual。同一演员跨集关联的多个资产仍可交付单人设定图。新轮次只要有成员缺字段，清单就显示 `subjectReviewNeeded`。执行窗口核对全组名称、简介和原帧，必要时查邻镜，在服饰预检填 `subjectKind`（`individual` 或 `group`）及 `subjectEvidence`。文字取材路径记下视频查证结果。已标明的成员若与结论矛盾，重新核对分组。首次发号后按该组已核定主体恢复版式。
- 设计文件写众人如何在浅色背景前横向站成近似一排，留出每张脸；全员正脸、平视镜头、双臂自然下垂。撤掉设计或附加指令里的转头、手势和剧情互动。原片的坐席、通道和主角用于辨认身份，取景改用站立群像。参考图仅提供构图，成员数量、性别、时代和服装采用本组证据。执行窗口将队列生成的完整提示词原样发给图像服务。群像的设计和服饰预检都不能沿用单人模板中的头像区、分栏或旋转展示。群像不套用单人正脸；若有剧情指定的成员，由窗口核对其辨识特征。
- 启用服饰品类的轮次保留来源裁定。群体穿搭不同且须分别核对时，在 `--costume-review` 的 `cohorts` 中以角色分工为键，为每项填 `category`、`outfit`；总 `outfit` 按相同顺序写成「分工：穿搭；分工：穿搭」。原帧同时包含不同衣件时，用逐成员的 `sourceAssessment` 说明哪些限定适用于整体，哪些只属于其中一类人。
- 制图前按原帧、邻镜或剧情确认同一画面的主体人数，能确定时在服饰预检填 `expectedPeopleCount` 和 `peopleCountEvidence`。组内关联资产数用于核对跨集成员，不作为人数。来源只能确认多人时写明能辨认的范围。初稿和重绘沿用已核定的人数。
- 打开本次 PNG，在原有 `--face-review` 中填写 `groupVisual` 的 `peopleCount`、`singleFrame`、`eachPersonOnce`、`composition`、`standingRow`、`allFacingCamera` 和 `atRest`，在 `composition` 记录实际人数、每人的正脸朝向和静立姿态。任何成员侧目、鞠躬或做手势都要退回。多视图、独立头像区或重复人像须重绘。服饰品类验收在 `costumeVisual.ensemble` 记录同框可见结构；若设计使用 `cohorts`，在 `costumeVisual.cohorts` 中用同样的分工逐项记录实际品类和可见穿搭。沿用本稿的生成编号、PNG 摘要和派单回读。

### 测试分支的断线回归与选脸缓存

旧正式轮次在平台为状态 3、本机缺开工回执时，调度先只读核对原项目、轮次和本机执行窗口。原领取凭证能回读本轮归属，或平台明确返回本轮无人持有领取凭证且本机保存了与已交项匹配的直接上传回执及核验记录时，唤回原窗口。窗口用 `start --no-deliver` 恢复回执，先核对已交项和成员主图，再用 `resume-uploads` 对账在途上传，按派单只交剩余项。标记、派工预留及仅从平台重建的回执均不足以确认归属。无归属证明、归属接口不可用或持有人已变时，转入 `waitingForStartOwner`，其他项目照常扫描。

选脸索引、联系表和候选缓存按项目及轮次保存在 `face-cache`；已选原图、人物绑定及定脸继续保存在项目的人物目录。Windows 可直接打开 `face-options` 返回的联系表路径，换装或续跑沿用同一人物记录。

Windows 续选旧轮时，`face-options` 和 `face-choice` 会读取原目录版本及已看候选页。目录版本、页码和本页素材键完全一致即可沿用上次查看记录。目录更新后按新版本查看。

恢复旧轮时，原窗口用 `start` 核对平台全部已交项、成员主图及本地回执。此后每次交付回读该代表项和该组全部成员，失败时保留待核记录，下次先对账。只查某一批可用 `verify-uploads PROJECT_ID RUN_ID --asset REP_A --asset REP_B`。批次通过以 `batchVerified` 表示。结轮运行不带 `--asset` 的 `verify-uploads`，全轮一致后才写入完成回执。

测试轮次的服饰预检结合款式描述识别连身晚礼服。英文着装要求中的颜色按具体衣件核对，执行窗口可使用对应中英文色名描述裙身，另记腰带、披肩等配饰。初稿、重绘和实际 PNG 使用本组同一颜色约束。

同一句明确指定多件衣服时，把每件衣服的颜色分别写进穿搭和实际观察。省略配饰的描述保留前面已指定的服色。“任选其一”的配色按本组实际剧情裁定。
