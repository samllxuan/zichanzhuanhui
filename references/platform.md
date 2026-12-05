# 平台接口与交付

本文的测试服派单与修图接口以 2026-12-01 修订 2 为准。以工作区配置的 HTTPS API 根路径（含 /api/open/v1）和授权凭据访问平台。平台 API 使用 Authorization Bearer，写操作带 X-Operator。下载媒体时单独请求。

| 请求（相对 API 根路径） | 用途 |
| --- | --- |
| GET /projects | 按游标遍历平台 Key 可见的各组织项目。repaintStatus 0 为未发起，1 为待领取，4 为已领取，3 为处理中，2 为已转绘。 |
| GET /projects/{projectId} | 核对项目、创作目标和 repaintTask 的 runId、status、交付信息。runId 由平台提供。派单原图为未完成任务项的 inputUrl。通过同一项的 assetId 回传，用项目详情该项的 done、variantId 和 currentVariantId 核验。 |
| GET /repaint/projects/{projectId} | 直接取本轮清单。关联组使用清单中的代表 assetId 交付一次。 |
| GET、POST /repaint/projects/{projectId}/runs | 测试服状态 0 时先 GET 预览，核对每个 linkGroupId、assetId、memberIds 和单项。向同一路径 POST 刚核验的 token，保存 runId 并回读项目详情。 |
| GET /projects/{projectId}/episodes | 按 episodeId 或 episodeNumber 匹配分集。sourceVideo.url 是原片，sourceVideo.previewUrl 是转码预览。 |
| POST、GET /repaint/projects/{projectId}/runs/{runId}/claim | 正式服和测试服的领取 POST 携带已持久保存的 UUID v4 作为 Idempotency-Key，GET 携带 X-Repaint-Claim-Token 核对 owned、status。状态 4 的持证回读同时返回 manifestToken。 |
| PATCH /projects/{projectId} | 提交 repaintStatus 为 3 和当前 runId。持证轮次同时携带领取凭证和刚核验清单的 manifestToken，回读状态、轮次和归属。首次交付携带该轮的领取凭证。 |
| GET /projects/{projectId}/assets?types=character,scene,prop | 每页 limit=200，传回 nextCursor 直至为空。按 assetId 去重，读取 sourceImage、primaryImage。重复记录内容有变化时重新读取。 |
| GET /projects/{projectId}/assets/{assetId} | 取角色详情、候选帧或原片视频等核对信息，上传前核对原片版本、当前主图和关联成员。 |
| POST /repaint/projects/{projectId}/runs/{runId}/assets/{assetId}/candidates?setAsPrimary=true | 平台派单使用平台 Key，携带 X-Operator，按同一任务项上传 PNG。核对 done 为 true，variantId、currentVariantId 与回执一致。接口支持 PNG、JPEG、WebP、GIF，Content-Type 与实际内容匹配，单图上限 10 MiB。工作区定妆成品使用验收通过的无额外标注 PNG。映射文件的 imagePath、成品包和平台主图指向同一份图片内容。 |
| GET、POST /projects/{projectId}/assets/{assetId}/candidates | 测试服结轮后，使用平台 Key 修图前先 GET 保存 correctionToken、轮次、主图版本和成员。上传修正版设主图时携带原 X-Repaint-Correction-Token；409 时保留冲突供核对。普通派单走带 runId 的地址。 |

先打开本项原图，与同一项的 description、character、scene、effectiveEra 一起核对目标和视觉特征。图文对照仍无法判断时取 episodeSourceVideo.url，复用本轮缓存的分集原片。refShot 是从 1 开始的原片镜号，refTime 是从片头起算的秒数，0 有效。先看参考时间前后的短片段，仍无法确认才扩大范围，记录实际采用时间。缺少来源时用分集接口按集匹配 sourceVideo.url，或补查资产详情。视频与图片下载均不转发平台 Key。链接过期后重新取详情刷新。最后一项成功后由平台自动切换到状态 2，回读项目清单和项目列表确认。

## 从资产到平台定妆

1. 本轮任务成员走队列脚本 deliver。上传前同时检查任务成员、实际联动范围、允许类型、排除名单及本轮快照。任何受影响成员未定妆、被排除、归属另一张图或无法核实，暂停这次写入并记录原因。用户未要求调整的平台关联保持现状。
2. 在授权范围内，清单外的独立资产、以及用户明确要求重跑的已完成项目，使用平台支持的普通单资产候选接口。已完成项目保留原平台状态，使用独立的本地执行编号。开工时的主图若被清空，跳过写入；主图或原片版本变更，先核对现状。对返回冲突、限流、响应丢失或 candidateSaved 的请求，先查当前主图和候选、核对回执，再决定是否重试。清单外写入被拒绝时保留本地成品并报告。
3. 每次回读的资产主图 variantId 应与本次上传回执一致；检查所有受联动影响的成员。续跑时用 assetId、当前轮次、原片版本、成图摘要、有效回执和实际主图判断是否已经完成。同一组的其他成员可保存关联记录；每个派单代表只提交一次。
4. 结束时重新读取全量台账，核对每个允许类型的入选资产均有输出或明确的未交付原因。逐项核对原片文件、设定图相对路径、有效回执及生效主图；单独列出跳过或排除的资产。平台状态 2 仅表示平台轮次结束，全部入选资产完成核对后才报告整项目完成。

