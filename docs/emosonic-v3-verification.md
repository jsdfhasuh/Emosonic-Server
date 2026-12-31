# EmoSonic V3 服务端自动化验证 · R6.1

验证对象为当前工作区的 Python 服务端。下文沿用定稿 `verification.md` 的编号，只记录本机服务端和离线跨端联测能观察到的行为。播放器输出、UI、移动系统、真实网络和设备安装另验。表内“通过”限于所列范围。跨端或实机条件仍在右栏列明。

**最终隔离全量通过。** 第八轮在专用源码副本执行 `python -B -m unittest -v` 共 2757 项，2745 项通过，12 项跳过，无失败或错误，耗时 609.462 秒。74 个 V3 用例全部通过，含 7 项主副同刻调度、5 项迁移及两项跨端联测。目录监控删除同前缀文件夹的回归通过，未再出现预热任务误读其他测试临时库的日志。后文各轮数字用于追溯故障修复，不能与本轮累加。

## 环境与范围

- Windows 本地现有 supysonic Python 3.11.14 环境，固定虚拟时钟和临时 SQLite。没有使用运行中的音乐库、远端部署、真实用户配置或设备。Python 使用 `-B`，数据库临时目录由 `TEMP`、`TMP` 和 `TMPDIR` 指向本次验证目录。
- `supysonic/web.py` 只通过 `supysonic/emo/ws.py` 挂载 V3。路径 `/emo/ws`，命名空间 `/emo`，事件 `message`。保留原实验室能力开关、身份与会话限制。现有历史 V2 回归通过 `tests/base/legacy_emo.py` 仅在测试时挂载归档入口，历史退役 CLI 单独加载。升级演练直接读取旧存储，不向旧 Socket 发请求。
- 共同输入见 `specs/emosonic_v3_examples.json`，字段、上限、错误及消息类型见 `specs/emosonic_v3_wire.json`。脱敏回放 `specs/emosonic_v3_replay.json` 来自实际 V3 服务端消息。重放不包含用户凭据或音频。
- `tests/base/test_emo_v3.py` 中 `TestSocket` 用 Flask-SocketIO 测试客户端与真实应用、数据库交互，`TestProtocol` 严格验包，`TestPlayback` 对生产 Account 执行验证后的请求，记录各设备实际收到的消息、顺序、次数及持久状态。以下省略测试方法前缀 `test_`。
- `tests/base/test_emo_v3_interop.py` 运行 Node 的 Web Wire、Player，Python 音箱协议与播放器及相邻客户端仓的 HA 控制器。播放设备和底层传输由本地替身代替，服务端走实际命名空间。前置条件为可执行 Node、音箱依赖、Python 3.11 或更高版本及 HA 源码，后者也可由 `EMOSONIC_HA_COMPONENT` 指定。
- `tests/base/test_emo_v3_migration.py` 使用单独数据库、导出的样例文件及新建归档目录。无法确认归属的导出仅待核对，绝不据此起播。
- 独立 Python 进程中用 TestSocket 打开新库、注册并上报 V3 实况，检查 `sys.modules` 未加载 `supysonic.emo.legacy_ws`。向此连接发送 `playback.context.ensure`、`queue.context.sync`、`follow.start`、`broadcast.start`、`playback.handoff.start`、`playback.update`，六项均返回 `not_supported`。EmoPlaybackContext、EmoBroadcast、EmoFollowSafetyLease、EmoPlaybackHandoff 四张表各有 0 条记录。

## 命令与实测

```text
python -B -m unittest -v tests.base.test_emo_v3 tests.base.test_emo_v3_interop tests.base.test_emo_v3_migration tests.base.test_emo_strict_v2_safety tests.base.test_emo_logging tests.base.test_access_logging tests.base.test_emo_ws_state tests.base.test_emo_web_handoff_wire tests.base.test_emo_web_strict_v2 tests.base.test_emo_web_strict_v2_fixtures tests.frontend.test_device_alias_display tests.frontend.test_player tests.frontend.test_web_strict_v2
```

隔离重点回归执行 167 项，166 项通过，耗时 14.166 秒。仅 `test_gunicorn_worker_interrupt_drains_mounted_emo_app` 因当前 Windows Python 环境缺少 gunicorn 跳过。另以 `python -B -m unittest` 在隔离源码副本执行服务端发现套件，副本取 Git 所列源码和测试数据，排除被忽略的本机运行配置。

第一轮全量副本在 Web 与协议迁移并行期间创建，2681 项中有 30 个失败、20 个错误、11 个跳过。随后修复 V3 数据库统一出口、历史 ws_state 按包导入、浏览器标记前缀及 Web 历史夹具边界。V3 中途修正的项目和并发修改后的 Web 六个测试模块均已在上列重点回归复测。

第二轮隔离副本执行 2726 项，耗时 925.590 秒。4 个失败、7 个错误、12 个跳过。错误均为 Windows 删除临时文件时的 WinError 32。上一轮涉及播放协议、Web 入口的失败和导入错误已清除。

