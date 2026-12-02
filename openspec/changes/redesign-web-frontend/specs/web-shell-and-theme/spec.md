# Delta Spec: `web-shell-and-theme`

## ADDED Requirements

### Requirement: Role-Partitioned Primary Navigation
全局导航 MUST 区分 6 个日常听歌入口与管理入口，保留空闲时直接打开播放器和控制台的能力；导航展示不替代后端权限。

#### Scenario: 普通登录用户浏览顶栏
- **GIVEN** 当前登录用户不是管理员
- **WHEN** 打开继承 `layout.html` 的前端页面
- **THEN** 顶部提供概览、播放器、歌单、推荐、点歌板、控制台；不渲染管理员专属设备、元数据、用户、文件夹、任务、日志入口，首页管理卡片同样隐藏

#### Scenario: 管理员访问后台入口
- **GIVEN** 当前登录用户为管理员
- **WHEN** 展开“管理 / Admin”菜单或进入管理子页面
- **THEN** 设备监控、元数据、文件夹、用户、后台任务可访问，日志按 `mount_emosonic` 显示；对应菜单激活，链接由实际 endpoint 生成

### Requirement: Flash-Free Theme and Locale Initialization
前端壳子 MUST 复用现有主题/语言存储与 i18n 机制，在首屏绘制前设置主题及语言；语言切换只更新展示，不重启播放或额外生成 AI 请求。

#### Scenario: 深色模式与中文偏好用户切页无闪烁
- **GIVEN** `localStorage` 保存 `theme = "dark"` 与 `language = "zh"`
- **WHEN** 从 `/playlist` 导航到 `/recommendations` 或切换语言
- **THEN** 首屏使用正确主题，静态和动态文本按偏好呈现；切换语言不会重新注册设备或重启播放，不主动发起大模型生成

### Requirement: Accessible Dark Mode Contrast and Scrollable Tables
样式 MUST 优先复用 Bootstrap 主题变量，确保深浅色下常用控件可读和窄屏表格可操作，不要求新 CSS/图标体系。

#### Scenario: 窄屏下查看多列表格
- **GIVEN** 约 390px 视口小于表格内容宽度
- **WHEN** 查看歌单或推荐表格
- **THEN** `.table-responsive` 可横向滚动，操作列可达，不因外层裁切而隐藏；嵌套卡片不出现重复边框/阴影

#### Scenario: 深色模式下交互控件对比度可读
- **GIVEN** 页面使用深色主题
- **WHEN** 渲染按钮、表格、播放器卡片、元数据搜索和表单
- **THEN** 文字和背景保持可读，弹窗位于正确 Bootstrap 层级并可滚动，触屏能访问主要操作

### Requirement: Safe Global Modal, Toast, and Self-Hosted Realtime Assets
公共层 MUST 安全处理非确认类 modal，提供目标名确认和实际操作结果 Toast，并本地提供现有版本 Socket.IO 资产及许可。

#### Scenario: 通过 JavaScript 编程式打开非确认 Modal
- **GIVEN** 非确认类 modal 通过 `modal.show()` 打开且无 `relatedTarget` 或 `.btn-ok`
- **WHEN** 触发 `show.bs.modal`
- **THEN** 不抛出 TypeError、不错误绑定删除目标；确认类弹窗仍正确提交带权限/CSRF 校验的目标表单

#### Scenario: 无外网环境下加载实时页面
- **GIVEN** 浏览器无法访问 `cdn.socket.io`
- **WHEN** 打开 `/player` 或 `/control`
- **THEN** 本地 `socket.io.min.js` 4.7.5 可加载，原有连接/握手行为正常，不要求公网 CDN

### Requirement: V2 Web Playback Entry
网页实时播放和遥控 MUST 统一使用 `strict_v2`。`/player`、`/control` 及其启动数据固定使用 V2，配置值和 URL 查询参数均不能切换契约。

#### Scenario: 从导航或收藏夹打开播放器和控制台
- **GIVEN** 用户已登录，当前没有正在播放的曲目
- **WHEN** 用户打开 `/player` 或 `/control`，包括带有旧协议选择参数的收藏链接
- **THEN** 页面展示对应的 V2 播放器或控制台，保留空闲入口；握手尚未完成时展示连接状态，依赖连接的操作等待就绪

#### Scenario: 已连接的目标仅支持部分 V2 操作
- **GIVEN** 目标已完成 V2 握手并返回当前能力
- **WHEN** 用户在控制台选择该目标
- **THEN** 控制台依据当前角色、播放上下文和目标能力启用操作，缺少所需能力的操作不发出命令
