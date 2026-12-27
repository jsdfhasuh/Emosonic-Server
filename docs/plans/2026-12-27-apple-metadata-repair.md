# Apple Music 元数据补齐

服务端在扫描以外分批处理已有和新增的缺图、缺年份条目。艺人图片只取已核对署名的艺人专用图片。专辑年份与封面必须属于同一个发行版本。查询使用现有 Apple Music 中国区公开目录，独立于专辑投递和播放。LLM 只核对有录音证据的名称差异，使用现有 OpenAI 预算和结构化输出。

1. 核对曲目编号、标题、时长、专辑和署名。重名、不同版本、资料不足或无专门头像时保留待审。不要修改艺人映射、音频、NFO 或已有有效图片。
2. 在后台任务中限制工作量，避免反复查询同一失败条目和重复收费。使用现有图片索引与艺人资料格式，下载和解码成功后再切换引用。更新任务前重新检查实际问题。
3. 用隔离数据库和模拟目录验证旧任务、新任务、别名、冲突、并发修改、受限网络、预算暂停、缓存与回退。用少量公开页面验证真实字段。已有低置信度歌曲继续使用独立的标签和联网核实流程。

## 启用与检查

默认关闭。开启前确保 Web 和 daemon 都能读到图片目录，daemon 有写权限。下面是容器部署示例。

```ini
[daemon]
apple_metadata_repair = yes
apple_metadata_llm = yes
apple_metadata_interval = 60
apple_metadata_dir = /runtime/apple-metadata
```

重启服务后在「任务」查看 `apple-metadata-repair`。启动延迟 90 秒，每轮最多查一张专辑和一名艺人，轮次间隔至少 30 秒。每轮检查最多 96 张专辑的图片索引，并从现有缺图任务中选一名艺人。网络或解码失败时该条目等待一小时，身份不明或找不到专用图片时等待七天，其他条目继续。

Apple 搜索使用艺人名、专辑名和歌曲名。开通模型复核还需已有的 `[recommendation_agent]` OpenAI 配置与 `[track_metadata_llm]` 共享预算。模型只收到候选名称和必要的曲目信息，不发送音频、文件路径、用户身份或播放历史。检查 `openai_recommendation_accounted workload=metadata_match` 可查看费用。已返回的判断会复用，请求结果未知时不重发同一组资料。关闭 `apple_metadata_llm` 保留无需模型的精确匹配。

日志中的 `repaired`、`repaired_llm` 表示资料已落地，`review` 表示证据不足，`changed` 表示等待期间资料被改过。验收时检查专辑与艺人图片能通过 getCoverArt 读取，原有简介、已有年份、合唱署名和未解决任务应保留。关闭 `apple_metadata_repair` 后重启可停止后续工作，已经补的图片和年份保留。