第三轮隔离副本执行 2735 项，耗时 909.160 秒。识曲模块直接导入数据库内部包触发 1 个分层断言失败。3 个错误发生在 Windows 临时 SQLite 清理时，分别是历史 Socket 启动恢复、历史移交清理恢复和推荐语义上下文测试。已将识曲序列化函数改经数据库统一出口转发，原分层断言保留。数据库清理只在 Windows 文件占用时短暂重试，上述三例连续三轮共 9 次通过。随后联合执行下列模块、协议测试、数据库分层测试和这 3 个用例，372 项中 371 项通过、1 项跳过，耗时 52.614 秒。

第四轮隔离副本执行 2738 项，耗时 874.799 秒。2724 项通过、12 项跳过，无断言失败。推荐归档和元数据分页测试各有 1 个 WinError 32，均只发生在清理临时库时。两例单独重跑 5 轮共 10 次通过。元数据分页改用同一个清理函数，每次退避后回收不可达对象，超过重试次数仍抛出错误。随后联合重跑含 `tests.base.test_recommend`、数据库分层、限流、待播、交棒、音箱、HA 和 Web 在内的 404 项，403 项通过，耗时 49.029 秒，仅跳过 gunicorn。

第五轮隔离副本执行 `python -B -m unittest -v` 共 2748 项，2736 项通过，12 项跳过，耗时 769.843 秒。没有断言失败、清理错误或其他错误。包括 4 项升级和回退演练、待播关联、限流、提前交棒和两个端侧联测。该轮冻结时尚未纳入后续主副同刻计划。

第六轮隔离副本执行相同命令，共 2754 项，2742 项通过，12 项跳过，耗时 973.660 秒。无断言失败或用例错误。该副本包括 D8 六项计划测试。冻结后对 `ws.py`、`v3_runtime.py`、`v3_sync.py` 和 `v3_handoff.py` 的断连和首份实况处理另做以下增量回归，日志用例的后台线程隔离单独复测。

第七轮隔离副本纳入了全部断连处理、日志夹具以及 19 表历史记录盘点。共 2757 项，2744 项通过，12 项跳过，1 项错误，耗时 738.184 秒。74 项 V3 测试全部通过，日志测试不再残留后台预热报错。唯一错误来自目录监控测试删除临时音频文件遇到 WinError 32，见下表。

在工作区重跑 D8 及浏览器重连修正后的重点回归共 413 项，412 项通过，耗时 65.989 秒。补入派发期间同步断连的回归后再次执行 414 项，413 项通过，耗时 57.836 秒。两轮均仅缺 gunicorn 的一项跳过。范围包括全部服务端 V3、联测、迁移及上列协议、下列 Windows 夹具相关模块，另含数据库分层、推荐及第三轮清理报错的三项。覆盖主端成员身份尚未确认、进度包早于首份完整组内实况，以及向在线设备推送时同步断连。独立 Chrome 重连复测 105.259 秒通过，开启后台 `v3_message_failure` 失败断言后未再出现异常，见端侧记录。

### Windows 夹具与测试清理的独立核查

以 `git archive 90cbca2` 新建只含源码和样例的副本。先后两轮出现的 14 项其他问题在该原提交上复现 3 个断言失败和 5 个 WinError 32。第二轮工作区副本以相同的 14 项复现 4 个断言失败和 5 个 WinError 32，额外失败为工作区已有 `recognition_library.py` 直接引用 `.db_layer.serializers`。

| 原因 | 仅测试侧的处理 | 复测 |
|---|---|---|
| `test_artist_info2_urls` 与 `test_cli` 两项前台扫描在临时目录删除时仍持有日志文件 | 在目录退出前调用现有日志处理器关闭函数 | 通过 |
| SQLite 测试连接退出事务后仍持有文件，后台、搜索、元数据测试在整套运行时出现不固定的临时数据库占用 | `test_schema_migration_20260502` 显式关闭两次连接。TestBase、元数据评审、后台和历史 Socket 测试只对 WinError 32 回收不可达游标后有界重试，仍失败就报错 | 修后 14 项对照中无占用错误，日志和数据库清理相关 9 模块 115 项通过 |
| `test_delete_hierarchy_cleans_related_state` 和 `test_delete_hierarchy_cleans_metadata_for_child_folder_id_deletion` 硬编码 POSIX 分隔符，`test_scan_folder_logs_start_and_end` 期望未转义的 Windows 路径 | 先在隔离副本用原生路径组成文件夹和曲目夹具，日志期望包含引号和反斜线转义。保留删除数量、对象和日志内容断言 | 隔离副本三个模块通过后在工作区同样复测通过 |
| 隔离全量日志中有 `artist-chart-prewarm` 运行到其他用例的临时库，报缺少 artist 表。独立运行 `test_daemon_run_logs_listening_and_watcher_started` 后枚举线程，发现该监听日志用例退出后仍有 2 条真实调度线程 | 同已替换的监听器和监视器一起模拟调度启动，保留原有日志断言并断言调度启动调用 1 次 | 第六轮副本冻结后修正。独立重跑残留线程为 0，`tests.base.test_daemon_logging` 的 10 项均通过，耗时 0.043 秒 |
| `test_directory_delete_keeps_prefix_sibling` 在数据库可见两条记录后立即删除 album 目录，此时临时 MP3 仍可能被占用 | 只在 WinError 32 时按测试的现有监控等待间隔重试一次。再次失败继续抛错，保留真实目录删除、同前缀目录及曲目全部断言 | 独立打开测试文件额外保持 120 毫秒，修前复现，修后第 2 次真实删除成功，3.083 秒通过。另跑 `tests.base.test_watcher` 32 项全部通过，耗时 68.030 秒 |

