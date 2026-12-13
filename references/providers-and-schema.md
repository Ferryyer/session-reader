# 来源解析细则与输出契约

本文件供排查特定客户端日志结构、去重行为或下游接入 `events.jsonl` 时按需查阅。

## 来源解析细则

- **Codex（`CODEX_HOME`，默认 `~/.codex`）**
  - 同时扫描 `sessions/`（活跃/未归档）与 `archived_sessions/` 下的 JSONL，并以 `?mode=ro` 只读查询 `state_*.sqlite` 补充会话标题。
  - 支持 `.jsonl` 和 `.jsonl.zst`。同目录同名副本按[上游优先级](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/rollout/src/compression/path_metadata.rs)选用普通文件。压缩文件在发现清单中带 `compression="zstd"`。列举无需解压。实际读取需要 Python 3.14+ 的标准库 `compression.zstd`。
  - [标准文件名](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/rollout/src/rollout_file_name.rs) 的时间戳后通常只有一个 UUID，兼作线程和版本标识。回退产生的 `<thread_id>_<rollout_id>` 包含两个 UUID。其他名称沿用原有规则，取末尾 UUID 或文件名去掉扩展名。清单和索引都单列这两个字段。SQLite 标题按稳定线程 ID 查询。
  - `--session` 可匹配任一标识，按线程 ID 会命中该线程的所有版本。原始版本 ID 与线程 ID 相同时，使用 `--rollout` 精确限定版本。相同版本的归档副本与活跃副本归在同一组，不跨版本去重。
  - 仅在读取选中的文件时检查首行 `session_meta`。若 `payload.id` 与从文件名识别的线程 UUID 不同，跳过该文件的事件并报告 `thread_id_mismatch`。不自动读取父会话。历史前段另存时报告 `history_prefix_not_included`。
  - 仅提取 `response_item` 中的用户/助手消息及工具调用/结果；跳过镜像 `event_msg`、系统/开发者消息及 `reasoning` 块以避免重复。
  - 仅包含旧式 `event_msg` 的历史文件可能无可提取事件，属于格式边界，不能据此推断该时段没有工作记录。
- **Claude Code（`CLAUDE_CONFIG_DIR`，默认 `~/.claude`）**
  - 扫描 `projects/**/*.jsonl`（含 `subagents/*.jsonl` 子代理记录）。
  - 提取 `user` / `assistant` 文本与 `tool_use` / `tool_result`，跳过 `thinking`、`redacted_thinking` 及 API 请求副本。
  - `user` 记录内嵌的 `tool_result` 会被准确归类为 `tool_result` 而非 `user_input`；子代理保留独立的 `session_id`（transcript ID）并通过 `native_session_id` 关联父会话。
- **Paseo（`PASEO_HOME`，默认 `~/.paseo`）**
  - 扫描 `agents/*.json`，通过 `provider` / `sessionId` / `nativeHandle` 关联原生 Codex 或 Claude JSONL 日志，补充 `agent_id`、`title`、`cwd`。
  - `--source all` 时按底层原生日志路径自动去重，同时保留 Paseo 元数据关联；若原生日志已丢失则明确标记 `missing_transcript`，绝不用元数据冒充正文。暂不解析桌面端 IndexedDB 缓存。
- **Multica（远端保留契约）**
  - 当前版本不含远端连接器，绝不自动搜寻或使用凭据。需要接入时须先确认实际部署地址与既有授权入口（服务端 `chat_message` 存对话，`task_message` 含 `type`/`tool`/`content`/`input`/`output`）；未实际连接前一律标记 `not_configured`。

## 输出契约与字段定义

`events.jsonl` 每行均为独立的 UTF-8 JSON 对象（`schema_version: 1`）：

