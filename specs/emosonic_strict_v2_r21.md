# EmoSonic strict-v2 r21

修订 `2026-12-24-r21`，唯一线上协议 `2.11.0`。本文件优先于[基础分卷](emosonic_strict_v2_socketio_server_contract.md)和[接收端任务恢复规则](emosonic_strict_v2_r20_handoff_restore.md)。沿用未修改的动作、权限、设备和连接身份、时钟、队列与控制版本、错误和恢复约束。所有直连播放器、控制器与服务端同批升级，禁止降级或按报错文本试探旧契约。个人实验室协商不代表生产验收。

## 注册（替代分卷 02、03、11a、11c 和 13 的旧版本判定）

登录成功后，`device.register` 的闭合 payload 必须包含 `protocolVersion`、`clientId`、`deviceSessionId`、`deviceName`、`roles`、`capabilities`，可选 `alias` 和 `handoffRestoreVersion`。保留十个布尔能力字段与原依赖关系。

- 版本为精确字符串 `"2.11.0"`。版本缺失、非字符串或不符合三段十进制数字格式（单独 0 除外，不能有前导零）返回 `bad_request`。格式正确但版本不同返回 `not_supported`。在替换同名连接、占用或恢复任何播放任务之前拒绝。
- 注册成功的 `system.ack.payload` 必含 `action=device.register`、两项设备身份、`negotiatedCapabilities` 和 `strictV2`。版本只出现在 `payload.strictV2.protocolVersion`，精确为 `"2.11.0"`。保留当前物理连接的 `connectionNonce`、`connectionEpoch` 及其与消息来源的核对。实验室的 `schemaHash` 和服务端构建标识仍只用于诊断。
- 只有可持久恢复任务的 player 可申请整数 `handoffRestoreVersion: 1`。仅该连接申请且协商了 `playbackPrepare` 与 `effectiveAtPlayback` 时才可在回执 payload 同级确认该整数。其余连接省略，版本相同。纯控制器可发起交接，不能接收。无恢复能力的合格接收端须空闲。
- Flutter 读取同一服务器上的合法 `2.9.0`、`2.10.0` 本地配置时自动重新探测，仅发 r21 注册。旧缓存和旧连接不能授权本次动作。握手失败保留账号、队列、待恢复数据与本机播放。

## 交接（替代分卷 05 §5.4、REQ-082、分卷 13 第 95 至 99 项及 r20 源端限制）

发起者、源与目标按既有权限分别校验。源须在线，是当前任务的权威设备与会话，持有非空合法队列，索引、曲目、epoch、时钟、能力和控制版本有效，无未结算控制或互斥任务。本次物理连接的真实 `DevicePlaybackState` 须满足 `clientSeq >= 1`、`appliedControlVersion == controlVersion`。队列回执、任务快照或内部基线不能代替反馈。

| 源端实况 | 准入与提交进度 |
| --- | --- |
| `playing` | 采样与接收年龄均不超过 2000 ms，沿用按倍速推算到计划时刻的规则。 |
| `paused`、`stopped` | 保留已确认的静止位置，允许长期静止。0 表示所选曲目开头。等待预载不会增加进度。 |
| `idle` 或空队列 | 拒绝并返回 `queue_required`。未确认、连接不符或过期的播放实况按既有冲突规则拒绝。 |

采样不得超前超过 50 ms，位置非负，倍速合法。静止源仅免除播放中专用的两个年龄上限。冷启动只有合法暂停元数据时，恢复与注册就绪无论谁先完成，均通过正常队列同步和 `playback.update` 产生本次连接的 `paused` 反馈。用逻辑位置填写 `positionMs`，不加载音源、不临时播放或改音量。确认后才开放切换。

- 服务端冻结身份、队列、索引、状态、位置、倍速和版本。静止源 `playback.prepare` 和带 `handoffId` 的 `player.play` 使用同一位置。保留至少 250 ms 提前量和临时 N+1 控制版本。已知曲长且到达曲尾时提交前以 `failed / source_changed` 结束。
- 准备、就绪及提交后至完成前，静止状态可重复采样但位置必须相同。进度向前或向后变化、用户操作、状态、曲目、倍速、归属或版本变化先完成时，以 `failed / source_changed` 结束，撤销临时任务，迟到证明不切换归属。源断线按 `cancelled / source_disconnected`，目标断线按 `failed / target_disconnected`。
- 目标仍须在计划时刻实际起播并通过 `playback.handoff.complete` 提交 playing 证明。暂停在 74000 ms，预载 3 秒，计划起播后 400 ms 按 1.25 倍速采样，期望进度为 74500 ms。仅有效 complete 的原子提交切换归属。原静止源保持静止，迟到 release 不影响新任务。保留目标的持久备份、连续接管、结束与末曲自然结束恢复规则。

## 群播与验收

`broadcast.start` 仍要求正在播放且已结算的源。Follow 规则不变。Flutter 待播与启动中均属客户端状态。确认时自动选本机，显式点歌后本机独立起播，确认 playing 后才提交显式非空的远端列表（最多 20 台）。发送前取消不得发包，发送后只核对原意图并按匹配的群播 ID 停止本组，不能重建已取消的群播。待确认期间不宣称已停止。

验收需覆盖不同能力使用相同版本、旧注册不顶掉有效设备、冷启动 01:14、停止在 0、准备和提交后的进度变化、合法与迟到证明、目标原任务恢复、弱网取消与部分设备离线。断开实时连接不得阻断本机点歌、拖动、自然结束和自动切歌。
