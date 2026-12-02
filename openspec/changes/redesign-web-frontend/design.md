# Technical Design: Redesign Emosonic Web Frontend

## Context

以 `master@2234cd3ce5920602b0ccbc9eff1e536d2f43be16` 为源码核查基线。Web 端沿用 Flask + Jinja2 MPA、Bootstrap 5.3 和原生 JS。基线中的播放器与控制台仍有协议选择逻辑。本设计将两个网页入口与浏览器初始化数据统一为 `strict_v2`。目标部署的实际配置、就绪状态和真实设备能力仍待核实。

已确认可复用的源码（实施前按当前 HEAD 复核）：

| 现有位置 | 复用点 |
| --- | --- |
| `static/js/emo_strict_v2_client.js` | `PlayerOwnerLock`（Web Locks 或租约）、`StrictV2Client`、队列校验、游标、重连 |
| `templates/player_strict_v2.html` | `addTrack`、`runQueueMutation`、`ensureContext`、`syncAuthorityQueue`、`playIndex`、`safePlay`、`applyContext`、`applyControl` |
| `templates/control_strict_v2.html` | `sendControl`、`prepareInitialQueue`、`startBroadcast`、`renderContext`、`projectedPosition`、已有 capability 与意图处理 |
| `emo/strict_v2_contract.py`、`emo/ws.py`、`emo/ws_store.py` | `queue.playItem` 可选 `queueSongIds`、replacement queue 暂存与权威反馈提交；`listUserPlaybackContexts`、`getPlaybackContextWithDeviceStates` 等只读接口 |
| `frontend/__init__.py` | `_emo_browser_bootstrap`、`_player_track_payload`、`_player_query_limit`、`/player/search`、`/player/track-meta`、现有登录与管理员装饰器；在 `getDeviceMonitorRows` 接入 V2 注册身份与 Context 读接口 |
| `api/playlists.py`、`db_layer/playlists.py` | `create_playlist`/`update_playlist`/`delete_playlist` 现有业务、`Playlist.tracks` 有序 CSV、`add`/`remove_at_indexes`/`clear` |
| `recommend.py`、`mood_scene_playlist_service.py` | `non_recommended_playlist_where`、`non_system_mood_scene_playlist_where`、`is_system_mood_scene_playlist`、今日场景与保存副本 |
| `natural_language_track_search.py`、`similar_tracks.py` | `search_tracks_by_natural_language`、`get_similar_tracks` |
| `recommendations.html` | 已有 `AbortController`、`loadSequence`、`saveAgentArtist`（`emosonic.recommendationAgent.listenLater`）以及入门歌单/点歌板逻辑 |
| `metadata_budget.py`、`track_metadata_background.py`、`track_metadata_quality.py` | `MetadataBudget.snapshot`、`budget_is_configured`、`has_semantic_track_metadata`；使用现有预算配置解析 |
| `layout.html`、`static/js/supysonic.js` | `getLanguage`、`i18nText`、主题存储、Bootstrap 组件 |

## Goals / Non-Goals

- 网页播放、远控及设备监控仅使用 `strict_v2`。复用已有权限、服务端就绪判定、能力协商和部署方式，提供网页听歌、歌单、设备协同、智能发现与管理操作。
- 跨标签操作不打断主播放器中不应被改变的音频；用户主动替换队列/立即播放本来就可能切歌。
- MPA 的网页播放器依赖所在文档存活；不引入 SPA/PJAX/隐藏 iframe/Service Worker 音频引擎，不保证同标签离开页面、刷新或关闭后的连续播放。控制其他在线设备仍由 `/control` 和现有协议完成。
- 不为单一测试桩、新的视觉样式或可选浏览器 API 引入通用架构。本文所列范围以 `proposal.md` 的 Deferred / Optional 为准。

## Decisions

### Decision 1: 单通道点播桥与明确的冷启动边界

在公共 JS（优先 `supysonic.js`，确有需要可为点播桥单独文件）中提供小型 `EmosonicPlayerDispatch`；统一使用同源 `BroadcastChannel('emosonic.webPlayer.dispatch.v1')`。已有 `PlayerOwnerLock` 是唯一所有权依据，不新增 localStorage ping/ack、独立租约、heartbeat、注册或持久消息队列。不假设 Web Locks 路径会写租约心跳。