上述 Windows 夹具修正不涉及库文件、扫描或数据库生产逻辑。联合执行上列协议测试以及下列模块，并增加同一次采纳的较新进度先到时的补报回归后，执行 353 项，352 项通过，耗时 51.531 秒，仅跳过 gunicorn。

```text
tests.api.test_artist_info2_urls tests.base.test_cli tests.base.test_metadata_provider_backoff tests.base.test_metadata_review_task_model tests.base.test_schema_migration_20260502 tests.base.test_track_metadata_background tests.base.test_track_metadata_filter tests.base.test_natural_language_track_search tests.frontend.test_metadata_review_workspace tests.base.test_db tests.base.test_track_metadata_enrichment tests.base.test_scanner_helpers
```

独立枚举最终副本跳过的用例，Windows 转码 6 项、非法编码或只含空格的文件名 2 项、MySQL 和 PostgreSQL 测试连接未配置各 1 项、缺少 gunicorn 1 项、需显式启用的 Playwright 浏览器测试 1 项。浏览器的独立运行见端侧记录。未运行依赖外部网络的 `tests.net.suite`。

## 真实本机 Socket.IO 联测的复跑方式

从服务端仓根目录执行 `python -B -m tests.base.emo_v3_loopback --directory <未创建的专用临时目录>`。进程仅监听 127.0.0.1 的随机端口。它使用独立 SQLite、随机账号与一次性密码。Python 音箱 `speaker/session-speaker` 和纯控制器 `ha/session-ha` 通过本地 Socket.IO 登录并核实初始空队列后才会打印 Ready 及配置文件路径。音频使用内存替身，不访问真实歌曲。

将该路径交给客户端测试的 `--dart-define=EMO_V3_LOOPBACK_FILE=<路径>`，不要输出配置内容。完成后在该目录内新建空文件 `STOP`。默认 1800 秒自动结束，可用 `--seconds` 指定时长。进程退出时删除自己的数据库、队列样例、配置文件和目录。真实播放、真机安装及远端环境均不在此脚本范围内。

本机实测中，Python 侧先通过轮询传输完成两台设备登录。另起 WebSocket 客户端通过 Engine.IO 和 Socket.IO 接入 `/emo`，登录、注册、列出 3 台设备均成功。正常退出后该临时目录已不存在。测试脚本单独处理升级后由 simple-websocket 接管的连接，以免 Werkzeug 在对方已关闭时再次生成 HTTP 响应。

### 连续操作和限流

可在 `tests.base.test_emo_v3` 中单独复测以下用例。

- `TestSocket.test_dispatched_result_has_its_own_bounded_budget` 和 `TestSocket.test_new_membership_can_report_its_first_full_state_after_progress_limit` 验证真实应用收发。
- `TestProtocol.test_receipt_budget_remains_bounded_independently_of_normal_traffic` 验证各项仍有限额。
- `TestPlayback.test_receipt_budget_requires_dispatched_work_on_the_original_connection` 对照原连接、其他设备、换连接、退组、过期和错入组号。
- `TestPlayback.test_idle_to_play_without_stopped_snapshot_is_a_control_only_once` 和 `TestSocket.test_local_playback_proof_uses_control_not_passive_progress_budget` 验证待播起播的首次关联和主动控制额度。

Flutter 连续驱动相同音箱的回环实验里，第三轮开始前 60 秒音箱已发送 128 条消息，普通反馈峰值超过每秒 10 次。音箱已执行 `queue.append`，但服务端返回 `command.result` 的 `rate_limited`，提示等待 2985 毫秒，控制端超时。临时队列文件证明重复操作确实各追加一次。

两个独立 Socket 测试分别将普通请求预算和每秒被动反馈预算降到 1，修正前均能复现，修正后均通过。服务端仅为当前连接能与在途操作逐项匹配的回执、当前角色的首次完整上报或准确匹配的保留确认单独计数，沿用现有每分钟及每秒限额。普通请求和主动控制限额保持原值。过期操作、无关命令号、错误组版本、已处理的重复结果均不能借用这些额度。音箱将普通成功命令实况放入 `command.result` 一次发送。测试脚本记录动作、是否有命令号、版本和错误码，不输出用户凭据与报文内容。

