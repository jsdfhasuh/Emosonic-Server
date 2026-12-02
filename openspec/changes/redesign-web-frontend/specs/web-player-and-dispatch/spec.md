# Delta Spec: `web-player-and-dispatch`

## ADDED Requirements

### Requirement: Cross-Tab Non-Interrupting Track and Playlist Dispatch
系统 MUST 使用单一 BroadcastChannel 点播桥与已有 `PlayerOwnerLock`，仅同账号、持有所有权且就绪的 strict_v2 网页播放器消费意图；不新增独立租约/心跳。MPA 仅保证播放器标签页保持打开时跨标签操作，不承诺离开/关闭该文档后继续播放。

#### Scenario: 已打开网页播放器标签页时从其他页面加入队列
- **GIVEN** 标签页 A 持有 `PlayerOwnerLock` 且连接就绪，同账号标签页 B 显示曲目列表
- **WHEN** B 点击加入队列，A 实际成功完成现有队列同步
- **THEN** B 收到关联请求结果并提示已加入，不发生整页跳转，A 原当前曲目、状态及播放位置不被改变；立即播放则按用户明确意图切歌

#### Scenario: 未打开播放器时点播冷启动
- **GIVEN** 尚未发出改变播放的命令，非变更探测未收到 owner 响应
- **WHEN** 用户进入带曲目/歌单参数的独立 `/player` 候选页面
- **THEN** 候选仅在取得原有锁、连接就绪、恢复 Context、核实账号和资源访问权限后消费；自动播放受限时保留目标并提示点击播放，不报告已播放；消费完成或明确失败后清除点播参数，刷新不重复执行

#### Scenario: owner 已存在或指令结果未知
- **GIVEN** owner 正忙、未取得锁、账号不匹配，或已经发送的请求回复超时/断线
- **WHEN** 用户发起或等待点播
- **THEN** 二级标签不执行/抢占，其他账号的消息被忽略；区分明确拒绝和结果未知，提示核对现有播放器，不自动重发、不通过 URL 重新点播；已发出但结果未知的冷启动参数也不再自动消费

### Requirement: Modern `strict_v2` Web Player Experience
`/player` MUST 使用唯一的 `strict_v2` 网页播放器，提供封面、曲目信息、基础播放/音量/进度、队列编辑、搜索、移动布局和折叠协议诊断。播放器与控制台复用现有 V2 连接状态机及验收 hooks。可选 Media Session 等不是完成门禁。

#### Scenario: 已登录用户打开播放器或控制台时握手尚未就绪
- **GIVEN** 用户从导航或书签打开 `/player` 或 `/control`，V2 注册或初始同步尚未完成
- **WHEN** 页面使用当前账号的浏览器凭据连接
- **THEN** 页面显示连接阶段或可重试的失败原因，仅在 V2 注册 ACK 校验及初始同步成功后接受播放意图。Follow、Handoff、Broadcast 分别按其现有配置与协商能力开放

#### Scenario: 拖拽进度不被 timeupdate 弹回
- **GIVEN** `/player` 正在播放且持续触发 `timeupdate`
- **WHEN** 用户拖动 `#strict-progress`，随后提交或取消
- **THEN** 拖动过程不被后台进度重置，提交通过已有播放反馈路径更新目标时间，取消恢复真实进度；受现有协同/权限规则限制

#### Scenario: 队列编辑保持当前播放
- **GIVEN** owner 在允许修改的 Context 内播放或暂停一首曲目
- **WHEN** 追加、删除非当前项或调整顺序
- **THEN** 使用现有串行队列操作及 authority 同步，保留当前 trackId、播放/暂停状态及位置，重算索引，不重载同一音频；拒绝或结果未知时核对/恢复权威状态，不以 UI 乐观状态冒充成功

#### Scenario: 删除当前歌曲或派发含重复歌曲的歌单
- **GIVEN** 可编辑队列或经授权获得的歌单（普通歌单可包含重复项）
- **WHEN** 删除当前歌曲或派发整单/批量追加
- **THEN** 删除当前项选择下一首（没有后续则剩余最后一首，队列为空按既有 close/idle 处理），保留原播放/暂停意图；派发按 strict_v2 保序去重、映射索引、校验上限 1000，不更改原歌单，不静默截断

