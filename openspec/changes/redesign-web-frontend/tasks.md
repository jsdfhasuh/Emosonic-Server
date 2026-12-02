# Tasks: Redesign Emosonic Web Frontend (`redesign-web-frontend`)

实施基线：`master@2234cd3ce5920602b0ccbc9eff1e536d2f43be16`；开始时核对当前 HEAD 与实际环境。沿用一个 change、四份 delta spec。每项完成后才勾选；可选增强不进入完成门禁。不得为通过测试而放宽现有协议或权限。仅运行受影响的定向测试，合入前集中全量回归。

## 1. 全局壳子、现有缺陷与安全止血 (`web-shell-and-theme` / `web-admin-and-metadata` / `web-playlists-and-discovery`)

- [ ] 1.1 `layout.html` 保留 6 个日常入口（概览、播放器、歌单、推荐、点歌板、控制台），管理员独立管理菜单（设备、元数据、文件夹、用户、任务、按 `mount_emosonic` 展示日志）。实际 URL 使用 `url_for`，保留直接打开空闲播放器/控制台的入口。统一首屏主题/语言引导、精确主题控件选择器、`emosonic:language-change` 文本更新通知，保留 `getLanguage` / `i18nText` 与原存储键。
- [x] 1.2 `/player`、`/control` 分别固定渲染 `player_strict_v2.html`、`control_strict_v2.html`，移除其他播放/控制模板及其模式切换链接。清理 `_emo_web_protocol()`、`emo_web_realtime_protocol` 的默认项/示例和 URL 协议选择分支。已有配置值或书签里的 `protocol` 参数均不影响页面选择。两页的 `_emo_browser_bootstrap()` 统一声明 `strict_v2`，保留浏览器凭据、CSRF、注册 ACK、核心就绪检查和各可选能力门禁。接入失败时页面显示原因和重试入口，不发送播放命令。
- [ ] 1.3 修复 `.table-responsive` 横向滚动、卡片重复边框/阴影、深色模式按钮/表格/输入框/自定义卡片、中文可读性与 Bootstrap 弹窗遮挡。复用 Bootstrap 主题变量和已有状态样式，不建立新全站图标/Token 体系。`supysonic.js` 只对确认 modal 绑定确认目标，处理缺失 `relatedTarget` 或 `.btn-ok`；统一非阻塞 Toast 与带目标对象名的确认。保留现有复制工具，有问题才修。
- [ ] 1.4 获取可信的 Socket.IO 4.7.5 静态发布资产及许可，保存至现有 static 目录，替换网页播放器和控制台的 CDN 引用。核对 `MANIFEST.in`/构建与部署包可提供资源，局域网无 CDN 时验证 V2 连接。
- [ ] 1.5 优先修复 `frontend/playlist.py` 私有歌单详情/导出权限，普通列表排除系统情绪歌单（沿用现有推荐/情绪分类函数）；隐藏未实现导入入口并友好处理原路由。明确 Web 读策略 owner/public/admin，Web 写 owner-only，系统生成歌单仅通过授权专用入口播放/保存副本；保持既有 Subsonic API 权限语义。
- [ ] 1.6 清点本 change 涉及的会话认证 Web 变更请求，优先复用通用 CSRF（不存在则增加单一 session token 校验入口）；同步模板 POST 隐藏字段/异步 header。处理歌单删除、用户/文件夹删除和扫描、分享停用、ListenBrainz 绑定/解绑等危险 GET（拒绝原 GET 变更）；现有 POST 的相关表单一并接入。保留权限门禁、Socket.IO/browser auth 现有校验、Subsonic API、合法外部 OAuth 回调。不在 URL/日志显示 Token，PRG；清理确认的示例凭据。修复 `profile.html` 闭合、`change_mail.html` 空值、`login.html` 重复 ID/开关等实际缺陷。
- [ ] 1.7 修复 `partials/metadata-inbox-content.html` 确认/忽略/重新打开后裸 JSON：复用现有处理函数，浏览器 PRG 返回对应列表/详情或异步局部更新，保留 JSON 调用方及筛选；待处理/已处理操作与状态一致。
- [ ] 1.8 定向验证：运行项目现有 `tests.frontend.test_i18n`、`test_login`、`test_playlist`、`test_user`、`test_folder`、`test_share`、`test_metadata_inbox`、`test_metadata_review_actions`、`test_web_strict_v2` 中受影响模块（用完整 Python module 名）。新增代表性权限测试（普通用户不可读取他人私有歌单，公开/owner/admin 可读，非 owner 不可写，系统歌单保护）与危险 GET / 缺失或无效 CSRF / 合法 POST 验收；无须逐路由复制同一通用校验单测，但需覆盖实际改动入口。更新配置和 Web 路由测试（含 `tests.base.test_config`、`tests.frontend.test_player`）：默认配置与含已废弃协议值的配置、书签均加载同一 V2 页面；核心未就绪或注册握手失败时不发业务命令，可选能力缺失时相应操作不可用。检查无 CDN、深浅色/窄屏、编程式弹窗。