本机空队列点歌时，播放器可能先依次上报 stopped、paused、playing，随后才确认原命令号。保存同一连接、成员关系、队列、意图和条目的首次起播关联，带命令号的确认仍按主动控制限额计数。后到的异号、新意图和旧成员身份不能沿用之前的关联。实测四次连续 Flutter 测试通过，含双向交接、普通和快速交棒、本机与空音箱待播。八次带 `playCommandId` 的建组均收到了准备回执。第四轮开始前，音箱 60 秒内已发 163 条消息，音箱端没有回执被拒。Flutter 测试高峰仍能触发正常进度限流，待播确认和组建立均成功。已关闭回环服务并检查临时数据库、账号配置目录已清除。

## A · 契约与基线

| 编号 | 证据 | 服务端实测与剩余验证 |
|---|---|---|
| A1 | shared_samples、shared_action_dictionary_matches_executable_validators、browser_prefix_does_not_exclude_regular_accounts、closed_wire_rejects_source_execution_identity_or_start_timestamp、registration_provenance_account_isolation_and_replacement、两项 interop | 通过。正反注册、条目、原序及边界字段逐项校验，跨账号不可见，替换后旧连接和旧 nonce 均不能控制。客户端本机回调保护另验。 |
| A2 | registration_provenance_account_isolation_and_replacement | 通过。2.9.0、2.10.0、2.11.0、2.12.0 被拒，原同名设备仍能上报。缓存和对旧服务端的探测由客户端验证。 |
| A3 | close_old_restart_v3_then_read_with_old_store、offline_and_unknown_records_archived_without_overwrite、offline_participant_is_inventoried_but_never_auto_restored、scoped_speaker_queue_survives_downgrade_including_backup、audit_without_owner_cannot_authorize_recovery | 隔离样例通过。待恢复的离线成员在重启后仍可盘点，身份不明的文件只标记待核对。缺少原广播的修订记录不能提供恢复授权。不同账号的音箱文件没有混入归档。真实数据库、家庭断网设备文件未接入。 |

## B · 遥控与队列

除仓内回归外，复用 `TestInterop` 的临时数据库、真实音箱协议、播放器和替代 mpv 的 `Audio`，另做 6 次隔离演练，均通过，共 3.377 秒，未计入服务端发现套件。控制端按共同样例注册，用实际 `/emo` 处理程序下发命令。每次成功后逐项比对回执内快照、服务端现状、音箱内存和刚从临时文件读回的播放状态，核对实序、原序、当前条目、索引、位置和播放状态。每项新建独立环境。下表给出复测输入和实际结果。

| 隔离演练 | 操作和实测 |
|---|---|
| 空队列 | 分别向空队列追加 A、无锚点插入 A，每次都在第一项 0 毫秒暂停，模拟音源装载 0 次。直接点播 A 后起播 1 次。 |
| 连续下一首和追加 | A₁、B、A₂ 从 A₁ 连发两次下一首，依次到 B、A₂。追加 C、同号再发、新号再发后分别有 4、4、5 项。音箱实际只收到 2 条追加。 |
| 重排 | A₂ 跳到 74000 毫秒，追加 X 再移至 A₁ 前，将 A₂ 移到 B 前。实序为 X、A₁、A₂、B，仍在 A₂ 原位置。删除 B 后重用它作锚点返回 `item_missing`。将 X 移末尾后原序为 A₁、A₂、X。全过程只装载一次 A。 |
| 模式与保留 | A₂ 跳到 74000 毫秒，随机、单曲循环、1.25 倍、暂停、关随机后恢复 A₁、B、A₂，仍选 A₂。保留当前，再开随机与列表循环，实序与原序只剩 A₂，仍在 74000 毫秒暂停。 |
| 迟到和过期选择 | B 自然前进至 A₂ 后沿用旧选择保留 B，服务端返回 `item_missing`。在 A₂ 播放到 1200 毫秒时删除 B，A₂ 仍在原位置，全程只装载了 B 和 A₂ 两次。删除 B 后持旧版本全清返回 `target_changed`，改用当前版本清空成功。 |
| 删除当前项 | 在播删 B 后 A₂ 从 0 继续，暂停删 A₂ 后 A₁ 在 0 暂停，最后删空进入 idle。 |