| 字段 | 说明 |
| --- | --- |
| `schema_version` | 固定为整数 `1` |
| `event_id` | 基于 `provider`、`session_id`、记录行号/ID、块序号、`kind`、`timestamp` 与 `data` 计算的确定性 SHA-256 十六进制摘要，可供下游幂等去重 |
| `provider` | `"codex"` 或 `"claude"` |
| `session_id` | Codex 为版本标识 `rollout_id`，Claude/子代理为文件 stem |
| `native_session_id` | Codex 为稳定的 `thread_id`，Claude 的原生 `sessionId` 可将子代理回链至主会话 |
| `codex_lineage` | 按需保留首行中的 `root_session_id`、`parent_thread_id`、`forked_from_id`、`forked_from_ordinal_exclusive`、`subagent_history_start_ordinal` 和 `history_base`。仅接受 UUID 与非负整数，不复制其他会话头内容 |
| `timestamp` | 原始事件 ISO-8601 时间戳 |
| `kind` | `"user_input"` \| `"assistant_output"` \| `"tool_call"` \| `"tool_result"` |
| `data` | 归一化载荷：消息含 `text` 与 `attachments`（仅保留路径/非 `data:` URL 引用，省略二进制并标 `binary_omitted: true`）；工具调用含 `name`、`call_id`、`input`；工具返回含 `call_id`（未知时保持 `null`，不臆造配对）与 `output` |
| `paseo` | 关联的 Paseo 元数据列表（无关联时为空列表）。仅按别名选择时保留选中项，按原生 ID 选择时保留全部关联 |
| `provenance` | 精确溯源信息：`path`、`line`、`byte_start`、`byte_end`、`snapshot_size_bytes`、`record_id`、`block_index`、`archived` |

Codex 事件的 `provenance.ordinal` 保留有效的原生记录序号。[上游协议](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/protocol/src/protocol.rs) 中的 `history_base.thread_id` 指向另存前段的物理版本，导出为 `history_base.rollout_id`，并保留 `end_ordinal_exclusive` 和 `end_byte_offset`。两处边界均以所引用的版本为准，不能当作当前文件的行号或偏移量。

### 压缩源的字节与异常

`size_bytes`、`snapshot_sizes` 和 `snapshot_size_bytes` 都以磁盘上的源文件为准。解压后的记录具有 `provenance.compression="zstd"` 和 `provenance.byte_space="decompressed"`。应在解压流中查找第 `line` 行（从 1 计数）或取字节区间 `[byte_start, byte_end)`（从 0 计数，含行尾）。不应直接按该偏移量切割压缩文件。

| 读取问题 | 导出范围 |
| --- | --- |
| `zstd_unavailable` | 运行时缺少标准库解压模块，仅有清单 |
| `zstd_truncated` / `zstd_invalid` | 压缩帧未完成或格式错误，已输出的事件仍保留 |
| `zstd_record_too_large` | 单行解压后超过 64 MiB（含换行），跳过整行并继续读取 |
| `read_failed` | 源文件读取失败，含快照后文件缩短 |

读取中遇到上述问题时，`read` 和 `session-export` 保留错误记录，并在处理完其余选中输入后返回 1。输出写入失败会立即中止，可能没有完整清单。

### 边界保证
- **记录告警**：`invalid_json_record` 包括损坏的 UTF-8、未配对的代理码点、非有限数字、非对象根节点和超过 128 层的对象或数组（含根对象）。`invalid_event_shape` 表示事件字段或消息块不符合预期。同一行只记一次结构告警，保留合法同级块，按原始行计算偏移。
- **媒体引用**：对已识别的类型块，引用只保留可打印字符串。忽略 URI 方案名大小写和前导空白检查 `data:`，丢弃对象和列表形式的引用。普通工具字符串、路径、标识及正文仍可能包含敏感内容，分享前须人工检查。
- **快照边界**：按发现文件时的字节长度截断读取；正在追加的尾行若未闭合则延后并报告 `incomplete_tail`，损坏 JSON 行记录警告而不中断整批导出。
- **非增量游标**：当前每次按请求范围重扫源文件，不维护跨次可变游标；原日志若被外部重写应重新导出核验。