交付 JSON 顶层记录 projectId、platformRunId、独立执行编号、assets、skipped。每条入选资产记录 assetId、type、episodeNumber、name、groupId、groupStatus、sourceImageUrl、inputVariantId（如有）、imagePath；人物额外记录 personId、castRole、roleSource 和 roleEvidence。已上传项补充 variantId、primaryImageUrl，并在本地回执记录图片 SHA-256。暂定项保留 groupEvidence，跳过或未交付项记录原因。同组资产共享同一个 imagePath。

### 图像生成模型记录

在项目根目录使用 `.venv\Scripts\python.exe -X utf8 scripts\repaint_image_model.py record RUN_DIR IMAGE --tool TOOL`。RUN_DIR 是本轮目录，IMAGE 是刚保存的实际成图路径，TOOL 是本次使用的图像生成工具。脚本按图片 SHA-256 保存到本轮的 `image-models/`，保留每次重绘及最终采用版本的记录。

- 本次图像生成响应披露了模型标识时，传 `--model MODEL --source generation-response --reference "调用标识及响应字段名"`，按返回原文记录。动态别名仅表示服务披露了该别名。若从本次成图的生成元数据读取，使用 `--source image-metadata`，并写明字段位置。
- 若 PNG 的 C2PA 生成信息只写了 `gpt-image`，传 `--family gpt-image --source image-metadata --reference "C2PA actions.softwareAgent.version"`。服务和成图都未披露型号时，保留工具名及可用的调用标识，`modelId` 留空。若本次请求显式指定了图像模型，可另传 `--requested MODEL`。执行对话的模型和工具文档里的默认值不能作为本张图的生成依据。
- 清单定稿后、制作交付 ZIP 前，运行 `.venv\Scripts\python.exe -X utf8 scripts\repaint_image_model.py attach RUN_DIR\asset-map.json`。它按实际入选文件的摘要将记录复制到每条资产。归档时使用这份清单。若出现 `unrecorded`，检查该图的生成记录；无法取得历史证据时保留该状态。已登记但服务未披露具体版本的图标为 `version-undisclosed`。

### 派单回传超时与回执恢复

`deliver` 在发送前记录成图路径、SHA-256、原图和主图版本、候选版本及关联成员。同一资产串行交付。响应丢失时先回读任务和资产详情。平台已完成且主图版本吻合时，已有回执能直接核对；原始应答丢失时，下载实际主图，校验其字节摘要，并将补建的核对记录标记为 `recoveredFromReadback`。

仅在本轮仍处理中、没有已保存回执、主图和候选清单等仍与发送前一致时，自动补传同一份成图。每项每轮最多自动上传 10 次，含首次上传；续跑沿用已记录的次数。传输异常后，两次回读间的退避最长为 60 秒。平台明确限流时按 Retry-After 延后。出现 candidateSaved、版本或成员变化、成图内容不一致等情况时保留该项待核，其他项可继续。待核记录在本轮 `upload-pending` 下，通过后归档到 `upload-verified`；上传回执沿用 `upload-acks`。结轮核验逐项比对派单、回执、当前主图及原分组和成员。

## 平台 Key 建组、拆组与结轮后补关联

关联写操作位于 `/api/open/v1` 下，使用平台 Key 和 `X-Operator`。派单前或结轮后使用下表的请求。修改待接单清单时，按下文另带当前 `runId`。

| 操作 | 方法与相对路径 | 核验 |
| --- | --- | --- |
| 建组 | `POST /projects/{projectId}/asset-links`，正文为 `{"groups":[{"assetIds":["A","B"]}],"dryRun":true}`。预检通过后将 `dryRun` 改为 `false`。 | 核对 `linked`、`skipped`、`movedFrom` 和 `propagatedAssetIds`，再从各成员详情回读组号、成员和主图。 |
| 移出成员 | `DELETE /projects/{projectId}/asset-links/{assetId}` | 回读该成员及原组其他成员。原组只剩一个成员时，对外显示为未关联。 |

平台根据分组生成交付清单，同组向代表资产交付一次。两套环境的平台 Key 文档第 5 节支持在领取后的状态 4、零交付时持 X-Repaint-Claim-Token 调用 `POST /projects/{projectId}/asset-links`，正文含当前 `runId`、`groups` 和 `dryRun`。每批最多 50 组，每组 2–200 个成员。先预检预计数量和成员，正式提交后从回执读取有效的 `runId`，供下一批或开工使用。响应丢失时用原 `runId` 和原批次重试。拆组用 DELETE 和成员自己的 ID，请求头同时携带领取凭证和 X-Repaint-Run-Id。改组后的轮次继承该凭证。各成员保留既有主图。状态 3 的待交付成员仍冻结，结轮后可按授权补关联。见[派单前准备](schedule.md#派单前准备)。

测试服全流程在关联回读后核对派单预览并自动创建轮次。`readyForDispatch` 表示关联已核验，`dispatch.runId` 对应已在平台回读的派单。组号、成员集合、单项或实际清单不符时暂停该项目的派单或开工。关联、派单和结轮修图的接口约定见[测试服文档](https://local.zhihuixing.cc:14553/api/open/guide/video?scope=repaint)。

结轮后补关联时，在当前项目保存修改前后的成员与主图版本，并回读本轮的交付回执及数量。
