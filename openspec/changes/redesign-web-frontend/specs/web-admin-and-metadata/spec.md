# Delta Spec: web-admin-and-metadata

## ADDED Requirements

### Requirement: Read-only coverage and budget status

元数据工作台 MUST 只读复用已有配置、`budget_is_configured`、`MetadataBudget.snapshot()` 和语义质量定义。仅管理员有权访问。

#### Scenario: 查看已配置预算与覆盖率
- **WHEN** 打开元数据工作台
- **THEN** 清晰呈现日/月消耗、预留、有效上限、余额、安全缓冲和 Asia/Shanghai 重置时间，区分正常和受限。Progress 与文本使用同一组数字，按 micro USD 正确换算。有效曲库为分母，分子等价于 `has_semantic_track_metadata`，避免逐曲查询。无补全、外部模型调用或账本写入

#### Scenario: 未配置、读取失败或空库
- **WHEN** 配置缺失、账本不可用或有效曲目为零
- **THEN** 分开显示未配置、不可用或暂无数据。读取失败不展示虚假的零花费，空库不产生无效百分比

### Requirement: Metadata review and inbox navigation

审阅和收件箱 MUST 为浏览器提供可读结果，保留原 JSON 调用方和真实未保存状态。

#### Scenario: 确认、忽略或重新打开
- **WHEN** 在筛选后的列表执行有效操作或遇到验证失败
- **THEN** 通过重定向或局部刷新保留筛选、显示结果或错误，浏览器不显示裸 JSON。操作与任务状态一致，保留待处理任务当前问题和已处理任务历史信息

#### Scenario: 修改、保存和离开
- **WHEN** 修改表单、还原原值、保存失败或保存成功后尝试确认与离开
- **THEN** 仅存在实际未保存改动时提醒并避免误确认。保存失败保留输入，成功后依据服务端最新问题更新可确认状态。艺人联想的迟到结果不覆盖当前输入

### Requirement: Album preview with existing edit paths

专辑和艺人卡片 MUST 在触屏上展示可读标题。专辑预览复用 Bootstrap Modal 和现有审阅流程。

#### Scenario: 在桌面和手机预览专辑
- **WHEN** 管理员点击专辑墙的卡片
- **THEN** 弹窗可滚动、可关闭，显示有序曲目及整专播放入口。有对应任务时可进入编辑器，否则说明现状或提供已有路径，不自动生成审阅任务

### Requirement: Stable task logs during refresh

任务页 MUST 允许暂停和恢复轮询，保留阅读状态。

#### Scenario: 在长日志中间阅读
- **WHEN** 展开一个任务的日志，产生新运行记录，自动刷新后手动暂停再恢复
- **THEN** 同一运行的展开状态和滚动位置保持。不同运行不继承旧展开状态，恢复时不重复启动定时器。刷新失败可见并保留上一次有效内容

### Requirement: Protected session mutations

涉及的会话认证写入 MUST 使用 POST 和服务端 CSRF 校验，并继续执行现有角色、对象和账号校验。外部 OAuth 合法回调及独立 API 保留原约定。

#### Scenario: 创建或停用分享与其他受保护提交
- **WHEN** 使用旧 GET、缺失或无效 CSRF、权限不符的 POST，或合法 POST 执行分享创建或停用、歌单与情绪操作、点歌板、删除、扫描、推荐反馈与生成、清空会话或审阅
- **THEN** 旧 GET 只读或返回 405，缺失或无效校验的写入被拒绝。合法请求仍检查所有权及角色，单次操作只产生一次预期变更。JSON 与普通表单均有可读反馈

#### Scenario: 账号绑定和独立校验
- **WHEN** 用户绑定或解绑 ListenBrainz、站内解绑 Last.fm，或通过原有授权流程回调
- **THEN** 站内提交采用受保护的 POST，ListenBrainz 凭据不进入 URL、日志和回显，成功后重定向。Last.fm 外部回调保持兼容。头像、专辑发现、实时浏览器认证已有校验不被移除或碰撞，公开分享读取不受影响