| 编号 | 证据 | 服务端实测与剩余验证 |
|---|---|---|
| B1 | immediate_queue_anchor_and_clear_all_semantics、volume_separate_from_playback_and_controller_role、ha_controller_drives_speaker | 通过。空队列可接收追加、无锚点插队和音量命令，没有隐式播放。实测 0 与无测量值分离。控端焦点及手机实际播放另验。 |
| B2 | order_dedup_and_adjacent_absolute_assignments、same_command_id_on_two_controllers_is_not_deduplicated、上表连续下一首和追加 | 通过。两条下一首依序派发，同号同内容追加只发一次，新号再发，同号异内容被拒。两台控端的同号追加各发一次。 |
| B3 | shared_samples、immediate_queue_anchor_and_clear_all_semantics、上表重排 | 通过。条目移动格式和已消失的 beforeItemId 受检，插入和移末尾后保持所选条目及位置。 |
| B4 | group_member_handoff_keeps_exactly_one_unconfirmed_decision、immediate_queue_anchor_and_clear_all_semantics、上表模式与保留 | 部分通过。移交复核实序、原序、倍速及模式，旧保留锚点失效。重读持久文件通过，真实设备重启另验。 |
| B5 | thousand_items_progress_and_versioned_pages | 通过。1000 项分两页各 500 项，末页完整，重复进度限频，缺版本发一次补取，乱序旧包拒绝，未改回旧队列。系统媒体组合另验。 |
| B6 | registration_provenance_account_isolation_and_replacement、queued_command_stops_at_registration_or_scope_change | 部分通过。注册替换不合成播控、不改投。各端音源可用时的自然曲终和重连待本机或设备验证。 |
| B7 | queued_command_stops_at_registration_or_scope_change | 通过。入组后不派发此前排队的单机清空，连接替换后不补发追加。识曲和滚轮由客户端验证。 |
| B8 | 无服务端可判定的界面结果 | 待客户端和真机验证。服务端不决定弹层尺寸、控件位置或焦点。 |
| B9 | shared_samples、immediate_queue_anchor_and_clear_all_semantics、paused_group_anchor_and_actual_clear | 通过。all 不带条目，keepCurrent 严格匹配条目，实际空状态上报才解组。弹窗及取消另验。 |
| B10 | shared_samples、paused_group_anchor_and_actual_clear、上表删除当前项 | 部分通过。按条目标识检查快照和真正删空的组关系，音箱模拟音源装载与删除连续性通过。锁屏另验。 |
| B11 | volume_separate_from_playback_and_controller_role | 部分通过。音量仅投指定成员，旧序号不能覆盖新值，HA 无播放能力。Android 实体键及偏好待真机。 |

## C · 移交与离家接力

另用 `TestPlayback` 的虚拟时钟、独立会话和相同样例，逐次重置做 6 个隔离故障演练，6 项通过，耗时 0.012 秒，未重复计入发现套件。

1. 独立源移交给两人组唯一副设备，确认前组不变，确认后组消失，目标保有 A、B、A 和正确保留指令。只有独立源收到一次释放。
2. 独立源移交给三人组的一台副设备，原主继续，上报新意图后只有仍在组内的另一副设备收到推送。重建服务端仍能读到接收者的保留指令。
3. 独立源移交给另一组的主设备，接手成功才结束该组。无关两人组完全不变，没有原副设备收到接手曲目，也没有额外保留指令。
4. 等待副设备接手时另一成员退出，旧完成回报返回 `target_changed`，保留当前成员，未释放、未保留。
5. 正在交棒时移出另一副设备，候选虽报已保存，原组范围已变化。服务端拒绝采纳，未释放，未留下保留指令。
6. 接手结果未到时重建服务端，原组仍在，短期操作与释放均不存在。目标重连后补发旧完成回报为 `not_found`，没有追清源播放。

