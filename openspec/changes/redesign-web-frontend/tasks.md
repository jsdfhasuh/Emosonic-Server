# Tasks: EmoSonic Web 改版

沿用服务端原变更和已完成的 1.2。在 `master` 从 `77f83ff` 快进到 `af9441e` 后实施其余任务。组件依据 [设计清单](design.md#components) 选用，视觉按 [原型与必查项](design.md#visual-baseline) 验收。勾选表示已实施并完成本地检查。各场景、全量回归失败及实机验证边界见 [验证记录](verification.md)。

## 1. 先完成导航、通用组件和权限修复

- [x] 1.1 复用本地 Bootstrap 5.3.3，将原型两套表面、边框、按钮层级和焦点状态映射到组件变量。移除旧浅蓝毛玻璃、重阴影及黑蓝灰混用的描边。保留语言和主题键、文本函数及事件。首绘前初始化，自动主题实时跟随系统。核对普通、聚焦、禁用、错态和暗色表格。
- [x] 1.2 沿用现有 `/player` 与 `/control` 两个 strict_v2 入口和共享启动配置。保留 player / controller 角色、core 就绪、注册 ACK、可选能力限制和重试。旧协议参数无法切换路径。
- [x] 1.3 从 `layout.html`、`supysonic.css` 删除 `.console-hero` 横幅及 `.console-hero::after` 蓝色光斑。用紧凑标题行、Nav、Offcanvas、Dropdown 和 Jinja 生成桌面双空间、手机「首页 / 歌单 / 播放 / 中控」及抽屉。我的歌单和情绪歌单共享选中态，首页与抽屉保留推荐直达。登录、注册与公开分享使用独立布局。保留头像、个人资料和退出。清理重复提示、ID、空邮件与模板闭合问题。
- [x] 1.4 替换 `supysonic.js` 对所有弹窗的绑定，仅在明确的确认框中按对象更新提交表单。使用 Bootstrap Modal、Toast、Alert 和响应式表格。核对程序打开、取消后再开、按键退出、焦点返回及窄屏操作列。
- [x] 1.5 自托管原版本 Socket.IO 4.7.5、Bootstrap Icons 所需 SVG 及许可，记录来源。检查 `MANIFEST.in` 与实际制品。按页面使用组件，复用已有 bundle，不额外引入前端构建步骤。
- [x] 1.6 优先修复 Web 私有歌单详情与导出，过滤系统歌单并禁用空导入入口。清点会话修改请求，统一表单和异步 POST 校验，覆盖分享创建与停用、删除、扫描、凭据、歌单、推荐操作、点歌板和元数据。保留现有专用校验、Subsonic API 及合法 OAuth 回调。
- [x] 1.7 修正收件箱确认、忽略、重开后的页面返回与筛选，保留 JSON 调用方。
- [x] 1.8 定向运行 `tests.frontend` 下受影响的 `test_i18n`、`test_login`、`test_register`、`test_playlist`、`test_user`、`test_folder`、`test_share`、`test_metadata_inbox`、`test_metadata_review_actions`、`test_web_strict_v2`、`test_player` 和 `tests.base.test_config`。更新依赖旧 GET 写入的测试，覆盖合法与无效 CSRF、角色和握手失败。浏览器检查无 CDN 与主题首屏。

## 2. 跑通首页选歌到播放

- [x] 2.1 普通歌单创建、搜索追加、上下移、按位置移除、M3U 导出和授权解析。保留重复项，拒绝过期编辑。系统歌单走专用路径。列表与预览批量只读，不因查看自动清理库中数据。
- [x] 2.2 复用 `PlayerOwnerLock`，接入一个点播频道与同账号 `/emo/active-playback-summary`。按 [精选点播](design.md#smart-card-playback) 接入 `playSmartCard=night` 和请求号，增加只读 `GET /player/smart-cards/<key>`。已开与新开页面均校验同一账号、所有权和列表版本后只执行一次。无频道、弹窗被拦或目标不明确时保留显式入口，结果未知不能重放。
- [x] 2.3 移除 `player_strict_v2.html` 内联白底及固定浅色边框。先完成大封面居中舞台、圆形播放/暂停主控、原生滑块、队列编辑、Bootstrap Tab 和诊断 Offcanvas，保留单一音频对象、`#strict-*` 与验收能力。再用本地 Fast Average Color 处理当前封面并提供默认色，加入全屏黑胶、ESC 和减少动态效果。相似页签在 4.1 有可用数据时开放。
- [x] 2.4 首页移除三张大统计卡、重复蓝紫 `.stats` 方块和运维介绍。保留一次紧凑统计与当前版本下载链接。首页、普通歌单和情绪歌单复用曲目行及点播入口。精选数量和实际曲目一致，情绪拼图区分预览、已生成和空场景。缩略图按需加载。日常界面用可读标签取代 `mood:`、`energy:`、`scene:`、`language:` 和 `scene_key` 等原始规则。
- [x] 2.5 更新 `test_home_smart_cards` 中硬性要求显示 `scene: 深夜` 与 `language: yue` 的旧断言，检查双语可读理由和无裸字段。覆盖卡片键、顺序、重排、缺失和账号隔离。运行该模块、`test_playlist`、`test_mood_playlists`、`test_player`、`test_web_strict_v2` 与相关 JS 测试。浏览器验证新旧播放页同一次点击无需确认，拦截自动播放后不重复入队，外部链接、切账号、丢锁、过期列表和未知结果刷新不误播。检查超限、删除末项、非当前项编辑及断线时本机继续播放。

## 3. 让中控每个动作落在明确设备上

- [x] 3.1 混音台和精控复用控制器及 Bootstrap Tabs。概览与选中设备的完整订阅分开。音量按设备会话分开节流，使用 `device.setVolume` 和 `device.volume.update`。播放、暂停与拖动复核 Context，保留未变化队列节点和滚动位置。
- [x] 3.2 群播先选源和成员，再显式启动。启动后显示最终名单、跳过和失败，成员固定。服务重启后展示 `waitingForSource` 等待态，按原组、原播放设备的最新有效反馈显示恢复，不重建群播或推算旧进度。接力显示两端及目标将起播的后果。跟播仅由实际播放器发起。保留 r21 反馈、取消和恢复。
- [x] 3.3 仅为可确认兼容的目标提供“替换队列并播放”。提交前复核双游标与目标，ACK 后核对匹配的执行反馈及权威状态。拒绝、迟到、超时、切设备均不默默重发。
- [x] 3.4 复用 `getDeviceMonitorRows`，修正 `devices.html` 和首页指标。显示有状态记录的设备数及最后成功刷新时间。事件委托只绑定一次。旧结果不覆盖新选择，跨账号监控不授予控制权。
- [x] 3.5 运行 `test_device_alias_display`、`test_device_cover`、`test_web_strict_v2` 和相关群播协议测试。在隔离环境模拟源端先回、成员先回、只收到队列确认、暂停恢复、等待超时与明确停止。浏览器验证交错调音、同名重连、成员冻结、单机高频刷新、接力与替换的受理和完成。分别记录 Windows、OpenWrt 与浏览器结果。

## 4. 搜索、推荐和个人页

- [x] 4.1 Bootstrap Modal + 搜索表单和 List Group 统一键盘与点击入口，接入常规、语义、相似搜索和明确的播放目标。处理中文输入、取消、迟到响应、回退结果与大库开销。
- [x] 4.2 每日推荐默认打开，移除手写的重复 Tab 切换。复用封面行、Dropdown、分页与可撤销 Toast，保留反馈种类、喜欢、跳过、相似、播放及入队。
- [x] 4.3 AI 仅明确提交或重试才生成。停止接收后可立即重问。按账号隔离待听，保留入门歌单，登记需明确操作。
- [x] 4.4 点歌板保留表单与筛选。保留专辑发现的账号、地区、预演和确认规则。资料页与公开分享页统一主题、双语与复制体验。
- [x] 4.5 运行 `test_player`、`test_recommendations`、`test_music_request`、`test_share`、`test_album_discovery`、`test_profile_home` 及 `tests.base.test_natural_language_track_search`、`tests.base.test_similar_tracks`，验收关闭浮层、语言切换和无意外生成请求。

## 5. 管理台与整体回归

- [x] 5.1 复用预算只读快照做 Progress 和准确数字。区分不可用、未配置、正常及受限。按现有语义聚合覆盖率。
- [x] 5.2 修复审阅保存、未保存保护与艺人自动提示。专辑卡触屏常显标题，Modal 预览可整专播放并跳至已有编辑入口。
- [x] 5.3 后台任务轮询保留原生日志折叠状态、阅读位置，提供手动暂停和恢复。
- [x] 5.4 运行受影响的 `tests.frontend.test_metadata*` 模块、`tests.base.test_metadata_budget` 和 `tests.frontend.test_admin_tasks`。核对空库、实际预算口径与日志长文本。
- [x] 5.5 在合适的隔离测试环境执行 `python -m unittest`、按现有 CI 需要运行 `tests.net.suite` 及下面的 JS 全组。执行 `openspec validate redesign-web-frontend --strict`，区分结构校验和功能验证。
- [x] 5.6 扩充 `node tests/browser/emo_web_strict_v2_acceptance.js`，打开实际页签、抽屉并操作可见控件。按设备身份选择，保留协议断言。完成下列视觉验收，检查自动主题、双语、键盘与触屏、普通用户和管理员、无外网、握手失败恢复、发现到中控及管理操作。记录环境、提交、通过、失败、跳过、未验项。

### 5.6 视觉必查项

按 `emosonic-redesign-prototype.html` 应用区对照真实首页、播放器、中控和管理列表。桌面 1440×900、手机 390×844 均留深浅两色截图，检查 780/781px、1120/1121px 断点。以下任一项未通过，5.6 保持未完成。

1. 全站无 `.console-hero` 及模糊蓝块，无同等占位空白。卡片无旧浅蓝毛玻璃，同级按钮样式一致。
2. 首页首屏能选歌和查看设备，无重复蓝紫统计块。日常推荐理由无原始字段，缺图、长文与空列表仍可用。
3. 播放器桌面 244px 大封面居中、队列在右、播放/暂停主控同位。深色无内联白底，移动端首屏可操作。
4. 手机底栏第二项为歌单。我的歌单、情绪歌单、全部推荐均可达。底栏不盖住内容，触控区至少 44×44px。

### JS 回归命令

```sh
node --test --test-reporter=spec tests/js/emo_strict_v2_client.test.js tests/js/web_player_broadcast.test.js tests/js/web_player_follow.test.js tests/js/web_player_handoff.test.js tests/js/web_player_handoff_restore.test.js tests/js/web_player_scheduled_control.test.js tests/js/web_realtime_retry.test.js
```

Windows 本地以页面与前端测试为主。不要为验收改真实曲库、做扫描、迁移或对真实设备发送未授权指令。