## 2. 完整听歌闭环 (`web-player-and-dispatch` / `web-playlists-and-discovery`)

- [ ] 2.1 扩展 `frontend/playlist.py` 的普通歌单创建、搜索添加、按位置移除、上下调序与 PRG；复用/小幅提取 `api/playlists.py` 的现有业务及 `Playlist` 方法，不在 Web 调用 API view，不新建表/Repository。校验曲目、权限、顺序/位置（拒绝已过期的编辑意图）；必要更新用现有事务机制。普通歌单允许重复曲目，保留 M3U 编码与顺序。增加经相同读权限检查的播放曲目 ID 获取入口，推荐/情绪系统歌单仍用现有专用读取与副本能力。
- [ ] 2.2 实现统一点播桥：`BroadcastChannel` 单通道的非变更探测、账号匹配、请求 ID/结果反馈，复用 `PlayerOwnerLock`。只有 owner 且已就绪的播放器执行；明确失败与结果未知不自动重放；探测无响应时冷启动候选必须取锁、恢复 Context、校验资源后才消费，二级标签不得抢占；成功/明确失败/已发送结果未知时清除 URL 自动执行参数。无 BroadcastChannel 或浏览器拦截新页时提供显式打开播放器入口，不增加第二套 ping/ack 存储总线。点播参数由实际 `url_for` 构造，不跨账号消费。
- [ ] 2.3 改造 `player_strict_v2.html`：封面、曲名/艺人/专辑、基础控制、进度防回弹、队列、搜索、折叠诊断、手机控制区，保留无播放时的搜索/设备控制入口。复用现有 `runQueueMutation` / `ensureContext` / `syncAuthorityQueue` / `playIndex` / `safePlay` / `applyContext`；新增单曲删除、上下调序、整单播放、批量追加，保序去重（仅播放队列）、1–1000 上限与当前曲目/位置保留。遵守 Follow/Broadcast/Handoff、游标与 owner 门禁；拒绝时恢复权威状态，自动播放被阻止时保留目标、提示手势。丢锁/身份失效停止执行新意图并安全退出旧音频控制。保留现有重连及验收 hooks；不以测试桩强制内联脚本，必要时更新 harness。
- [ ] 2.4 `home.html` 去重统计、按管理员角色渲染卡片、提供全库搜索入口；在 `home.html`、`playlists.html`、`playlist.html`、`mood_playlists.html` 接入同一播放/入队/整单入口与授权读取；歌单编辑/新建 UI、普通/情绪歌单双向导航、去除原始 scene_key 与重复理由。各页使用 V2 点播桥，保留打开空闲播放器、冷启动和查看连接状态的入口；说明独立播放器标签页的连续播放边界。
- [ ] 2.5 定向验证：`python -m unittest tests.frontend.test_playlist tests.frontend.test_mood_playlists tests.frontend.test_home_smart_cards tests.frontend.test_player tests.frontend.test_web_strict_v2`，`node --test tests/js/emo_strict_v2_client.test.js tests/js/web_player_handoff.test.js`（按实际环境执行）。在现有浏览器验收脚本中扩充代表性双标签追加/立即播放、冷启动/autoplay、未知结果不重放、账号/owner、歌单整单及队列编辑状态核对；保留原 Handoff/Follow/Broadcast 验收，不另造测试框架。阶段内可先跑相关场景，最终集中完整执行。

## 3. 设备协同与实时控制台 (`web-player-and-dispatch`)