| 编号 | 证据 | 服务端实测与剩余验证 |
|---|---|---|
| C1 | web_speaker_handoff_and_sync、c11_merge_while_waiting_and_after_dispatch | 通过。真实 Web 点播 A、B、A 的第三项后，音箱接收一次执行指令，成功后 Web 收到释放。缺实况才补取。首声和重启恢复另验。 |
| C2 | manual_target_fresh_baseline_timeout_not_extended_by_merge、new_intent_same_occurrence_or_replacement_cannot_release、group_change_even_when_returning_to_same_independent_target | 通过。派发使用目标现状的版本 8，换连接、换组再退或新意图使旧采纳失效。预载回退由播放器验证。 |
| C3 | c12_independent_deadline_and_single_release、new_intent_same_occurrence_or_replacement_cannot_release、supplement_after_fresher_target_progress_never_rewinds_or_overwrites_intent | 通过。自然换项仍可清源，重复成功只发一次释放。同一采纳的较新进度先到时保留较新位置，主动改变意图不释放。漏回执后的本机状态另验。 |
| C4 | group_member_handoff_keeps_exactly_one_unconfirmed_decision、cross_group_target_follower_only_leaves_requested_group | 通过。接手副设备仅收到属于自己的决定，退出后的剩余成员关系保持。保存和重启实际队列另验。 |
| C5 | offer_dedup_approval_dispatch_and_natural_advance、offline_phone_claim_and_deadlines、offer_source_change_before_dispatch_rejects_and_group_never_auto_accepts | 通过。重复离家不重置，21 秒降为主动，5 秒就绪到期，120 秒不可领取。派发前换曲拒绝，派发后自然推进可完成。通话、蓝牙和通知另验。 |
| C6 | group_member_handoff_keeps_exactly_one_unconfirmed_decision | 通过。正式接受后才结束源组并保留目标，普通副设备无保留决定。按钮、音源复用及暂停起播另验。 |
| C7 | cross_group_target_follower_only_leaves_requested_group、started_leader_does_not_publish_to_previous_group_or_authorize_source_clear | 通过。跨组仅移出接收者并结束源组，原主独立接手的新队列没有推给原组。实机多设备另验。 |
| C8 | failed_play_does_not_break_its_original_group_or_release、failed_commit_retains_membership_and_no_release | 通过。预载失败与数据库提交失败均保留原组，不释放源，不写错误保留指令。通知丢失后的本机恢复另验。 |
| C9 | ledger_survives_restart_and_competing_writes_fail_closed、new_intent_same_occurrence_or_replacement_cannot_release | 部分通过。重建 Account 仅恢复组和未确认决定，移交不持久化，不跨连接追清。断电、重叠出声另验。 |
| C10 | c10_only_reachable_occurrences_can_complete | 通过。178 秒开始、180 秒曲长时，1.99 秒的同歌不同条目被拒，2.5 秒的列表循环首项 500 毫秒获采纳，静止源换项被拒。倍速、单曲循环、缺曲长的实际接续由播放器验证。 |
| C11 | concurrent_controllers_get_only_one_handoff_play、c11_merge_while_waiting_and_after_dispatch、c16_revoke_during_preload_and_late_completion | 通过。两个真实 Socket 控制端并发获得同一交接号，目标只收一次 play。等待快照及派发后均能合并，改投或换授权返回 busy，没有排队续切。 |
| C12 | c12_independent_deadline_and_single_release、late_or_unsaved_result_never_releases、manual_target_fresh_baseline_timeout_not_extended_by_merge | 通过。服务端 8.1 秒成功仅释放一次，11.9 秒合并不延长时限，12.1 秒首次结果不释放，协议拒绝起播时间戳。另见[未校时音箱的三轮真实回环](emosonic-v3-endpoints.md)，目标 7,922 毫秒起播获采纳，预载至 8,094 毫秒未起播，12,109 毫秒才回报未清源。 |
| C13 | late_or_unsaved_result_never_releases、c10_only_reachable_occurrences_can_complete、c12_independent_deadline_and_single_release | 通过。written 和 equivalent 可采纳，skipped 和不可能的同歌条目均不能释放。落盘保护由播放器验证。 |
| C14 | started_leader_does_not_publish_to_previous_group_or_authorize_source_clear | 通过。丢回报时 B 未推送给原组。到期后原组仍不可查 B 或向 B 发下一首。新完整独立实况核实原范围后才结束组，没有清手机。 |
| C15 | offer_source_change_before_dispatch_rejects_and_group_never_auto_accepts、manual_speaker_approval_is_a_single_explicit_version | 通过。组内自动批准被拒，主动批准检查当前组身份。自动外放被拒，明确批准仅递增一次版本。真实蓝牙转外放另验。 |
| C16 | c16_revoke_during_preload_and_late_completion、cancel_then_pause_checks_original_playback_before_routing、cancel_then_ha_pause_revalidates_after_earlier_command、ha_controller_drives_speaker、ready_invitation_cannot_cross_membership_or_existing_expiry | 通过。撤回后不清源，已派发不误发暂停。跨端联测由 HA 创建和撤回邀请，仅暂停原音箱，三条队列与原序均保持。排队时原播放变化则取消，临近总时限开始也不延长邀请。服务端没有起播前二次确认。换网、输出与通知实际效果另验。 |

## D · 一起听与恢复

### 主端和副端同一生效时刻