- 登录后的 `/player` 使用 `player_strict_v2.html`，以 `player` 角色注册；`/control` 使用 `control_strict_v2.html`，以 `controller` 角色注册。两者共用的 `_emo_browser_bootstrap()` 固定声明 `strict_v2`，沿用会话身份、CSRF、端点和现有可选 profile 配置。网页路由移除协议选择分支、切换链接和查询参数覆写；带历史参数的书签仍进入相应的 V2 入口。
- 服务端按有效 core readiness 向网页提供可用状态。未就绪时，两个入口说明原因，点播、入队和远控操作禁用，不发起实时命令；歌单等浏览功能照常可用。就绪后由各听歌页面传递当前登录账号标识及 `url_for` 生成的路径；注册完成后按当前角色、协商能力与目标状态启用具体操作。
- 先发送不改变播放状态的轻量探测；仅拥有锁且身份匹配的播放器响应其就绪/忙碌状态。已存在但未就绪或正在准备 Handoff 的主播放器不被当作不存在。确认可执行后，发送包含 `requestId`、账号标识、操作和曲目/歌单引用的单次意图；播放器在现有串行入口内执行，返回对应结果，发送页只在实际完成后提示成功。
- 通过短生命周期的请求 ID 关联回复、合并同一请求的重复接收；不新增持久幂等表、跨页面可靠消息服务或自动重试链。接收时验证账号、当前所有权、连接与协议能力；不信任发送页附带的曲目元数据/URL 或歌单权限。由播放器通过现有登录态请求获取曲目或经授权歌单列表。锁丢失或账号不一致时停止处理，沿用原有断连/恢复路径并防止旧 owner 继续发命令。登出和切换账号不得复用旧账号的待消费意图。
- 探测无回复不等于无 owner：尚未发出变更请求时允许进入独立冷启动候选 `/player?playTrack=<id>`、`?enqueueTrack=<id>`、`?playPlaylist=<id>`，由原有锁决定能否消费。若浏览器不允许自动开新页，提供用户明确点击的打开播放器链接；不导航或刷新已有 owner。候选未取得锁只显示“播放器已在其他标签页运行”，不得执行/抢占；保留可操作的回到播放器/重新发起入口。只有取得锁、连接就绪、身份与资源校验通过后消费；恢复原有 Context 后再执行，成功或明确拒绝后用 `history.replaceState` 清除点播参数，已发出但结果未知也清除自动执行参数、展示需核对的状态，避免刷新自动重放。
- 区分 **已执行 / 明确失败 / 结果未知**；命令已发出但 ACK 超时、断线时不自动重新发送或用 URL 重放。浏览器阻止起播时展示曲目已就绪、等待用户点击，不能报告正在播放。无法使用 BroadcastChannel 时退化为显式打开播放器/手动执行，仍由现有锁保护；不再建兼容通信总线。
- 支持直接访问 `/player` 控制本机播放器（无播放时也可打开）、直接访问 `/control` 控制其他设备。导航旁提示保留独立播放器标签页可跨页不中断；不把网页端点播默认重定向到某个远端设备。

### Decision 2: 队列编辑复用权威操作，UI 不维护第二份 canonical state

- 复用 `runQueueMutation()` 串行执行所有新增队列操作、`ensureContext()` 与 `syncAuthorityQueue()` 同步、`playIndex()` / `safePlay()` 播放、`applyContext()` 恢复。延续 `baseQueueRevision`、`baseControlVersion`、authority、epoch 等现有约束。既有 `addTrack()` 拒绝重复、Follow/Broadcast 与 Handoff 的限制不得被新入口绕过；重用或集中必要的现有门禁，执行时重新核对，而不是仅依赖 disabled UI。
- strict_v2 播放队列有效曲目 ID 互异且最多 1000 项；普通持久歌单的重复项/顺序不改变。派发歌单或批量追加时保序去重，选择曲目映射到去重后索引，超限给出明确提示，不静默截断或建立第二套播放队列。
- 删除非当前曲目或重新排序时保持当前 trackId、播放/暂停状态及位置，重算索引且不重载音频。删除当前曲目时选择原位置的下一首；若删最后一首但仍有曲目，选择剩余最后一首；延续原播放/暂停状态，空队列按既有 close/idle 语义处理。追加/移除/排序/替换遵守现有 canonical 规则，提交失败或状态不明时刷新权威状态并与音频一致，不用未经确认的本地队列覆盖服务端。已有 stale_version 恢复仅在能证明仍适用时使用；不盲目重放相对索引操作。
- UI 保留音频元素、封面/曲目信息、播放暂停、上一首/下一首、进度/音量、队列与搜索；折叠协议诊断（含原有验收字段）而非移除。拖动进度时暂缓 `timeupdate` 对滑块的写入，释放/取消后恢复；进度和音量键盘操作可用；断线状态、自动播放受限通过已有机制提示。手机端控制区可见且不挡内容，不承诺常驻全站播放栏。
- 保留已有可操作性测试所依赖的稳定 ID（如 `#strict-connection-state`、`#strict-context-state`、`#strict-follow-state`、`#strict-broadcast-state`、`#strict-handoff-state`、`#strict-player-audio`、`#strict-player-queue`、`#strict-search`、`#strict-search-button`、`#strict-search-results`、`#strict-control-connection`）及 `window.__emoStrictV2Acceptance` 的验收含义。保留原先搜索结果首个加入队列按钮等有意义的兼容点；若抽离脚本，更新 `web_player_handoff_harness.js` 加载实际脚本及必要 DOM 桩。生产代码不为测试要求单内联脚本，不对保证存在的 DOM 全量判空。

