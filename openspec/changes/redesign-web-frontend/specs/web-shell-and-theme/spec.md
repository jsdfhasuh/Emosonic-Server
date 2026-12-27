# Delta Spec: web-shell-and-theme

## ADDED Requirements

### Requirement: Established component reuse and local assets

系统 MUST 优先复用本地 Bootstrap 5.3.3、原生表单和已有 Jinja 组件。通用控件由单一实现管理。新增组件与许可随静态资源交付。

#### Scenario: 无外网打开播放器与控制台
- **GIVEN** 浏览器可访问音乐服务器，外网 CDN 不可用
- **WHEN** 打开播放器、操作导航和诊断抽屉、进入控制台
- **THEN** Bootstrap、所需图标、Socket.IO 4.7.5 与本页组件均从同源加载，原握手仍可执行，取色失败也不阻止基本播放

#### Scenario: 重复使用弹窗和标签页
- **WHEN** 反复切换推荐页签、打开搜索和专辑预览，并先后选择不同对象打开确认框
- **THEN** 选中状态与内容同步，单次操作仅执行一次。编程式打开不会误绑删除目标，关闭后恢复焦点，弹窗和抽屉不会堆叠遮罩

### Requirement: Prototype-based layout and visual hierarchy

系统 MUST 以 `emosonic-redesign-prototype.html` 的应用区为视觉与排版基线。全站采用紧凑标题行、统一主题表面和明确的按钮层级，保留真实操作和权限限制。

#### Scenario: 新旧页头与卡片核对
- **GIVEN** 首页、歌单、中控与管理页分别在深色和浅色打开
- **WHEN** 查看首屏、模板与加载的项目样式
- **THEN** 旧 `.console-hero` 和 `.console-hero::after` 已从模板及样式删除，没有替代的空横幅、模糊蓝块、浅蓝毛玻璃卡片或成段的全局介绍。标题与页面操作同区，业务内容进入首屏

#### Scenario: 复用组件后核对按钮和主题
- **WHEN** 在 1440×900 与 390×844 查看真实页面，并切换主题、键盘聚焦、禁用和错误状态
- **THEN** 同级操作形状、字号与描边一致，每组最多一个主动作，次动作与危险动作能区分。没有黑、蓝、灰默认描边混搭。深色和浅色对照原型分别检查，截图不含演示工具栏

### Requirement: Role-based navigation and accessible mobile controls

系统 MUST 区分听歌与运维空间，在窄屏提供能真正到达各页的导航和不被遮挡的控制。

#### Scenario: 桌面登录与角色分区
- **GIVEN** 已登录用户打开网站
- **WHEN** 浏览首页、播放器、家庭中控、歌单或推荐
- **THEN** 桌面有五个日常入口与头像菜单。仅管理员有管理台切换器，设备、用户、文件夹、元数据、任务、日志按实际权限和配置展示。链接由 `url_for` 生成，直接访问仍由后端鉴权

#### Scenario: 手机作为家庭遥控器
- **GIVEN** 390×844 视口，另检查 780 与 781px 分界
- **WHEN** 用户从首页去歌单、播放页、中控和个人页
- **THEN** 宽度 ≤780px 时底栏按顺序显示「首页 / 歌单 / 播放 / 中控」。个人页和有权限的管理页通过抽屉到达。底栏项、主要操作和滑块触控区至少 44×44px，主播控首屏完整可点，无整页横向溢出，底栏不压住末行、提示或焦点

#### Scenario: 第二项打开歌单且保留推荐直达
- **WHEN** 轻触第二项，切至情绪歌单再返回首页，分别在有精选和无精选时打开推荐
- **THEN** 直接到达 `/playlist` 的「我的歌单」，可切换到 `/mood-playlists`，两页及所属详情保持「歌单」选中。首页和抽屉均可直达 `/recommendations`，默认每日推荐，进入时不自动生成 AI 内容

#### Scenario: 窄屏查看后台宽表
- **WHEN** 移动到表格最右侧并使用最后一行操作
- **THEN** 仅表格区域横向滚动，末列按钮、确认和选项可达，外层容器无裁切

### Requirement: Theme, locale and independent authentication layout

系统 MUST 支持自动、深色暗房和浅色杂志主题，保留双语偏好。登录和注册单独呈现。

#### Scenario: 首绘和运行中切换
- **WHEN** 首次打开、切页、自动模式下系统变色、手动设色或播放时切换语言
- **THEN** 首绘前使用对应主题和语言，自动模式实时跟随，手动选择保持固定。正文、Bootstrap 组件和键盘焦点可读。语言事件只更新文本，不重载音频、重新注册或生成 AI 内容

#### Scenario: 登录与注册
- **GIVEN** 未登录访客
- **WHEN** 打开登录或注册
- **THEN** 只显示品牌和表单，不重复提示或 ID。窄屏优先展示表单，无用户设备摘要和控制入口

### Requirement: Search palette and trustworthy playback summary

系统 MUST 让已登录用户通过点击或快捷键搜索，并使摘要中的设备名、封面、歌曲、状态和可用动作指向同一目标。

#### Scenario: 打开或退出全局搜索
- **WHEN** 使用 Ctrl+K、Cmd+K 或搜索按钮打开，随后用 ESC 关闭
- **THEN** 焦点进入输入框，结果支持在网页播、加入网页队列、去中控选目标。中文输入法选词不提交，退出恢复原焦点，未授权管理动作不出现

#### Scenario: Windows 正在播放而浏览器空闲
- **GIVEN** Windows 播 A，网页播放器保留 B 且未播放
- **WHEN** 访问首页、歌单或管理页
- **THEN** Windows 摘要只显示 A。已有精确授权控制通道时可暂停 Windows，否则显示去中控。点击绝不会启动 B 或切换播放归属

#### Scenario: 多设备、摘要过期或账号切换
- **WHEN** 多台独立设备同时播放、设备重新注册、刷新失败或用户切换账号
- **THEN** 多台可明确选择，过期时显示最后更新时间并禁止未经复核的操作。账号改变清除旧信息。普通页不为摘要建立常驻控制器连接

### Requirement: Strict V2 entry and readiness

`/player` 与 `/control` MUST 保持既有 strict_v2 注册和能力约束，允许独立打开空闲页面。

#### Scenario: 旧书签、握手失败及部分能力
- **WHEN** 携带旧协议参数进入、core 尚未就绪、注册失败或目标仅具备部分能力
- **THEN** 两页始终使用当前 V2 契约，角色分别为 player 和 controller。展示原因与可用恢复入口，只禁用依赖缺失能力的动作，不以注册失败破坏已有本机播放
