# 多设备播放 V3 升级与回退 · R6.1

这份指南对应 [3.0.0 契约](emosonic_v3_contract.md) 和验收 A3、E1–E5。以下 “切换” 和 “回退” 是获准操作对应环境后才执行的步骤。本轮仅在隔离副本演练了存储、协议和恢复。没有读取或写入家庭数据库，也没有替换运行中的程序。

## 切换前

1. 对照同一时刻的账号、稳定设备号、设备会话、主副关系和实播，逐台登记。每笔登记包含版本、来源、采样时间和时区、账号与设备代号、会话、条目标识及顺序、位置和模式、参与关系、是否在线、最后确定的操作、归档编号、处置和复核人。私有清单与对外日志分开。缺失项留空并标记待核对。不要把会话凭据、认证信息、推送地址、媒体 URL 或原始音频放入报告。
2. 先停止发起新组、移交和离家邀请。由仍在使用的旧端核实并结清在线 Follow、Broadcast、手动移交及待决恢复。核对每台副设备自己的原队列和暂停位置。用旧控制端撤回仍有效的邀请，核对通知过期。记录最后一次确切结果，不以在线列表中缺席代替终态。
3. 对离线成员保留完整恢复材料及最近有效的入组身份。对失联、结果未知、跨账号、损坏或缺少归属的记录仅归档。上线后先检查是否仍有新播放，再在副本核对旧快照。只有归属明确且用户确实需要恢复时才在独立副本试读个人队列，确认不覆盖更新选择后再由用户选择导入。旧释放、重试、租约和通知均不在新版本执行。
4. 在受限的私有目录各保留一份可验证的切换前一致性备份、程序版本与配置清单。数据库用其一致性备份机制，不能趁 WAL 写入时只拷主文件。保存所有设备的数据，分别核对目录、条数、大小和 SHA-256。备份不进仓库。保留上一整套可安装制品及对应数据读取能力，不为升级删除历史表或清空客户端。

## 存量与新路径

| 面向 | 旧路径与核对项 | 新路径及处置 |
|---|---|---|
| 服务端设备和播放 | `ws_store.py` 中的 Context、设备实况、控制事务与对账、启动恢复、预备、本地意图及移交。按账号、会话、原播放及状态核对，不以新同名设备认领 | `supysonic/emo/ws.py` 只挂载 V3。在线设备和短时命令、普通移交由当前进程管理。进程重启不重发释放。旧读取器用于隔离盘点和回退测试 |
| 服务端成员 | `follow_store.py` 与 `broadcast_store.py` 的租约、广播、意图结果、围栏、参与者、修订、投递、反馈结算、终态恢复、放弃记录及永久移除记录。核对原个人播放、待恢复及终态确认 | `EmoSyncState` / `SyncStore` 按账号和版本共同写入组关系与接收者尚未确认的保留决定。只按精确组、成员批次和操作确认，或被可证明的新决定取代后回收。摘要、部分列表或启动失败均不足以恢复个人队列 |
| HTTP 与退出 | 原面板的 `listUserPlaybackContexts`、`getPlaybackContextWithDeviceStates`，旧退出等待、写屏障和恢复任务 | `supysonic/frontend/__init__.py` 走 `playback_devices_v3` 和应用上的 `emo_v3`，区分当前账号与管理视图。`supysonic/server/gunicorn.py` 退出不再调度旧协议恢复。退出前另存待核对清单 |
| Flutter | 逐账号盘点 OfflineStore 的 `strict_recovery` 文档，包括 `handoff_v1`，以及旧偏好或文档 `strict_v2_playback_context_snapshot_outbox_r11`、`strict_v2_follow_recovery_r18`、`strict_v2_broadcast_original_task_recovery_r18`、`strict_v2_broadcast_start_intent_r18`。另存普通队列及离线索引 | `playback_queue/current` 保留重复条目的独立身份及原序。`playback_pre_sync_v3` 按账号和设备保存入组前个人状态与待确认信息。普通移交只写常规队列。启动只恢复最近完整保存并保持暂停，不能依据旧交接重播或清源 |
| Web | 按浏览器配置、来源域和账号核对旧 `emosonic.webPlayer.broadcastRecovery.v2`、`playbackContextId.v2`、`deviceSessionId.v2` 及对应账号分区、`emosonic.webControl.broadcastIntent.v2:*`。旧页面所有权仅核对占用，不能当作接手凭证 | `emo_v3_ui.js` 使用 `emosonic.webPlayer.v3.<account>.<clientId>`。保留播放器和控制器既有的 `clientId.v2` 稳定标识。切换时关闭旧页面后再打开同版页面，不清整个站点数据，不复制登录票据 |
| OpenWrt 音箱 | 从该设备实际配置的状态目录核对 `handoff.json`、`follow.json`、`broadcast.json` 和原播放，不能按文件时间猜归属 | `player/src/emosonic_player/config.py` 中 `recovery_scope(server_url, username, client_id)` 产生隔离标识，`queue-v3-<scope>.json` 写普通队列、个人快照和待处理身份。切换时另存，旧文件只读保留 |
| HA 和 Android 随行 | 保留原配对、离家条件与通知配置，核对当前事件、批准、撤回和失效时间。旧通知只对应原邀请，不能移植授权 | HA 仅作控制器。事件 30 秒、自动窗口 20 秒、总时限 120 秒、就绪最多 5 秒。重启不重发旧邀请。手机起播前只复查本机意图、连接、路由、通话、邀请和组身份 |

