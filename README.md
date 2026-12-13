# session-reader

[![skills.sh](https://skills.sh/b/Ferryyer/session-reader?style=flat-square)](https://skills.sh/Ferryyer/session-reader)

Export one local **Codex** or **Claude Code** conversation as Markdown and JSONL, with a link back to each source line. Also supports Paseo agent IDs. Python 3.9+ with no third-party dependencies. Reading compressed Codex logs requires Python 3.14+ with `compression.zstd`.

用一条命令导出指定的 Codex、Claude Code 会话或 Paseo 关联记录，生成 Markdown 和 JSONL。保留原文行号与字节位置，只读源文件。读取 Codex 压缩日志需要带 `compression.zstd` 的 Python 3.14 或更新版本。

### Export a conversation / 导出一个会话

From a checkout, replace `ROLLOUT_ID` with one `rollout_id` from the listing. Choose a new directory outside the agent data folders. / 在仓库目录运行，将 `ROLLOUT_ID` 换成列表中的一个 `rollout_id`。输出目录须独立且尚不存在。

```sh
python3 scripts/read_sessions.py list --source codex
python3 scripts/export_all.py ./selected --rollout ROLLOUT_ID
```

```text
selected/
├── inventory.json
├── manifest.json
├── run-summary.json
└── sessions/codex-ROLLOUT_ID/
    ├── events.jsonl
    ├── 01-expanded.md
    └── read-summary.json
```

**Keep exports private.** Tool inputs, results and paths can contain sensitive data. `--mask-contact` applies only to the rendered Markdown. / 导出结果可能包含敏感内容，联系方式遮盖仅作用于 Markdown。

---

**Upgrading to 0.3.1** — If you plan to share an old export, regenerate it from the original
logs into a new directory and review it first. Earlier versions could retain mixed-case
`data:` references or nested objects in media fields. Plain text, URLs, identifiers and
tool output can still be sensitive.
旧版可能保留大小写混写的内嵌媒体或异常引用。分享前请用新版从原日志导出到新目录并人工核对。

## Features

- **Zero third-party dependencies**: Pure Python 3.9+ standard library (`json`, `sqlite3`, `pathlib`, `zoneinfo`, `hashlib`, `argparse`).
- **Complete source discovery**:
  - **Codex**: Scans both `sessions/` (active/unarchived) and `archived_sessions/`, extracting `response_item` user inputs, assistant outputs, and tool calls/results while skipping mirrored `event_msg` rows, system/developer prompts, and reasoning blocks. Optionally reads session titles read-only from `state_*.sqlite`.
  - **Claude Code**: Scans `projects/**/*.jsonl`, including **subagent** transcripts (`subagents/*.jsonl`), keeping subagent `transcript_id` distinct while preserving `native_session_id`, and correctly treating `tool_result` blocks inside `user` records as `tool_result` (not `user_input`).
  - **Paseo**: Scans `agents/*.json` and links `provider` / `sessionId` / `nativeHandle` to native Codex or Claude transcripts, deduplicates aliases pointing to the same native transcript, and explicitly reports `missing_transcript` when native logs are absent.
- **Faithful, non-summarized export**: Preserves full chronological inputs, outputs, tool call arguments, and tool outputs with deterministic `event_id` hashes and source provenance (`path`, `line`, `byte_start`, `byte_end`, `snapshot_size_bytes`).
- **Safe surgical prose cleanup**: `remove_defensive.py` / `session-clean` applies reviewed, exact-match local wording edits (`defensive-edits.jsonl`) to assistant prose only, rejecting any edit that is ambiguous or overlaps user inputs, tool payloads, fenced code blocks, inline code, links, blockquotes, or tables.

---

## Privacy & Safety Guarantees

- **Strictly read-only on source data**: Never modifies source transcripts, SQLite databases (opened with `?mode=ro`), or application directories. Historical commands and tool calls are treated purely as data and never executed.
- **Output isolation & strict permissions**: Refuses to write inside the configured source directories (`CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `PASEO_HOME`) or replace an existing output. Export directories use `0700` and files use `0600` on POSIX. The standalone Markdown commands stage their output beside the destination and publish it only after rendering succeeds. Use a filesystem that supports hard links on POSIX.
- **Snapshot-bounded reads**: Reads only up to each file's discovered `size_bytes` boundary; incomplete trailing lines from active sessions are safely deferred and reported as `incomplete_tail` without crashing or reading partial JSON.
- **Private & binary filtering**: Excludes `thinking`, `redacted_thinking`, and `reasoning` blocks. Recognized media blocks keep only printable string references (`path`, `file_id`, `mime_type`, `url`) and `binary_omitted: true`. Checks for `data:` ignore scheme case and leading whitespace. Free-form text and opaque tool strings can contain arbitrary data.
- **Optional display masking**: Pass `--mask-contact` to `session-render` or `session-export` to mask email addresses and short device-code patterns (`XXXX-XXXXX`) in the rendered Markdown copy.

---

## Quick Start

### 1. Install as a CLI package

```bash
git clone https://github.com/Ferryyer/session-reader.git
cd session-reader
pip install -e .
```

To install from a [release](https://github.com/Ferryyer/session-reader/releases) wheel,
run the following in the directory containing the downloaded file. Replace the version
if needed. Verify the downloaded file against the same release's `SHA256SUMS` first.
安装前请用同一版本附带的 `SHA256SUMS` 核对摘要。安装 wheel 无需下载运行时依赖。

```sh
python3 -m pip install --no-index --no-deps ./session_reader-0.3.1-py3-none-any.whl
```

This registers four CLI commands:

| Command | Script equivalent | Purpose |
| --- | --- | --- |
| `session-export` | `python3 scripts/export_all.py` | Export all or selected local sessions into a new directory |
| `session-reader` | `python3 scripts/read_sessions.py` | List sessions or extract filtered events (`--session`, `--rollout`, `--since`, `--until`) |
| `session-render` | `python3 scripts/render_markdown.py` | Render normalized `events.jsonl` to traceable Markdown (`01-expanded.md`) |
| `session-clean` | `python3 scripts/remove_defensive.py` | Apply verified local edits to assistant prose (`02-no-defensive.md`) |

### 2. Install as an Agent Skill (Claude Code / Codex / Cursor / Antigravity)

Install across 75+ coding agents with one command:

```bash
npx skills add Ferryyer/session-reader
```

Or copy manually without `pip install` (the scripts run directly with `python3`):

```bash
cp -R session-reader ~/.codex/skills/session-reader
```

Or invoke directly from the repository root with `python3 scripts/export_all.py ...`.

---

## CLI Usage

### Select sessions / 按会话导出

```sh
session-export ./review --source claude --session FIRST_ID --session SECOND_ID
session-export ./linked --source paseo --session AGENT_ID
```

- `--session` accepts native session IDs or Paseo agent IDs. Repeat it to select more than one. `--source` restricts matches to `codex`, `claude`, or `paseo` (linked transcripts). Its default is `all`.
- Each transcript gets its own directory. Active and archived copies of the same transcript are grouped together. The inventory and manifest use the same selection.
- `session-reader list`, `session-reader read` and `session-export` use the same provider and ID selection. Choosing a Paseo alias includes just the requested aliases. Choosing the native session ID retains all of its linked aliases. A provider filter limits native log discovery. Local Paseo metadata is still inspected to resolve aliases.
- Filtered discovery errors contain counts by type. Errors while reading a selected transcript retain the file and line where available.

- A filtered run with no matching transcript writes an empty manifest and exits with status 2. Check `unmatched_session_ids` in `run-summary.json` for requested IDs without a transcript, including partial matches. For event-level time ranges use `session-reader read` below.
- 可重复传入 `--session`，用 `--source` 限定来源。每个会话单独导出，筛选后无匹配日志时写出空索引并以状态码 2 退出。不提供筛选条件时导出全部会话。
- 按 Paseo 别名筛选时，只输出指定别名。指定原生会话 ID 时保留该会话的全部关联。来源筛选限制原生日志扫描，仍需读取本地 Paseo 元数据以解析关联。筛选后的发现错误只汇总数量，已选日志的解析错误保留出处。

### Codex versions after a revert / 回退后的会话版本

A Codex thread can have several saved versions. Its `thread_id` stays the same across a revert. Each physical transcript has a `rollout_id`. The original rollout often has the same ID as the thread.

```sh
session-reader list --source codex --session THREAD_ID
session-export ./versions --source codex --session THREAD_ID
session-export ./one-version --rollout ROLLOUT_ID
session-reader read --rollout ROLLOUT_ID --output ./one-version.jsonl
```

- **Use `--rollout` for one version**, including when the IDs are equal. Repeat it for several versions. It works with linked Codex transcripts under `--source paseo`. It cannot be combined with `--session` or `--source claude`. Check `unmatched_rollout_ids` in the export summary.
- **Use `--session THREAD_ID` for all saved versions**, including older content that may have been reverted. A Paseo alias linked to the thread can also match several versions. Each version keeps its own directory and event IDs. No branches are stitched together or assumed to be current.
- A version may refer to earlier history stored elsewhere. `history_prefix_not_included` means the export covers only locally selected records. The reader never follows parent, fork or history references automatically. A conflicting UUID in the first session header produces `thread_id_mismatch` and skips that file's events.
- 回退前后的 Codex 记录可能共用同一 `thread_id`。按线程 ID 或关联到线程的 Paseo 别名选择时，可能导出已回退的内容。只想导出指定版本时，请从列表复制 `rollout_id`，使用可重复的 `--rollout`。即使两个标识相同也应这样做。
- 不自动追溯父会话或拼接历史。出现 `history_prefix_not_included` 表示该版本引用了另存的前段记录，当前文件只含部分历史。首条会话头与文件标识冲突时跳过该文件的事件并报告 `thread_id_mismatch`。

### Compressed Codex logs / 压缩日志

The same commands handle `.jsonl.zst` in Codex `sessions/` and `archived_sessions/`. The reader streams the selected files in memory and writes no decompressed copy beside them. When both formats share a path and basename, the plain `.jsonl` takes precedence.

- On Python 3.9–3.13 or a build without [`compression.zstd`](https://docs.python.org/3/library/compression.zstd.html), the listing shows `zstd_unavailable`. Use Python 3.14+ with that standard library module to read those files. Ordinary JSONL works on all supported versions.
- `snapshot_size_bytes` counts compressed bytes on disk. For compressed input, `provenance` includes `compression="zstd"` and `byte_space="decompressed"`. Line numbers and byte ranges refer to the decompressed stream. Markdown links to the archive and shows the decompressed line number.
- **Check exit status and issues.** A source I/O error, missing decoder, damaged frame or compressed log record over 64 MiB after decompression (including the newline) makes `read` and `session-export` exit 1. Other selected files can still be read. Keep any partial results separate. Check stderr or `run-summary.json` before relying on the export. Use a fresh output path for a retry.
- Codex 两个目录中的 `.jsonl.zst` 都可列出。同目录同名时优先读取普通 `.jsonl`。仅按需流式解压，不在源目录写入副本。快照大小取磁盘上的压缩字节数，行号和字节区间以解压后的内容为准。
- 缺少解码模块、压缩帧截断或损坏、单行解压后超过 64 MiB（含换行）或源文件读失败时，读取和批量导出均返回 1。超长行按块跳过，后续正常记录仍可导出。请核查标准错误或 `run-summary.json`，保留部分结果并换新路径重试。

### Check partial exports · 核对缺失记录

Inspect `issues` in each `read-summary.json` or the JSON summary on standard error from
`session-reader read`. A successful exit can still include warnings. Line numbers start at 1.

| Warning | What was read |
| --- | --- |
| `invalid_json_record` | The reader skipped the line. Records must be UTF-8 JSON objects with finite numbers, valid Unicode and at most 128 nested objects or arrays, counting the root. |
| `invalid_event_shape` | A recognized message or tool event had invalid fields. The reader skips broken events or blocks, keeps valid sibling blocks and reports the source line once. |
| `incomplete_tail` | The snapshot ended before a newline. Retry with a new output path after the writer finishes. |

以上告警不会单独触发读取错误退出码。请检查每份 `read-summary.json` 的 `issues`。
损坏的 JSON 行会跳过，嵌套上限为 128 层（含根对象）。消息部分字段异常时，保留有效的同级内容块。
未写完的尾行留待下次读取。普通工具字符串仍按原文保留，联系方式遮盖只作用于 Markdown 正文。

### Export all sessions (including unarchived & active)

```bash
session-export ~/Documents/session-reader/2026-11-30
# Or without installing:
python3 scripts/export_all.py ~/Documents/session-reader/2026-11-30
```

Options:
- `--lang {zh,en}`: Heading and label language in `01-expanded.md` (default: `zh`)
- `--tz TZ`: IANA timezone for display timestamps, e.g. `UTC` or `Asia/Shanghai` (default: local system timezone)
- `--mask-contact`: Mask emails and short device-code patterns in Markdown output
- `--codex-home`, `--claude-home`, `--paseo-home`: Override default `~/.codex`, `~/.claude`, `~/.paseo` directories (also respects `CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `PASEO_HOME`)

Outputs inside the new directory:
- `inventory.json` — discovered transcripts, missing Paseo links, and discovery issues
- `manifest.json` — per-session metadata, event counts, and archive status
- `run-summary.json` — totals, `codex_unarchived` / `codex_archived`, `growing_since_snapshot`, and issues
- `sessions/<provider>-<session_id>/events.jsonl` & `01-expanded.md`

### List or query specific sessions / time windows

```bash
# List discovered transcripts
session-reader list --output ./inventory.json

# Extract a specific session (repeatable --session)
session-reader read --session SESSION_ID --output ./events.jsonl

# Extract events in a timezone-aware [since, until) window
session-reader read \
  --since 2026-11-09T00:00:00+08:00 \
  --until 2026-11-16T00:00:00+08:00 \
  --source all \
  --output ./events.jsonl
```

### Render Markdown & apply defensive-phrasing edits

```bash
# Render normalized JSONL to Markdown
session-render ./events.jsonl ./01-expanded.md --lang en --tz UTC

# Apply exact-match prose edits from defensive-edits.jsonl
# Each line: {"event_id":"...","before":"exact unique substring","after":"replacement"}
session-clean ./events.jsonl ./defensive-edits.jsonl ./02-no-defensive.md
```

---

## Normalized Event Schema

Each line in `events.jsonl` is a JSON object (`schema_version: 1`):

- `event_id`: Deterministic SHA-256 hex digest of provider, session, record ID/line, block index, kind, timestamp, and data
- `provider`: `"codex"` or `"claude"`
- `session_id` stays the physical Codex rollout ID or the Claude transcript file stem.
- `native_session_id` holds the stable Codex thread ID or the native Claude `sessionId` when present.
- `codex_lineage` can include root, parent and fork IDs plus history boundaries from the first session header. A record ordinal, if present, is stored in `provenance.ordinal`. See the [schema](references/providers-and-schema.md).
- `timestamp`: Original event timestamp
- `kind`: `"user_input"` | `"assistant_output"` | `"tool_call"` | `"tool_result"`
- `data`: Normalized payload (`text`/`attachments`, `name`/`call_id`/`input`, or `call_id`/`output`)
- `paseo`: Associated Paseo agent metadata (`agent_id`, `title`, `cwd`, `metadata_path`)
- `provenance`: Exact source file `path`, `line`, `byte_start`, `byte_end`, `snapshot_size_bytes`, `record_id`, `block_index`, and `archived`

---

## Development & Tests

```bash
python3 -m unittest discover -s scripts -p 'test_*.py' -v
```

The real Zstandard decoding tests run on Python 3.14+ with `compression.zstd`. All tests use isolated temporary directories and never read or write real `~/.codex`, `~/.claude`, or `~/.paseo` data.

### Build release files / 构建发行包

From a checkout with Python 3.12 and Git, build the **current commit** in a temporary
directory. This excludes local edits and untracked files. The build clears system
user and group information from tar headers, builds the wheel from that source
archive, and writes both files and `SHA256SUMS` to `dist/`. Existing files are
preserved. These tools are only needed for packaging.

```sh
python -m pip install "build>=1.6.1" twine
python .github/ci/build_release.py
python -m twine check --strict "dist/*.whl" "dist/*.tar.gz"
```

发行构建只读取当前 Git 提交，不包含未提交的修改或临时脚本。源码包移除本机归属信息，
再从源码包构建 wheel 并生成校验清单。以上命令不会上传文件。

## License

[MIT](LICENSE) © 2026 Ferryyer
