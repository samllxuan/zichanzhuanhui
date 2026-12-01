# 平台接口与交付

本文采用测试服对接说明 2026-11-25（67f7cbe）。以工作区配置的 HTTPS API 根路径（含 /api/open/v1）和授权凭据访问平台。平台 API 使用 Authorization Bearer，请求写入带 X-Operator；下载平台返回的媒体 URL 时单独请求，不转发凭据。

| 请求（相对 API 根路径） | 用途 |
| --- | --- |
| GET /projects | 按游标遍历平台 Key 可见的各组织项目。repaintStatus 0 为未发起，1 为待领取，3 为处理中，2 为已转绘。 |
| GET /projects/{projectId} | 核对项目、创作目标和 repaintTask 的 runId、status、交付信息。runId 由平台提供。派单原图为未完成任务项的 inputUrl。通过同一项的 assetId 回传，用项目详情该项的 done、variantId 和 currentVariantId 核验。 |
| GET /repaint/projects/{projectId} | 直接取本轮清单。关联组使用清单中的代表 assetId 交付一次。 |
| GET /projects/{projectId}/episodes | 按 episodeId 或 episodeNumber 匹配分集。sourceVideo.url 是原片，sourceVideo.previewUrl 是转码预览。 |
| PATCH /projects/{projectId} | 开工时提交 repaintStatus 为 3 和本轮 runId；核验响应中的 status 和 runId。 |
| GET /projects/{projectId}/assets?types=character,scene,prop | 每页 limit=200，传回 nextCursor 直至为空。按 assetId 去重，读取 sourceImage、primaryImage。重复记录内容有变化时重新读取。 |
| GET /projects/{projectId}/assets/{assetId} | 取角色详情、候选帧或原片视频等核对信息，上传前核对原片版本、当前主图和关联成员。 |
| POST /repaint/projects/{projectId}/runs/{runId}/assets/{assetId}/candidates?setAsPrimary=true | 平台派单使用平台 Key，携带 X-Operator，按同一任务项上传 PNG。核对 done 为 true，variantId、currentVariantId 与回执一致。接口支持 PNG、JPEG、WebP、GIF，Content-Type 与实际内容匹配，单图上限 10 MiB。工作区定妆成品使用 PNG。 |
| POST /projects/{projectId}/assets/{assetId}/candidates?setAsPrimary=true | 仅供单独取得组织 Key 授权的普通资产操作。平台 Key 的派单使用上一行的轮次接口。 |

先打开本项原图，与同一项的 description、character、scene、effectiveEra 一起核对目标和视觉特征。图文对照仍无法判断时取 episodeSourceVideo.url，复用本轮缓存的分集原片。refShot 是从 1 开始的原片镜号，refTime 是从片头起算的秒数，0 有效。先看参考时间前后的短片段，仍无法确认才扩大范围，记录实际采用时间。缺少来源时用分集接口按集匹配 sourceVideo.url，或补查资产详情。视频与图片下载均不转发平台 Key。链接过期后重新取详情刷新。最后一项成功后由平台自动切换到状态 2，回读项目清单和项目列表确认。

## 从资产到平台定妆

1. 本轮任务成员走队列脚本 deliver。上传前同时检查任务成员、实际联动范围、允许类型、排除名单及本轮快照。任何受影响成员未定妆、被排除、归属另一张图或无法核实，暂停这次写入并记录原因。用户未要求调整的平台关联保持现状。
2. 在授权范围内，清单外的独立资产、以及用户明确要求重跑的已完成项目，使用平台支持的普通单资产候选接口。已完成项目保留原平台状态，使用独立的本地执行编号。开工时的主图若被清空，跳过写入；主图或原片版本变更，先核对现状。对返回冲突、限流、响应丢失或 candidateSaved 的请求，先查当前主图和候选、核对回执，再决定是否重试。清单外写入被拒绝时保留本地成品并报告。
3. 每次回读的资产主图 variantId 应与本次上传回执一致；检查所有受联动影响的成员。续跑时用 assetId、当前轮次、原片版本、成图摘要、有效回执和实际主图判断是否已经完成。同一组的其他成员可保存关联记录；每个派单代表只提交一次。
4. 结束时重新读取全量台账，核对每个允许类型的入选资产均有输出或明确的未交付原因。逐项核对原片文件、设定图相对路径、有效回执及生效主图；单独列出跳过或排除的资产。平台状态 2 仅表示平台轮次结束，全部入选资产完成核对后才报告整项目完成。

交付 JSON 顶层记录 projectId、platformRunId、独立执行编号、assets、skipped。每条入选资产记录 assetId、type、episodeNumber、name、groupId、groupStatus、sourceImageUrl、inputVariantId（如有）、imagePath；人物额外记录 personId、castRole、roleSource 和 roleEvidence。已上传项补充 variantId、primaryImageUrl，并在本地回执记录图片 SHA-256。暂定项保留 groupEvidence，跳过或未交付项记录原因。同组资产共享同一个 imagePath。

## 平台 Key 建组、拆组与结轮后补关联

v1 对接文档第 7 节规定，两项写操作都在 `/api/open/v1` 下，通过平台 Key 和 `X-Operator` 鉴权，无需传 `runId`。

| 操作 | 方法与相对路径 | 核验 |
| --- | --- | --- |
| 建组 | `POST /projects/{projectId}/asset-links`，正文为 `{"groups":[{"assetIds":["A","B"]}],"dryRun":true}`。预检通过后将 `dryRun` 改为 `false`。 | 核对 `linked`、`skipped`、`movedFrom` 和 `propagatedAssetIds`，再从各成员详情回读组号、成员和主图。 |
| 移出成员 | `DELETE /projects/{projectId}/asset-links/{assetId}` | 回读该成员及原组其他成员。原组只剩一个成员时，对外显示为未关联。 |

按第 7.0 节，状态 1 或 3 时，修改涉及尚未交付的清单成员可能返回 `409 REPAINT_LINK_CONFLICT`。按原清单和已核实的联动范围交付后再补关联。结轮后的关系变更保留既有主图、轮次快照和交付回执。

2026-11-26 13:55（北京时间）在 14553 测试服实测。「测试1125-1」已结束轮次中的第 5、6 集「荒漠公路」预检、建组和拆组均返回 HTTP 200。建组后从两条资产分别回读，均属于同一组。测试结束时已拆回独立状态。全程核对了两条资产的主图版本、状态 2、原轮次 ID 及全部 65 项的成员快照和历史交付回执。网页 `/workflow` 先前返回的 401 仅适用于网页登录鉴权。
