# Codex Cleaner · 归档清理助手

**v1.0.1** · Python 3.9+ · macOS / Linux · [MIT](LICENSE) · [实跑示例](docs/demo.md)

本地 Codex 归档清理与空间管理技能，支持预览、自动清理和项目保护。先看哪些文件能删，再决定是否保留附件、临时工作文件和最终成果。独立社区项目。

> **归档默认会保留内容。** 启用自动模式后，符合条件的新归档会被永久删除。重要成果请先移到任务目录之外。安装本技能不会开启自动删除。

## 先看一个例子

输入 `$codex-cleaner 检查归档会话，保留 outputs，只预览，不删除。` 就能先看清理范围。

隔离实测中，3 条归档里有 1 条被保护、1 条被置顶。确认后仅处理余下的 1 条，清掉 3 个合计 9 MiB 的样例文件。最终成果与独立副本均保持原样。[查看完整记录](docs/demo.md)

## 安装

点 **Code → Download ZIP**，解压后在仓库根目录执行以下命令。

```sh
python3 -B install.py
```

需要 Python 3.9 或更新版本，只使用标准库。安装到 `$CODEX_HOME/skills/codex-cleaner`，默认位置为 `~/.codex/skills/codex-cleaner`。安装器不覆盖旧版本。也可手动复制 [技能目录](skills/codex-cleaner)。在 Codex 新建对话，必要时重启客户端。

会话删除依赖官方 CLI。先确认 `codex delete --help` 有 `--force` 选项。脚本也能查找 macOS ChatGPT 桌面应用内附的 Codex CLI。老版本、不同数据库布局和仅云端会话可能无法处理。

## 直接说给 Codex

| 想做什么 | 示例 |
|---|---|
| 只检查 | `$codex-cleaner 看看本地会话、生成图片和缓存各占多少空间，先别删。` |
| 保留重要项目 | `$codex-cleaner 把这个项目目录加入保护名单。先告诉我匹配到哪个目录。` |
| 批量整理 | `$codex-cleaner 预览归档超过 30 天的聊天，只删聊天，保留所有成果。` |
| 归档后清理 | `$codex-cleaner 以后新归档的本机聊天自动删除，连专属附件和临时 work 一起清，保留 outputs。先预览后台策略。` |
| 全部任务产物 | `$codex-cleaner 预览 task 档，给我看哪些任务会连最终成果一起删除。` |
| 恢复普通归档 | `$codex-cleaner 关闭自动清理，之后归档只做收纳。` |

## 四档范围

从左到右逐项增加，自动模式和手动模式使用同一套规则。

| 档位 | 会话正文与匹配的 CLI 输入 | 同 UUID 的附件、图片、可视化 | 独占任务 work | 独占任务 outputs |
|---|---|---|---|---|
| `chat` 默认 | 删除 | 保留 | 保留 | 保留 |
| `full` | 删除 | 删除 | 保留 | 保留 |
| `work` | 删除 | 删除 | 删除 | 保留 |
| `task` | 删除 | 删除 | 删除 | **删除** |

只有 work 和 task 会检查标准布局的 `~/Documents/Codex/日期/任务名/`。仅在使用默认数据目录 `~/.codex` 时处理工作区。目录只有在能确认属于单个会话、没有登记为项目、顶层只有 work、outputs 和可选的 .DS_Store 时才有资格清理。项目目录之外的副本和移出去的文件不会被追踪。普通项目中的代码、Git 仓库、其他 Agent 的目录均不在清理范围内。工具无法判断文件对你的价值。

保护一个会话可用 `protect --id UUID`，保护一个目录可用 `protect --path "/绝对路径"`，或在工作区根放置 `.codex-keep`。有保护规则时可能整条会话都被跳过。手动移除保护使用对应的 unprotect。置顶会话、关联会话、归档状态不一致或有链接风险的目标会受保护。仓库和常见依赖标记也会阻止清理候选目录。