- 仅对组和主端完整基线一致、目标条目及动作结果可确定的播放、暂停、跳转、倍速、上一首、下一首和明确选项发送计划。主端原命令和每个副端的 `sync.state.push` 使用同一 `planId`、`basis` 和 `effectiveAtServerMs`。提前量 300 毫秒。计划快照保留原 `stateSeq`，按生效时刻预估位置，不写回服务端真实队列。曲尾不明、播放中缺曲长、滞后、组主未确认成员身份及暂停后不同端切歌语义不统一时，仅由主机执行，按真实结果立即同步。
- 服务端对原设备范围下发 `sync.plan.cancel`，不改投新连接。预约播放被暂停、跳转或另一次点歌取代时先取消，心跳和音量不取消。相对动作仍逐次排队，下一项计划使用前一项实际结果。已执行实况不重复增加 300 毫秒。
- Flutter 与 Python 音箱经本机 Socket.IO 双向联测，首个播放和成员推送的时间同为 1798733655079 毫秒。约 65 毫秒后原计划分别取消一次，替代暂停同为 1798733655144。两次下一首分别计划在 1798733658326 与 1798733658686，未合并。随后点选同一条目重播时，Flutter 首轮返回 `prepare_failed`。
- 修复同一条目重播后，`test/integration/emo_v3_loopback.dart` 连续 3 轮均通过。两端轮流担任组主，6 个被取代的播放计划各向主副发出 1 次取消。并发按两次下一首后均从 C₁ 到 C₂，两端当前条目标识相同。重播 C₂ 时，主端 `queue.playItem` 与成员 `sync.state.push` 的计划摘要及生效时间分别为 `52e5f709adde`／1798733889827、`eb8ab7265211`／1798733896536、`5a8e6b8bd532`／1798733902629。另有 6 次关联本机或空音箱点播的 `sync.start`。普通状态上报仍触发 12 次限流，命令回执、移交及组控制未收到限流错误。回环退出后已确认一次性配置目录删除。
- 独立复用 `TestInterop`、两套音箱协议及播放器，记录两个模拟音频适配器的方法调用。首轮 2 项通过，5.049 秒。发令后 100 毫秒内没有提前触发，实测播放事件间隔 31 毫秒，暂停事件间隔 0 毫秒。另一次在预约播放发出 65 毫秒后暂停，两个适配器均未触发播放。第二轮增加双下一首和同条目重播，共 3 项通过，7.984 秒。该轮播放和暂停事件分别相差 47、16 毫秒。两端均到 A₂，重播同一条目前后各装载 3 次，没有额外装载。此处仅记录本机软件事件间隔，真实声学偏差待测。
- 严格核对当前成员的连接和首份完整实况后，再跑上述双音箱隔离演练，3 项全部通过，耗时 7.469 秒。播放、暂停调用间隔分别为 15、15 毫秒。修复派发期间断连后再跑 3 项均通过，耗时 7.384 秒，播放、暂停调用间隔分别为 31、0 毫秒。取消后两个适配器的播放调用仍为零，重播后每台仍共装载 3 次。
- 服务端 `[[QUEUE_SYNC]]` 记录 command、membership 和 plan，`[[EMO_HANDOFF]]` 的 operation 对应交接或交棒号。原标识按 UTF-8 计算 SHA-256，记录小写十六进制前 12 位，空值为短横线。可用相同标识关联主端命令、成员推送及取消。

| 编号 | 证据 | 服务端实测与剩余验证 |
|---|---|---|
| D1 | paused_group_anchor_and_actual_clear、d7_preselection_proved_by_current_command_only | 部分通过。暂停源可直接建组，预选须有对应播放事实。待播页及选组交互另验。 |
| D2 | cross_group_target_follower_only_leaves_requested_group、volume_separate_from_playback_and_controller_role | 部分通过。两组同时存在，操作只改有关范围。下载与改控由客户端验证。 |
| D3 | partial_join_and_offline_member_departure_have_distinct_identities、delayed_readiness_cannot_revive_a_superseded_group_start、twenty_follower_limit_includes_existing_members、web_speaker_handoff_and_sync | 通过。等待设备仍有 pending 标识，单台保存失败不撤掉成功成员，迟到 ready 被拒。内存场景容纳 20 副，第 21 台不派发。实验室同账号连接默认上限 20，未改运行配置，实际接入数量还受此上限约束。实际追赶偏差另验。 |
| D4 | stop_beats_promotion_or_verified_promotion_updates_members、early_promotion_uses_first_actual_leader_report_after_full_push、early_promotion_never_overwrites_a_new_leader_intent、early_promotion_expires_without_reselecting_a_follower | 通过。结束先生效时迟到接棒无效，不清旧主。刚建组就交棒时固定候选，等同一会话和组版本的首份完整组主实况，先推同步基线才派发交棒。点新歌、暂停或新意图使旧操作失效，超时不另选。确认接棒后才更新关系并发一次释放。 |
| D5 | two_promotions_replace_first_retention_without_history、leave_rejoin_invalidates_old_membership_and_queued_pause | 通过。连续两次交棒，第一台丢确认再补报不影响第二台决定。仅剩最后一台独播，无完整晋升历史。 |
| D6 | unrestored_relations_never_appear_as_complete_empty_membership、paused_group_anchor_and_actual_clear | 通过。缺失保留信息的存储基线不能对外宣称完整空组，主端实际删空才解组。副设备本地恢复另验。 |
| D7 | d7_preselection_proved_by_current_command_only、old_snapshot_is_not_a_new_play_or_a_group_baseline、d7_native_pause_during_load_preserves_only_this_start、d7_local_play_proof_after_earlier_native_callback_is_linked_once、local_playback_proof_uses_control_not_passive_progress_budget | 通过。旧起播和派发前已有的快照均不允许拉入成员，本机明确点歌同连接可建立准备。上报先于本机确认、加载中瞬时暂停及进度限流均已覆盖。改控取消另验。 |
| D8 | d8_common_timestamp_preview_does_not_change_real_playback、d8_replacement_cancels_old_start_before_the_new_order、d8_two_relative_steps_are_not_coalesced_and_use_real_item、d8_unknown_or_stale_baseline_never_fans_out、d8_unpredictable_steps_fall_back_to_actual_leader_report、d8_plan_cancelled_on_group_change_local_intent_or_failed_execution、d8_disconnect_inside_dispatch_never_reissues_cancelled_preview | 自动化通过。组主和成员同刻计划、替代、过期基线、双相对动作、失联与执行失败均有覆盖。普通进度与音量不撤销。派发主命令或向首台成员推送时同步断连，修前第二台成员会在取消后收到过期计划。广播执行结果时断连还会重复移除队首。三处分别注入后均复现，修后不补发、只结束一次。真机听感另验。 |
| D9 | offline_leader_does_not_block_self_leave_or_stop、leave_rejoin_invalidates_old_membership_and_queued_pause、offline_player_can_only_leave_its_exact_previous_membership、disconnect_during_emit_abandons_obsolete_device_broadcast | 通过。失联主机不妨碍退出或停止，没有自动选主。允许离线播放器补报自己的确切旧身份，旧入组号不能退出重入后的新关系。浏览器重连时暴露遍历期间断连错误，分发设备列表、实况、音量期间同步断连的 3 个注入场景修前均报错，修后均通过。 |
| D10 | only_play_and_pause_cross_unrelated_member_changes、leave_rejoin_invalidates_old_membership_and_queued_pause | 通过。无关副设备变动后播放或暂停可按当前版本执行。旧相对动作、结束、退出后重入者的在途暂停未派发。 |
| D11 | leave_rejoin_invalidates_old_membership_and_queued_pause | 部分通过。不同加入身份的旧退出被拒。个人歌单与两次换组间的新歌优先级由各播放器验证。 |
| D12 | paused_group_anchor_and_actual_clear、offline_leader_does_not_block_self_leave_or_stop | 部分通过。只有实际删空或已确认结束才移除关系。原发起者的选择、锁屏和 SMTC 另验。 |
| D13 | group_member_handoff_keeps_exactly_one_unconfirmed_decision、ledger_survives_restart_and_competing_writes_fail_closed、reconnect_replays_complete_membership_before_single_full_sync_anchor | 通过。pending 与保留指令按接收设备隔离，错误确认无效，正确确认清除，未确认决定可重建。原副设备重连先收完整列表，再收一份完整基线。换会话不冒用旧成员身份。客户端恢复另验。 |