- [ ] 3.1 `control_strict_v2.html` 分离进度/时间、状态、currentIndex/trackId 高亮、队列结构和封面更新；队列未变不清空 DOM，选中设备/滚动保留；复用现有异步 selection generation。远程拖拽使用 `player.seek` 及当前 Context/能力/游标，保留现有错误和重连入口；设备卡片使用已有可用曲目信息，双语只刷新显示。
- [ ] 3.2 在 `startBroadcast()` 已有参与者过滤、意图和反馈流程基础上增加群播设备勾选，默认行为与现有产品一致，用户选择在刷新中保留。Follow 仍由实际 follower 发起，Handoff 和 Broadcast 的既有操作/保护保持不变。
- [ ] 3.3 核查部署端对 `specs/2026-11-24-remote-queue-replacement.md` 的支持，复用基线已有 `queue.playItem` + `queueSongIds` server/schema/store 与 Web player authority 处理，在 `/control` 提供明确目标的“替换队列并播放”入口（曲目/歌单选取复用已有搜索和授权列表）。仅已确认兼容目标开放；Context 准备复用已有流程，ACK 后以对应 authority committed feedback 与 canonical 队列/索引/游标核对为成功条件。失败/未知保留权威旧队列或刷新核对，不删字段重发，不扩展远端追加/调序或群播替换。若真实客户端支持尚未证实，保守禁用该目标、记录阻塞与已验证范围，禁止为通过 UI 验收修改协议或客户端能力描述。
- [ ] 3.4 `getDeviceMonitorRows` 按账号和 V2 设备身份列出设备，复用 Context、绑定和设备反馈读取（如 `listUserPlaybackContexts`、`getPlaybackContextWithDeviceStates`）。移除按历史 session 队列拼接的监控行。区分权威队列、设备自身反馈、协同角色、过期/离线。已注册但无 Context 的设备显示为未绑定，保留管理员门禁。`devices.html` 使用一次事件委托并保留选择、避免旧请求覆盖；刷新失败显示过期状态。直达控制台按实际参数支持或补齐轻量预选，不错误选中其他设备。
- [ ] 3.5 定向验证：`python -m unittest tests.frontend.test_device_alias_display tests.frontend.test_device_cover tests.frontend.test_web_strict_v2` 与相关已有 strict_v2 server/queue 定向测试；真实浏览器验证连续进度消息不重建长队列、拖拽与当前曲目高亮、连续切设备、选定群播参与者，复用现有协议端到端验收。远控替换验证接受与提交区分、失败/未知保持权威状态；分别记录已确认支持队列替换的 V2 设备，以及不支持或能力未知时的禁用结果（环境未提供则不得标记该设备通过）。

## 4. 已有智能发现能力前端化 (`web-player-and-dispatch` / `web-playlists-and-discovery`)

- [ ] 4.1 在 `frontend/__init__.py` 增加薄 `@login_only` 路由适配 `search_tracks_by_natural_language` 与 `get_similar_tracks`，传当前用户、现有 limit/分页约束及 `_player_track_payload` 统一曲目格式；保留原 `/player/search`，不重写普通搜索算法、评分或后台索引。播放器语义搜索快捷词与匹配说明、相似歌曲列表及显式批量追加接入阶段 2 队列操作，禁止在协同锁定期绕过。
- [ ] 4.2 `recommendations.html` 默认每日推荐并保持摘要一致；每行复用播放/入队/相似入口，收纳既有反馈类型并保留撤销，修复实际分页错误。必要时外置大段脚本（`recommendations.js`），以安全模板配置传参，不为行数重写全部逻辑。
- [ ] 4.3 AI Agent 取消打开页面/切换语言/仅进入 Tab 自动生成，展示历史或引导提问；显式请求才发起。复用 `AbortController` 与 `loadSequence` 实现“停止接收”与迟到响应隔离、恢复按钮/状态，不承诺上游停止计费；保留 health 与已有入门歌单能力（诊断按现有角色展示）。待听清单复用 `saveAgentArtist` 数据与限制，显示/移除并隔离账号，无新表；明确区分已收藏与已登记点歌，只有用户明确发起才沿用已有点歌板逻辑。
- [ ] 4.4 点歌板（`/music-requests`）沿用既有表单和 POST 处理，校验失败保留非敏感输入，更新/删除后保留筛选，中文状态可读；公开单曲分享（`/share/track/<token>`）保留权限/token/原音频，必要双语和复制体验修复，停用采用阶段 1 安全入口。Open Graph 不作为本次门禁。
- [ ] 4.5 定向验证：`python -m unittest tests.frontend.test_player tests.frontend.test_recommendations tests.frontend.test_music_request tests.frontend.test_share tests.base.test_natural_language_track_search tests.base.test_similar_tracks`（只运行实际受影响模块）；检查语义与相似结果直接复用，普通搜索正常，推荐页打开/语言切换不生成，显式请求/停止接收和重新请求正常，待听账号隔离与点歌板状态。可复用浏览器同一条听歌流程验证，无须重复测试每种按钮实现。