## 命令行速查

```sh
C="${CODEX_HOME:-$HOME/.codex}/skills/codex-cleaner/scripts/cleaner.py"
python3 -B "$C" scan --redact
python3 -B "$C" status
python3 -B "$C" clean --all --days 30 --scope chat
python3 -B "$C" cache --days 7
```

以上只查询或预览。公开演示使用 `scan --redact`，只显示汇总统计，隐藏会话编号、标题和路径。自己定位目标时使用 `scan`。`scan --titles` 可在本地显示标题，默认隐藏。按会话预览使用 `clean --id UUID --scope full`，UUID 换为 scan 列出的完整标识。可传入多个 --id。永久清理须在同一条预览命令后加 `--apply 预览码`。目标、清理范围或保护规则发生变化时重新预览。桌面缓存功能限 macOS 默认配置，实际清理时请先退出桌面端。

### 自动清理

macOS 可通过以下命令预览登录后台策略。示例选用包含最终成果的最高档，执行前请核对范围。

```sh
python3 -B "$C" auto-on --scope task --background --delay 0
```

确认后追加 `--apply 预览码`。启用前已归档的 UUID 在这一轮始终排除。对旧归档的清理使用手动模式。后台由 macOS 的 launchd 监听并约每 15 秒复查。延迟 0 表示在下一次检查时处理，不能保证与点击归档同步。把延迟改成 `86400` 可留出一天撤销归档的时间。

Linux 或不需要后台服务时，去掉 `--background` 预览并确认，然后在终端运行 `python3 -B "$C" watch`。前台约每 5 秒检查一次，也可以用 `watch --once` 单次检查。仅安装技能无法监听归档事件。

**停止自动清理**请执行 `python3 -B "$C" auto-off`。这会保留此后的普通归档，无法恢复已经删除的内容。移动、升级或卸载前先停用后台任务，再移走已安装的技能目录。保留规则保存在 CODEX_HOME/cleaner-v1。详见[运行与故障排查](skills/codex-cleaner/references/operations.md)。

## 本地数据与限制

- 通过只读 SQLite 查询交叉核对归档状态、完整 UUID 和归档文件路径，支持 JSONL 与压缩的 JSONL.ZST。会话删除调用官方 `codex delete --force UUID`。不自行删除 SQLite 数据库，不依赖聊天标题或正文猜测文件归属。
- 核对本地会话索引、归档正文、已知的分页历史表。仅按 session_id 过滤共享 history.jsonl 的匹配记录，保留其他行。遇到归档还原、文件变动、原生命令异常或无法验证结果时，可能只完成部分步骤，应复查 status 和 scan。
- 当前账户的其他 Codex 进程可能同时修改文件。检查和原生删除之间没有跨进程原子保证。处理时不要并发恢复会话、改动目标目录或切换账户。自动模式遇到超过 10 个可删目标或执行异常会暂停，跳过项不自动重试。
- 统计为目录逻辑大小，APFS 共享块与 SQLite 空闲页会影响实际释放量。清理一段聊天不代表整个系统数据栏会等量减少。无法清除云端副本、其他设备、备份、系统快照或所有日志和记忆，也不提供取证级擦除。
- 脚本不上传聊天或文件，无第三方遥测。预览可包含本机路径和 UUID，分享问题报告前请脱敏。CLI 和 Codex 客户端按其自身配置运行。

## 开发与验证

```sh
python3 -B -m unittest discover -s tests -v
```

目前包含 36 个测试。测试使用临时 HOME、独立数据库和模拟 CLI。仓库包含 macOS 与 Linux 的 GitHub Actions 工作流。首次使用前建议先用无重要内容的测试会话核对本机 CLI 行为。技能入口见 [SKILL.md](skills/codex-cleaner/SKILL.md)。

## 许可

采用 [MIT 许可证](LICENSE)。分发时保留许可证和版权声明。