### Decision 3: 复用 Bootstrap、主题与语言机制

`layout.html` 已有语言引导；将主题读取和语言初始化在首屏绘制前集中完成（必要时先设 documentElement，再同步 body 以兼容现有选择器），共享同一解析规则，保留 `getLanguage`、`i18nText`、存储键与系统偏好。语言变更用一次现有处理流程和 `emosonic:language-change` 事件通知动态文本更新，不重复启动播放、请求、订阅或刷新整个 Agent 会话。

- 主导航 6 项听歌入口，管理员下拉按已有 `request.user.admin` 与 `mount_emosonic` 展示，`url_for` 保留实际路由；首页同样区分角色。实际 `/user/me`、`/user`、`/folder`、`/share/track/<token>` 等路径以已注册 endpoint 为准。
- 优先 Bootstrap 现有语义变量与状态色，补齐实际不适配的自定义样式；恢复 `.table-responsive` 的横向滚动，避免裁切菜单/操作；不引入完整新设计 token 或图标系统。不强行提高所有 modal z-index，用 Bootstrap 层级和滚动布局解决实际遮挡。仅确认弹窗处理 `data-href`/目标表单，编程式或非确认 modal 安全跳过。
- 将两个 `strict_v2` 网页入口的 Socket.IO 4.7.5 CDN 引用换为同源静态资源，核对发布来源、版本与许可，验证 wheel/sdist 或现有部署包中的资源可访问。

### Decision 4: 局部刷新及现有设备协同契约

- `/control` 将进度投影/时间文本、状态与选中曲目高亮、设备及队列结构分开。`playback.update` 不应重建未变化的队列，只有 Context 或 queueRevision/实际队列变化时重绘；currentIndex/trackId 变化独立更新高亮/曲目信息，封面 URL 不变则不重载。延续现有异步 selection/render generation 防止旧选择覆盖新选择，拖拽期间不回弹。远程 seek 使用现有 `player.seek`、当前目标/游标与能力门禁，禁止在协议未就绪/不允许时直接改写状态。
- 群播允许在现有 `startBroadcast()` 的可用参与者范围内勾选目标，排除 authority，保存当前选择而非每次刷新全选；沿用 `intentId`、已有 capability、准备/反馈与恢复。不能绕过 follower 发起约束、Handoff、effectiveAt/活动 Broadcast 的协议边界。
- 普通远控替换并点播复用 `specs/2026-11-24-remote-queue-replacement.md`。基线已含 `queue.playItem` 可选 `queueSongIds` schema、`ws.py` 的 replacement 参数传递和 `ws_store.py` 的暂存/提交逻辑；Web 控制台尚需接入，不改这些 wire 语义。目标必须是选定的同用户在线 authority、可用 Context、`canPlay`、当前 `baseQueueRevision`/`baseControlVersion`、无冲突准备/控制事务，发送有序互异 1–1000 ID 和合法 `queueIndex`。无 Context 时仅走已有可用的 context prepare/ensure 流程，失败则告知用户，不自建 Context 协议。ACK 仅代表已接受；等待对应 authority `remoteCommand committed` 及 canonical 队列/索引/版本核对后才显示成功。失败、超时、断线、重启不将候选队列视为已提交；结果未知刷新状态，不丢字段重试旧队列。注册 2.9.0 与 `canPlay` 不能单独证明支持该增补；仅为部署中已确认保序兼容的目标开放（可用现有能力/部署约束；无可靠识别时明确兼容性提示并保守关闭，待真实设备核查，不新建 capability）。不提供远端追加、插队、任意调序或改写群播队列。对支持端做端到端验收，缺少真实客户端时只记录服务端/浏览器已测范围，不声称全部远端可用。
- `/devices` 的页面与数据端点均保留管理员门禁。设备列表、计数和详情统一取自 V2 注册身份和 V2 Context/设备反馈，按 user、clientId/deviceSessionId 及明确绑定匹配，区分 canonical authority 队列、设备反馈、Follow/Broadcast 及 stale/offline 状态。已注册但未绑定 Context 的设备显示无上下文；V2 查询成功且无设备时显示空状态。只读聚合，不新增持久缓存或推送协议。卡片事件委托一次绑定，保留当前选择、避免旧请求覆盖新选择，刷新异常保持最后有效数据并显示不可用/过期。直达 `/control` 时仅预选当前登录账号可控制且身份匹配的目标。