## 隔离盘点和归档

从服务端仓执行。以下目录均须位于专门准备的私有副本。`init_database` 可能更新副本结构，不能指向运行库或唯一备份。可在独立 Python 进程中执行以下内容，保留原副本和两次盘点结果。

```python
import json
from pathlib import Path
from supysonic import db
from supysonic.emo.v3_migration import inventory_v2

copy = Path("isolated-copy.sqlite").resolve(strict=True)
db.init_database("sqlite:///" + str(copy))
try:
    rows = inventory_v2()
    with Path("before-inventory.json").open("x", encoding="utf-8") as out:
        json.dump(rows, out, ensure_ascii=False, indent=2)
finally:
    db.release_database()
```

盘点器查询 19 个旧模型的标识及状态，不提取任意 JSON 载荷。保留 `row` 与 `record`，区分同一操作的多条记录。`account`、`client`、`session` 不全的审计记录须结合原始材料单独核对。表中状态不能单独证明实际出声、停播或保存。

每次为同一账号、设备和会话准备一个只含指定数据的独立导出目录。先从应用数据副本按来源分开导出，保持文件原样。归档命令不直接读取客户端数据库、完整偏好、浏览器配置或 HA 密钥。用真实隔离标识替换示例参数。

```text
python -B -m supysonic.emo.v3_migration before-export archive-before --version 2 --scope SCOPE --session SESSION
python -B -m supysonic.emo.v3_migration after-export archive-after --version 3 --scope SCOPE --session SESSION
```

- V2 识别上述音箱三文件，以及由对应记录导出的 `handoff_v1.json`、`broadcast_start_intent.json`、`outbox.json`、`web-recovery.json` 和 `departure-offer.json`。V3 接收 `queue.json`、`pre-sync.json`、`relations.json`、`pending-leave.json`，音箱另按 64 位小写十六进制隔离标识匹配自己的文件。未列出的内容不会复制。设备持久库及原始备份须另外保管。
- 新建归档目录，不覆盖已有目录。逐项对照 `manifest.json` 的文件名、长度、SHA-256 和原始清单。只读文件仍须配合适当的目录权限。`archived` 仅表明匹配归档条件。`review`、缺少文件、零复制或没有清单的半成品都应复核，不能用来决定自动恢复。未知来源或无法给出隔离标识的原件单独封存，不填猜测值。
- 复测 `python -B -m unittest -v tests.base.test_emo_v3_migration` 和客户端 `flutter test --no-pub test/remediation/playback_v3_migration_test.dart`。验证旧 Context 可结清、离线成员和孤立审计记录可区分、归档不能覆盖、V3 保存并重启后仍读到重复条目和个人队列、改回旧读写器后前后新增状态都仍在。

## 成套切换、观察与回退

1. 获准构建时核对 `emosonic-build` 的实际工作流和冻结源码 SHA。记录两套程序的版本、协议文件摘要、来源 SHA 和制品摘要。新套包含 Flutter Android / Windows、Python 服务端、同版 Web、音箱与 HA。默认只构建。构建、发布、切换运行环境各自需要相应授权。
2. 获准部署后按现场服务管理方式暂停旧端间操作，完成上面的备份和核对。同一窗口切换服务端及 Web、播放器和控制端。不要让两套控制端同时驱动同一播放。验证旧版本拒绝时不挤掉现连接，旧有效配置只重探 3.0.0，登录成功后才更新协商缓存。本机独播、离线资料与音源访问单独核对。
3. 重启后逐账号核对实际所见队列、实播及在线设备、原入组身份、保留指令和待补报退出。只在完整关系排除在途与保留决定后处理未采纳候选，已经独立选的新曲优先。按 E2–E5 分端实测。记录分开的首声与控制时间，不把控制回执当成出声。
4. 如出现错账号、错设备、旧指令清新队列、意外外放或无法确认数据归属，先停止新增远控，保全双方现状、实播和待决操作。另做一份切换后的一致性备份，包含新增歌曲、用户变动、组关系、个人队列和回执。不要重放未知操作。
5. 获准回退时先用新的隔离副本验证旧程序能读的结构和新增数据差异，再按整套上一版回退。兼容时保留当前数据，无法直接读取时在副本逐条合并并核对后再切换。禁止用切换前整库、偏好文件或队列覆盖切换后新增数据。旧程序不能表示的 V3 状态继续按独立清单保留。回退期间新的 V2 写入也另存，下一次切换前重新比对。核实每台设备播放、队列、个人状态与未结记录后再开放控制。
6. 离线设备恢复联系时先确定账号、设备会话、原始材料及新播放。无法判定就继续保留。旧表、旧记录和回退制品的物理清理另行评估，不能由升级、回退或日常恢复顺带完成。
