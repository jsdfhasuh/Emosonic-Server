# Change: Redesign Emosonic Web Frontend (`strict_v2` Progressive Overhaul)

## Why

Emosonic Server 已具备 `strict_v2` 多端协同播放（PlaybackContext、Follow、Handoff、Broadcast）、每日推荐、情绪场景歌单、自然语言语义搜歌、相似歌曲与自动曲目元数据补全及预算保护。Web 前端仍偏运维工作台，存在三类实际问题：

1. **已有缺陷**：`.table-responsive` 横向裁切、深色对比度不足、主题切页闪烁、通用 Modal 处理器对编程式打开不兼容、元数据收件箱提交后显示裸 JSON、任务日志展开状态丢失、未实现的导入/专辑编辑入口、实时页面依赖外网 Socket.IO CDN。Web 歌单详情与导出缺少私有歌单访问检查；部分 Web 删除、扫描、凭据绑定仍通过 GET 执行。
2. **听歌闭环不完整**：管理入口与日常听歌入口混排，首页重复统计；首页、推荐、普通/情绪歌单等曲目不能直接点播/入队，网页歌单缺少新建与曲目编辑。播放器和控制台高频刷新影响操作。多页架构下离开正在播放的标签页会销毁音频元素，需要明确使用独立播放器标签页的产品边界。
3. **现有后端能力未充分利用**：已有语义搜歌、相似歌曲、元数据预算快照、strict_v2 Context 和普通远控替换队列能力尚未完整暴露在 Web。应补齐页面与轻量入口，而不是重新建设业务层或协议。

## What Changes

- **阶段 1 — 网页入口与通用壳子**：保留登录后的 `/player`、`/control` URL。两个入口及浏览器 bootstrap 统一采用 `strict_v2`，移除网页协议选择，分别以 player 和 controller 角色注册。core 未就绪时展示不可用状态，禁用实时操作。完成角色导航、深浅色/双语首屏、响应式表格、确认弹窗与 Toast、两个 V2 页面所用 Socket.IO 4.7.5 静态资源本地化；修正 Web 私有歌单读权限、已触及的危险 GET/CSRF、ListenBrainz Token 提交和元数据裸 JSON 问题，移除未完成的导入入口。保留 i18n 与管理员后端权限门禁。
- **阶段 2 — 日常听歌闭环**：strict_v2 网页播放器改版（封面、基础控制、队列增删调序、进度拖拽、手机布局、折叠诊断），统一从首页、普通/情绪歌单派发播放/入队。通过单一 `BroadcastChannel` 使用已有 `PlayerOwnerLock`，冷启动仅由获得所有权且就绪的播放器消费；指令结果未知时不自动重放。普通歌单新建和编辑复用现有 Playlist 业务及存储，系统歌单通过各自入口播放/保存副本。
- **阶段 3 — 设备协同**：控制台高频进度与队列 DOM 分离，保留设备选择和滚动；按现有能力支持拖拽进度与群播设备勾选。管理员设备监控仅聚合 V2 注册设备及其 Context 和设备反馈。核查并接入已有 2026-11-24 `queue.playItem` + `queueSongIds` 普通远控替换并点播；仅对已确认兼容的设备开放，不定义新协议或远端追加/插队。
- **阶段 4 — 发现与推荐**：薄路由复用自然语言搜索、相似曲目，沿用统一曲目展示；推荐页默认每日推荐、精简反馈、按需发起 AI 请求，停止接收复用 AbortController；把已有本地待听数据变成可见列表，沿用入门歌单和点歌板联动；点歌板保留输入与筛选。普通分享页保留原有访问和播放能力，可在本阶段补齐必要双语与复制体验。
- **阶段 5 — 管理体验**：只读展示已有元数据预算 `snapshot()` 与语义覆盖率，明确未配置/不可用/受限；完善审阅保存与确认、专辑轻量预览、跳转现有编辑器，后台任务刷新保留展开日志；修复已确认的表单与触屏标题问题。

### Deferred / Optional

以下不作为本 change 的完成门禁：Media Session、全局快捷键、额外循环模式和本地音量记忆、真正单标签页连续播放、高级日志阅读器（过滤/高亮/跳底/文件信息）、Open Graph 社交预览、全站 SVG 图标体系、普通搜索多词算法/新分页、后台自动降频。仅在主线稳定且确有需要时做小范围增强；不因此新增框架、额外任务服务、通用组件库或重复测试矩阵。已有功能不得退化。

## Capabilities

### New Capabilities
- `web-shell-and-theme`: 角色导航、主题/语言初始化、可滚动表格、通用交互、同源实时资源及按服务端就绪状态展示的 V2 入口。
- `web-player-and-dispatch`: 同一浏览器同一登录账号的跨标签点播、strict_v2 播放器/队列体验、语义搜索与相似歌曲、现有远控契约接入、设备监控差量刷新。
- `web-playlists-and-discovery`: 首页听歌入口、普通歌单管理与读写权限、情绪歌单、推荐/待听/点歌板及分享基础体验。
- `web-admin-and-metadata`: 元数据预算/覆盖率只读观测、审阅与专辑预览、任务日志展开保留、Web 表单安全。

## Impact

- **审查基线**：`jsdfhasuh/Emosonic-Server` `master@2234cd3ce5920602b0ccbc9eff1e536d2f43be16`（2026-11-26）。实施前检查当前 HEAD，若相关代码已有更新，复用新实现并记录差异，不重复实现。
- **Templates / static assets**: `supysonic/templates/`、`partials/`、`static/css/supysonic.css`、`metadata.css`、`static/js/supysonic.js`，局部页面脚本、必要静态 Socket.IO 资产与许可文件。保留 Flask + Jinja2 + Bootstrap 5.3 + 原生 JS。
- **Python**: `supysonic/frontend/__init__.py`、`playlist.py`、`mood_playlists.py`、`metadata.py`、`music_requests.py`、`share.py`、`user.py`、`folder.py`；按需复用/抽取 `supysonic/api/playlists.py` 与 `db_layer/playlists.py` 已有操作。仅增加薄 Web 入口和必要权限/安全处理，日志页面仅按实际所需变更。
- **Existing contracts**: `specs/emosonic_strict_v2_socketio_server_contract.md` 及分章节规约；`specs/2026-11-24-remote-queue-replacement.md`；以当前契约、实现与现有测试为准。不得削弱 Follow/Handoff/Broadcast、游标、执行回执及角色隔离。
- **Tests**: 扩展现有 Python、Node 与 Playwright 验收资产；验证两个入口和 bootstrap 均使用 V2、core 未就绪时的反馈、角色与能力门禁、设备列表/详情，再执行关键真实浏览器流程。测试通过与真实设备联动通过分开记录。

## Non-Goals

- 不重写 SPA、播放引擎、Socket.IO wire 协议、后端推荐/搜索算法、预算账本、设备/歌单数据库或守护进程，不做数据库迁移。
- 不新增第二套所有权锁、心跳/租约、播放状态机、消息队列服务、全局状态框架、歌单 Repository 或权限框架。
- 网页、原生播放器和服务端统一使用 V2。网页操作以服务端就绪状态、注册角色及实际协商的能力为准。
- 不承诺关闭或离开播放器标签页后继续网页本地播放；不承诺停止接收 AI 响应等同上游停止生成或计费。
- 不更改 Subsonic API 的认证协议或外部客户端行为；不把现有外部 OAuth 回调误改为 POST。