### Decision 5: 歌单与现有智能能力仅做薄适配

- Web 读权限统一（列表、详情、导出、播放列表解析及新增读入口）：拥有者、公开歌单、管理员（与已有 `getPlaylist` 读策略一致）；普通用户不得读取他人私有歌单；普通首页仍只列自己的普通歌单及他人的公开歌单，不额外枚举管理员可直接授权读取的他人私有歌单。Web 写权限保持现有 owner-only；不扩大 Subsonic API 原有管理员规则。对于每日推荐和系统情绪歌单，沿用已有分类函数与专用入口，普通列表排除、普通编辑/删除拒绝，授权的专用入口仍可播放或保存普通副本。不要通过隐藏 UI 代替服务端检查。
- 使用现有 `Playlist.tracks`（有序 CSV）与 `add`、`remove_at_indexes`、`clear` 等方法；基于 `api/playlists.py` 已有语义复用或小幅提取共同业务函数，不直接在 Flask view 中调用依赖 API formatter 的路由函数，也不新增 Repository、数据库表。创建、追加、移除、调序校验曲目存在性、索引、所有权，在必要的事务中更新；持久歌单允许已有的重复项，按位置处理。过期的索引/顺序拒绝或重新载入页面，不对错误位置删除。PRG 或明确的 JSON 结果；导出保留 M3U 兼容与中文编码。未实现导入入口隐藏、路由友好返回。
- 自然语言查询调用 `search_tracks_by_natural_language(query, ..., user=request.user)`，相似曲目调用 `get_similar_tracks(..., user=request.user)`；按已有签名/结果格式适配 `_player_track_payload`，保留 limit 上限与分页契约（若已有），不重新实现评分、embedding、LLM 调用、后台索引或普通搜索算法。相似歌曲先展示，用户明确操作后通过现有队列入口一次批量追加非重复项（不承诺持续自动电台）。
- 推荐页默认每日推荐；保留现有反馈类型/撤销语义，收纳菜单。已有 AI 历史与 health 读取可继续，但不在打开页面、切换语言、仅进入 Agent Tab 时触发生成。用户显式提交/重试才请求；复用 AbortController 与 loadSequence 停止接收/更新，恢复按钮状态，旧请求不覆盖新会话。不承诺服务端或上游取消计费，不新增取消任务服务。按需将较长 JS 抽离为静态文件，模板通过安全 JSON 或 data 属性传入配置；不因行数强制全面重写。
- 待听清单复用已有 `emosonic.recommendationAgent.listenLater` 的列表及 40 项限制，显示/移除并按当前账号隔离新数据，旧无归属数据不自动暴露给其他用户；不新增云同步表。待听表示收藏歌手，只有用户明确需要且本地无匹配时沿用已有入门歌单/点歌板登记逻辑，避免自动重复登记。分享页保留 token 访问边界与现有公开能力，不扩展可访问封面/曲目范围。

### Decision 6: 管理页面只读可观测与轻量安全修复