#### Scenario: 协同状态或所有权限制
- **GIVEN** Follow、Broadcast、Handoff、连接或 owner 状态限制现有操作
- **WHEN** 从新按钮、跨标签桥或冷启动发起队列编辑
- **THEN** 执行侧沿用已有角色/能力/游标及保护条件，不能绕过协议；丢锁的旧 owner 不继续接受或执行播放意图

### Requirement: Natural-Language Semantic Search and Similar-Track Discovery
网页播放器 MUST 通过登录态薄入口调用既有 `search_tracks_by_natural_language`、`get_similar_tracks`，复用曲目格式、用户上下文及结果限制，不新增检索算法/模型。

#### Scenario: 使用自然语言场景词搜歌
- **GIVEN** 用户位于 strict_v2 播放器搜索区
- **WHEN** 提交自然语言查询（例如深夜安静一点）
- **THEN** 展示现有服务返回的匹配曲目/说明，支持加入队列及立即播放；原普通搜索仍可用

#### Scenario: 选择相似歌曲追加
- **GIVEN** 当前选中一首曲目且允许编辑队列
- **WHEN** 用户查询相似歌曲并明确选择批量追加
- **THEN** 复用现有推荐结果和串行队列操作，一次追加非重复有效曲目；协同限制时不可修改，不承诺持续自动电台

### Requirement: Glitch-Free `strict_v2` Remote Control
`/control` MUST 使用唯一的 `strict_v2` 控制台，分离进度、状态/高亮、队列结构更新，复用远控能力、当前目标和游标，并支持在已有允许的群播参与者中选择设备。

#### Scenario: 高频更新和切歌时保留队列阅读位置
- **GIVEN** 已选 Context 有长队列且用户正在滚动或拖动进度
- **WHEN** 接收 queueRevision 未变化的 playback.update（包括 currentIndex 或 trackId 变化）
- **THEN** 更新进度、状态及当前曲目高亮/信息，不重建未变队列、不重载相同封面、不打断拖拽；提交 seek 使用既有 `player.seek` 命令与能力门禁

#### Scenario: 选择群播目标
- **GIVEN** 可进行 Broadcast 的 authority 和若干支持参与的在线设备
- **WHEN** 用户勾选部分设备并启动群播
- **THEN** 选择在实时刷新中保留，沿用既有 `broadcast.start` intentId、参与者验证与反馈；不改变 Follow 发起、Handoff、群播状态及 effectiveAt 规则

### Requirement: Reuse Existing Remote Queue Replacement Contract
对已确认支持 2026-11-24 增补的普通远控目标，系统 MUST 使用现有 `queue.playItem` + `queueSongIds` 替换并点播；不定义新协议。未知/不兼容目标保持禁用或明确不可用。

#### Scenario: 控制兼容目标替换队列并点播
- **GIVEN** 同用户 controller 已选定唯一在线 authority，Context/连接、canPlay、游标与兼容性满足现有契约，无冲突事务
- **WHEN** 用户选择有序互异的 1–1000 个曲目及有效 queueIndex 发起替换
- **THEN** 现有命令处理候选队列；ACK 仅显示已接受/等待执行；只有对应 authority committed 反馈且 canonical 队列、索引、版本匹配时显示成功

#### Scenario: 拒绝、断线、超时或不支持增补
- **GIVEN** 目标不具备已确认支持的条件，或者替换未得到提交确认
- **WHEN** 尝试替换或等待反馈
- **THEN** 不将候选队列当作已提交，不丢弃 queueSongIds 重发、不改旧队列或放宽协议；明确失败/未知并刷新权威状态。注册版本与 canPlay 本身不是增补支持证据；不存在 Context 时仅用现有允许的准备流程

### Requirement: Accurate Device Monitor Integration
`/devices` MUST 仅向管理员展示 V2 设备监控。按账号、设备身份和绑定读取 Context 权威队列及该设备自身的播放反馈。没有绑定的 V2 设备只显示可核实的设备信息。

#### Scenario: 管理员连续切换不同设备卡片
- **GIVEN** 当前有多个 V2 设备，只有部分设备绑定了 Context
- **WHEN** 管理员连续点击不同卡片且轮询返回数据
- **THEN** 选择持续有效，按账号/设备身份展示明确匹配的 canonical 队列及设备反馈，区分未绑定、协同、离线和过期；旧异步请求不覆盖新选择，数据失败时不伪造实时状态