## 5. 元数据与管理体验、集中验收 (`web-admin-and-metadata`)

- [ ] 5.1 `frontend/metadata.py` 与 `metadata-workspace.html` 只读复用现有预算配置、`budget_is_configured`、`MetadataBudget.snapshot()`，展示日/月消耗、预留、有效上限、剩余额度、安全缓冲与实际重置时间；区分未配置/不可用/正常/受限。不触发补全或写账本。语义覆盖率按现有 `has_semantic_track_metadata` 定义、有效曲库总数统计，零曲目单独显示，复用已有或等价聚合，避免逐曲 N+1。
- [ ] 5.2 完善 `metadata-review-task.html` 未保存提醒及确认状态、实际 DOM 索引/自动完成提示缺陷；复用阶段 1 浏览器/JSON 响应边界。艺人/专辑卡片标题在触屏常驻可读；移除专辑墙空壳 `#editModal`，复用已有曲目数据展示轻量预览、整专播放（按阶段 2 能力）与现有审阅入口；无对应任务时说明或导向实际编辑入口，不新建第二套编辑器/自动生成任务。
- [ ] 5.3 `admin-tasks.html` 原轮询保留已展开运行日志、当前阅读状态，增加手动暂停；复用现有稳定运行 ID/组合键、原端点、Bootstrap 状态色。仅修复实际日志阅读阻塞，不把高级过滤/着色/跳底或新增日志服务作为本次门禁。
- [ ] 5.4 定向验证：现有 `tests.frontend.test_metadata*` 中受影响模块、`tests.base.test_metadata_budget`、`tests.frontend.test_admin_tasks`。检查预算未配置与读取失败区别、覆盖率口径、未保存/保存/确认流程、专辑预览/点播、日志刷新不折叠。以已有预算与审阅测试为主，不重测账本事务算法。
- [ ] 5.5 最终集中回归：使用当前虚拟环境/项目 CI 的解释器与依赖，运行 `python -m unittest`（沿用 `.github/workflows/tests.yaml` 中完整回归；按现有 CI 需要运行 `tests.net.suite`），以及 `node --test tests/js/emo_strict_v2_client.test.js tests/js/web_player_handoff.test.js`。如项目环境有 OpenSpec CLI，运行 `openspec validate redesign-web-frontend --strict`（以实际版本命令为准）。记录实际命令、提交、通过/失败/跳过与原因；不硬编码个人路径，不把缺少工具视作通过。
- [ ] 5.6 执行真实浏览器验收 `node tests/browser/emo_web_strict_v2_acceptance.js`（沿用现有 Playwright、Python 服务、环境变量与文档前置条件），保留原有双浏览器/协同场景并扩充最少必要新场景。走查桌面、约 390px 窄屏、深浅色/中文切换、无 CDN、普通/管理员、V2 注册成功与握手失败后重连、空闲播放器入口、首页→歌单→入队→播放→设备控制、任务与元数据。记录远端真实设备兼容性、未验证范围与仍禁用的可选能力；浏览器/设备证据不可由模拟替代。无须截图基线平台、每个 CSS 类的断言或每个阶段重复完整测试。

## Optional (not a completion gate)

Media Session、快捷键、额外循环模式/音量记忆、Open Graph、高级日志过滤/高亮/跳底、普通搜索增强、后台自动降频、额外 SVG 图标等，仅在本 change 主线稳定且明确需要时再做。既有功能仍需保留；本清单不要求实现这些新增项或为它们创建独立测试矩阵。