- `/metadata` 使用与后台一致的 `get_track_metadata_llm_config`、`budget_is_configured` 和 `MetadataBudget.snapshot()`，不新建计量、预算重置、调度器或汇总账本。以 micro USD 转换展示日/月实际消耗、预留、有效上限、安全缓冲与剩余，按已有 Asia/Shanghai 重置时间。已知预算耗尽/blocked 才显示受限与相应重置，不把重置日期承诺为其他故障恢复时间。未配置、读取失败/配置错误、正常、受限明确区分。覆盖率以当前有效曲库中满足现有 `has_semantic_track_metadata` 语义的曲目数 / 当前曲目总数（零曲目显示暂无）为准，优先复用现有统计或等价聚合，避免每次页面刷新逐曲 N+1。不触发补全或外部 API。
- 元数据收件箱的浏览器表单确认/忽略/重新打开复用已有处理函数、PRG 或现有异步入口；保留 JSON 调用方，不把所有响应强制改成 HTML。审阅未保存字段只在真实 dirty 时提示，成功保存后清除；使用服务端保存后的问题状态，不提前宣称可确认。专辑预览调用已有曲目/审阅数据，缺少对应 review task 时提供明确入口或说明，不创建第二套编辑器或自动生成审核任务。触屏标题常驻。
- 后台任务轮询复用 `admin-tasks.html` 的既有数据端点，以已有稳定运行 ID（无则用可靠组合键）恢复 `<details open>`，提供手动暂停；不新增日志传输协议。设备与控制台也沿用现有刷新周期，不为每个页面独立建立调度框架。高级日志阅读功能可后续补充。
- 对本 change 新增或修改的会话认证 Web 状态变更（歌单、元数据审阅、情绪歌单操作、点歌板、分享停用、用户/文件夹删除及扫描、ListenBrainz 等）落实真实服务端 CSRF 检查，优先复用项目已有通用机制；无通用机制时使用简单 session token + 表单隐藏字段/同源 fetch header，统一一个校验入口，不重复建立每模块实现。先清点受影响表单/脚本，迁移需同步，保持 `emo_browser_auth_password` 现有 token/origin 语义，不改变 Subsonic API、Socket.IO 和 OAuth 回调。原危险 GET 不得继续变更；GET 可返回只读确认页或 405。必要权限检查在服务端执行，目标名确认只改善 UX，不替代权限/CSRF。ListenBrainz Token 不进入 URL/日志，成功后 PRG。只清理已确认的示例凭据/误入静态文件，不把大规模安全框架建设纳入范围。

## Risks / Trade-offs

- **MPA / owner 生命周期**：不把“未响应”当作“没有 owner”，不自动重复已发出的变更；真实浏览器验证双标签、冷启动、浏览器拒绝 autoplay、owner 关闭/账号切换。旧 owner 在丢锁后应停止音频及接收新指令，沿用已有释放路径并补齐必要 UI 生命周期。
- **协议回归**：涉及队列和协同的 UI 通过现有 strict_v2 命令与反馈执行。按目标端实际能力独立验证远控替换队列增补；支持情况未知时保持该操作禁用。
- **测试耦合**：保留稳定行为/验收 hooks，允许更新对旧 DOM 结构的脆弱断言与测试 harness。不是每个 CSS 属性或可选按钮都要一个测试。只新增能验证用户可见流程、权限或协议边界的用例。
- **兼容旧 Web 路由**：只读 URL 和明确支持的外部接口保留；危险 GET 关闭变更语义。变更 CSRF、POST 与模板调用同步，保留 JSON/HTML 原有调用约定。

## Migration Plan

一个 change，五个依赖清晰、可验证的里程碑；不要求每阶段单独 PR，不做数据迁移。

1. 网页入口与 bootstrap 统一至 V2，落实就绪状态、权限/CSRF、离线依赖与通用壳子。
2. 播放器 + 跨标签点播 + 首页/普通/情绪歌单完整闭环。
3. 控制台 + 现有远控替换契约 + 设备监控。
4. 语义搜索/相似歌曲 + 推荐/AI/待听 + 点歌板/分享基础体验。
5. 元数据观测、审阅/专辑、任务日志与集中回归。

每阶段运行受影响的现有测试；最终按 tasks.md 集中验证 CI、Node 与真实浏览器。网页协议验收覆盖两个 V2 入口和 bootstrap 一致、core 未就绪时禁用操作、注册角色与协商能力、设备列表/详情和已确认目标的控制反馈。真实设备结果单独记录。使用实际项目环境，不依赖某台机器的 Python 路径。可选项不作为主线完成门禁。

## Open Questions / Implementation Checks

- 实施时核实目标部署的 V2 core readiness、可选 profile 和哪些真实远端客户端支持 2026-11-24 增补。本次设计修订未切换部署，也未验证真实设备。
- 检查所有被改动的浏览器表单、静态资源打包路径、现有 Playwright 运行前置条件及实际 HEAD；若已有通用实现，直接复用。没有真实浏览器/设备环境时明确记录未验证场景，不以模拟结果代替实际验收。
- 当前仓库基线未发现 OpenSpec 主规范目录；本 change 保持原压缩包的四个 ADDED 能力增量，实施时使用项目实际 OpenSpec 工具验证，不补造无关规范。
