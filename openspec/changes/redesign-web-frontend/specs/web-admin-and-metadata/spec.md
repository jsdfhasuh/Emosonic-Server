# Delta Spec: `web-admin-and-metadata`

## ADDED Requirements

### Requirement: Metadata Enrichment Coverage and Budget Observability Bar
管理员元数据工作台 MUST 复用已有配置与 `MetadataBudget.snapshot()`，只读展示覆盖率、日/月预算、预留、剩余、限制与真实重置时间，区分未配置和读取失败，不新增预算计量或调度服务。

#### Scenario: 管理员查看预算与补全进度
- **GIVEN** `/metadata` 可读取当前曲库统计及已配置预算快照
- **WHEN** 页面渲染
- **THEN** 覆盖率使用满足现有 `has_semantic_track_metadata` 语义的曲目数 / 当前有效曲库总数（零曲目显示暂无）；按既有 micro USD 金额和 Asia/Shanghai 周期展示日/月已用、预留、有效上限、安全缓冲、剩余与重置时间，已知受限状态明确提示；不触发外部请求、写账本或重置

#### Scenario: 预算未配置或读取失败
- **GIVEN** 预算未配置，或已配置但快照/配置读取失败
- **WHEN** 管理员打开页面
- **THEN** 分别显示未配置或状态不可用，不能把读取失败当作未启用或零消耗；元数据其他页面能力仍可用

### Requirement: Non-JSON Browser Transitions and Unsaved-Change Guardrails in Metadata Review
元数据收件箱与审阅详情的浏览器操作 MUST 返回可阅读的页面或局部更新，保留原 JSON 调用方；未保存修改时不误报可确认。

#### Scenario: 收件箱确认、忽略或重新打开任务
- **GIVEN** 管理员位于 `/metadata?tab=inbox` 的适用任务状态
- **WHEN** 通过带 CSRF 的表单或异步操作执行确认/忽略/重新打开
- **THEN** 实际成功后返回相应列表/详情及提示、保留有效筛选，不整页展示裸 JSON；失败显示真实错误；已确认/忽略视图只展示适用操作

#### Scenario: 编辑审阅字段尚未保存
- **GIVEN** 管理员修改 `/metadata/review-tasks/<task_id>` 内字段且尚未保存
- **WHEN** 尝试确认或离开/刷新页面
- **THEN** 提示先保存，真实未保存时提醒离开；成功保存后清除 dirty 状态，依据服务端保存结果评估是否可确认，不重复提醒无修改页面

### Requirement: Unified Album Wall Preview Modal and Touch-Visible Card Titles
艺人/专辑墙 MUST 常驻可读标题，专辑轻量预览使用现有曲目和编辑数据，不新增第二套编辑器。

#### Scenario: 手机或桌面点击专辑卡片
- **GIVEN** 管理员访问 `/metadata?tab=albums` 或现有 `/albums` 入口
- **WHEN** 点击专辑
- **THEN** Bootstrap 弹窗层级正确且内部可滚动，展示对应曲目列表及实际可用的整专播放入口；存在对应审阅任务时可进入现有编辑器，不存在时清晰说明或导向现有编辑入口；不使用空壳编辑表单或自动生成无关审核任务

### Requirement: Non-Destructive Task Log Polling
后台任务页 MUST 在既有轮询中保留日志展开及当前阅读状态，并支持手动暂停；不要求新增日志协议或高级日志查看器。

#### Scenario: 展开某次运行日志后自动刷新
- **GIVEN** 管理员在 `/admin/tasks` 展开一条定时任务的日志
- **WHEN** 原自动刷新周期返回最新数据
- **THEN** 对仍存在的同一运行记录保留展开状态，用户可以手动暂停/恢复刷新，不用重做日志服务

### Requirement: POST-Only Credential Binding and Destructive Actions
本次新增或修改的会话认证 Web 状态变更 MUST 使用 POST 及实际服务端 CSRF 检查，继续验证所有权/角色；危险操作明确显示目标对象，保留外部 API 与合法 OAuth 回调语义。

#### Scenario: 用户绑定 ListenBrainz Token
- **GIVEN** 登录用户位于实际资料路由 `/user/me` 或其授权资料页
- **WHEN** 提交 ListenBrainz Token
- **THEN** 使用带 CSRF 的 POST，Token 不进入 URL 或查询串日志，成功后 PRG 回资料页；未授权访问被拒绝

#### Scenario: 通过旧 GET 或无效 CSRF 请求删除或扫描
- **GIVEN** 存在本次迁移的歌单、用户、文件夹删除/扫描、分享停用等操作
- **WHEN** 请求原危险 GET，或提交缺失/无效 CSRF 的 POST
- **THEN** 不发生状态变更；原 GET 返回只读确认或 405，无效 POST 返回明确拒绝；合法 POST 仍需正确角色/所有权才执行
