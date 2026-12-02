# Delta Spec: `web-playlists-and-discovery`

## ADDED Requirements

### Requirement: Role-Aware Home Overview with Global Search and Playable Smart Picks
首页 MUST 去重曲库统计，按角色展示管理卡片，提供全库搜索入口。Smart picks 的播放与入队使用和歌单、推荐页相同的 V2 点播入口。

#### Scenario: 普通用户访问首页概览
- **GIVEN** 普通用户登录访问 `/`
- **WHEN** 首页渲染
- **THEN** 曲库规模只显示一次，提供搜索及可用的播放/入队入口；不显示设备监控、文件夹、用户管理等管理员入口

### Requirement: Complete Playlist Management and Strict Visibility Authorization
普通 Web 歌单 MUST 支持创建、加歌、按位置移除、调序和整单播放，复用既有 Playlist 模型及业务；所有列表、详情、导出、播放解析入口共享读权限，编辑执行 owner-only 与系统歌单边界。

#### Scenario: 非管理员非拥有者访问他人私有歌单
- **GIVEN** Alice 的歌单为私有，Bob 不是管理员或拥有者
- **WHEN** Bob 请求详情、导出或通过点播参数/播放曲目解析接口读取该歌单
- **THEN** 服务端拒绝且不泄露曲目内容；不能仅依赖隐藏按钮

#### Scenario: 授权访问公开歌单或管理私有歌单
- **GIVEN** 歌单为公开、当前用户是拥有者或管理员
- **WHEN** 通过授权 Web 详情/导出/播放解析入口读取
- **THEN** 允许读取；非拥有者不得通过普通 Web 编辑/删除，即使拥有管理员读权限；保留原 Subsonic API 既有管理员规则，不在普通歌单首页额外枚举他人私有歌单

#### Scenario: 用户新建和编辑普通歌单
- **GIVEN** 用户访问 `/playlist` 或拥有的普通歌单详情
- **WHEN** 提交合法名称、追加存在曲目、按当前有效位置移除或调整顺序
- **THEN** 持久化原有有序列表并 PRG 或局部反馈；允许原有重复曲目，按位置编辑；过期顺序/非法索引不得误删其他曲目；整单点播时才按 strict_v2 去重，不修改持久歌单

#### Scenario: 系统生成歌单及未实现导入入口
- **GIVEN** 存在每日推荐或系统情绪歌单
- **WHEN** 用户打开普通列表、尝试普通编辑或通过授权专用入口播放/保存
- **THEN** 普通列表过滤系统生成项、普通编辑/删除拒绝；专用入口保留授权播放及原有保存副本能力；未实现的导入不再作为可用操作

### Requirement: Cohesive Mood Playlists Switcher and Clean Scene Presentation
情绪歌单 MUST 与普通歌单双向切换，隐藏原始 scene_key、去重理由并接入统一点播桥，不重复生成场景歌单。

#### Scenario: 播放今日场景并切回普通歌单
- **GIVEN** 用户打开 `/mood-playlists` 且某场景有可用曲目
- **WHEN** 点击播放歌单或切换到我的歌单
- **THEN** 通过现有授权场景读取和统一派发执行，能返回 `/playlist`；刷新/保存副本仍沿用原有业务及安全检查

### Requirement: Streamlined Recommendations Workspace without Unsolicited LLM Calls
推荐页 MUST 默认展示每日推荐、精简既有反馈入口、按需调用 AI，并复用现有取消机制与待听数据。允许按需静态抽离脚本，不强制全面重写。

#### Scenario: 打开推荐页、进入 Agent 或切换语言
- **GIVEN** 用户打开 `/recommendations` 或切换 EN/中文、Agent Tab
- **WHEN** 未明确提交提问或重试
- **THEN** 默认每日推荐与摘要一致，提供播放/入队/相似歌曲及紧凑反馈；Agent 只显示已有历史或引导，允许只读健康查询，不发起新的生成请求

#### Scenario: 显式生成与停止接收
- **GIVEN** 用户主动提交 AI 问题且正在接收流式输出
- **WHEN** 点击停止接收或发起后续请求
- **THEN** 复用 AbortController/loadSequence 停止本次页面更新，恢复输入按钮，迟到结果不覆盖新会话；不声称上游已停止生成或计费

#### Scenario: 收藏库外歌手与明确登记点歌
- **GIVEN** AI 推荐了库外歌手
- **WHEN** 点击加入待听或明确发起入门歌单/点歌板操作
- **THEN** 复用现有本地收藏数据、数量限制和账号隔离，清单可见可移除；收藏不等同登记，明确发起且本地无匹配时沿用既有点歌板联动并提示实际结果，不自动重复登记

### Requirement: Resilient Music Requests Form and Basic Track Share Experience
点歌板 MUST 在校验失败时保留用户非敏感输入、操作后保留筛选并显示双语状态；分享页 MUST 保留原 token 访问及单曲播放能力，修复已有基本双语/复制问题。Open Graph 不作为本次门禁。

#### Scenario: 点歌表单校验失败或更新状态
- **GIVEN** 用户位于 `/music-requests` 并填写表单或使用筛选
- **WHEN** 校验失败或成功更新/删除记录
- **THEN** 可修正输入或返回原筛选，状态提示清晰，权限及 CSRF 校验仍生效

#### Scenario: 访问已有公开单曲分享链接
- **GIVEN** 用户拥有有效的 `/share/track/<token>` 分享链接
- **WHEN** 访客打开或分享拥有者按安全流程停用链接
- **THEN** 有效分享正常播放与查看，失效后沿用原访问限制；不扩大任意曲目/封面访问权限