## E · 升级与实机

| 编号 | 已有证据 | 待办及复测 |
|---|---|---|
| E1 | 5 个 `CutoverTest` 在隔离环境通过，涵盖重启、归档、离线成员、队列备份和缺少归属的历史记录。先盘点关闭旧任务，重启读取 V3 决定，再切换旧读写接口。旧库新增记录与 V3 决定同时保留。真实音箱队列文件写入个人 A、A 和在组 B 后归档、重读，个人快照仍在。 | 真实设备及运行时回退待授权。切换前后分别保存数据和待决记录，按账号、会话和文件归属核对。不能整库覆盖切换后的数据。 |
| E2 | 自动化确认替换连接不会帮旧命令改投。浏览器断网后已加载的音源继续播放，见同目录 `emosonic-v3-endpoints.md`。 | 待真机。四端保持音源可达，只断实时通道，拖动、等待曲终、切歌后重连，分别记录位置、装载次数和播放顺序。 |
| E3 | 服务器验证音量目标、会话及组关系。 | 待真机。Android 实体键和锁屏、Windows SMTC 与浮卡分别实测本机、组、空远端和待播，切换后重试旧手势。 |
| E4 | 本机四轮 Flutter、音箱协议与服务器回环通过。虚拟时钟覆盖派发后 8.1、11.9 和 12.1 秒。HA 离线联测只发送绑定原播放的暂停。 | 待真机。手机、音箱、电脑按矩阵交棒和接力，耳机切外放，控制失联时点。记下时钟误差、点击、接续项、首声、原端停止、重叠、同步偏差及意外外放。 |
| E5 | 真实 Chrome、独立上下文、临时 Flask 和静音样例的点歌、组控制、交接和断网见端侧记录。音箱协议为真实代码，底层音频为替身。 | 待真机。Web 两入口和 OpenWrt 交叉作来源、目标。对照单曲循环、无循环末尾及已有入组前快照，分别记录两端实际声音。 |

最终对照定稿核对 48 个编号，无遗漏或重复。三个 V3 测试模块的 74 个测试方法均在本记录中列出。检查 19 个相关 Python 文件的语法和 `git diff --check` 均通过。两仓 `emosonic_v3_wire.json`、`emosonic_v3_examples.json`、`emosonic_v3_replay.json` 的 SHA-256 分别一致。

设备复测请注明构建源、版本、操作设备和时间。服务端按 `[[EMO_HANDOFF]]`、`[[QUEUE_SYNC]]` 中的脱敏命令号、操作号或入组号对照，Android 和 Windows 客户端按仓内约定采集只读日志，不收集凭据或音频。自动化结果不代表部署或生产就绪。
