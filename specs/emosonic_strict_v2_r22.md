# EmoSonic strict-v2 r22 · 离家交接邀请

修订 `2026-12-31-r22`。所有直接注册端和服务器精确匹配 `2.12.0`。旧缓存重新探测，禁止降级重试。沿用 [r21](emosonic_strict_v2_r21.md) 的十项能力、可选恢复能力、设备与连接身份、时钟、错误和正式交接证明。以下字段集合闭合，时间为服务器 Unix 毫秒，版本为正整数，标识为非空字符串。邀请不授予播放权。

## 请求与回报

| 动作 | 类型 | 请求字段 |
| --- | --- | --- |
| `handoff.offer.create` | command | eventId、sourceClientId、sourceDeviceSessionId、playbackContextId、targetClientId、confirmedAtMs |
| `handoff.offer.get` | state | 可选 offerId。省略时查本机待办。 |
| `handoff.offer.respond` | command | offerId、offerVersion、decision（auto、user、prompt 或 withdraw） |
| `handoff.offer.cancel` | command | offerId、offerVersion |

以上四项的 `system.ack` 负载只有 action 和 offer，只有 get 无匹配时允许 offer 为 null。服务器向发起控制器和指定目标发送 `handoff.offer.changed`（state），负载只有 offer。控制器和目标只能访问同账号下与自己相关的邀请。

offer 必填 offerId、offerVersion、eventId、controllerClientId、sourceClientId、sourceDeviceSessionId、playbackContextId、targetClientId、createdAtMs、autoUntilMs、expiresAtMs、status。可选 targetDeviceSessionId、readyUntilMs、handoffId、reason。状态为 waiting、prompt、ready、started、completed、failed、cancelled、expired 之一。ready 必须含 targetDeviceSessionId 和 readyUntilMs。开始后关联原交接号。拒绝未知字段、非法类型、过期版本及旧连接操作。

## 时序与验收

1. 控制器凭 30 秒内的确认离家事件创建。要求来源是指定会话下真实播放中的独立任务，绑定当前曲目、队列位置和版本。目标允许离线。同一事件重复触发不能重复开始。自动期限和总期限从确认离家起分别为 20 秒和 120 秒。
2. 只有目标当前会话可答复。waiting 允许 auto，超时或目标要求 prompt 后只接受用户主动确认 user。ready 最多有效 5 秒，绑定实际目标连接。撤回或就绪失效不得自动执行。回家、忽略或关闭功能撤销待办。已正式开始的操作只按原交接处理。
3. `playback.handoff.start` 及其 `playback.prepare` 可选成对扩展 offerId、offerVersion（就绪时版本）。仅创建者能为该邀请绑定正式交接，开始时在既有锁内核对源、目标物理连接、就绪、版本和期限。目标只接受本机已批准的本次准备。普通交接不带这两个字段，邀请失败禁止去掉字段重试。
4. 后续仍按 `playback.ready`、带 handoffId 的 `player.play`、`playback.handoff.complete` 和权威归属释放源。准备 8 秒、完成 5 秒。等待网络、通知点击和冷启动不占用这两段时限。超时或回执丢失时先查已关联的交接和归属。重连不能自动重播，不能阻塞独立本机播放。待办可在服务重启后失效，已启动的交接必须保留原有恢复语义。
5. 验收覆盖离线领取、同账号隔离、重复或过期事件、旧连接就绪、取消与开始竞争、手机换网、应用冷启动、蓝牙错误输出、真实起播失败、丢失完成回执、普通交接和本机独立性。不得据实验室协商成功推定生产就绪。
