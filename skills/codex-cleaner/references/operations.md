# 归档自动清理与维护

在技能目录运行以下命令。用用户要求的档位替换 full。默认 chat，延迟以秒计，默认 0。预览只给出计划。确认用户同意后，在原命令末尾追加 `--apply` 和返回的 `apply_token`。命令行示例中的大写占位符需要替换。

## macOS 持续监听

先安装到稳定位置，例如 ~/.codex/skills/codex-cleaner。确认系统终端能运行 `codex delete --help`，且输出含 --force。执行以下预览。

```sh
python3 -B scripts/cleaner.py auto-on --background --scope full --delay 0
```

应用预览后，当前用户的 launchd 任务会监听 archived_sessions，并约每 15 秒复查。登录后生效，休眠、退出登录和系统调度可能造成延迟。无需一直打开聊天。只会处理本地索引中启用后新归档的 UUID。启用时已归档的 UUID 在本轮始终排除。需要缓冲期时可改成 --delay 86400，在到期前通过 Codex 取消归档。

## 前台监听与单次检查

macOS 和 Linux 可预览 `auto-on --scope full --delay 0`，确认应用后另行执行 `watch`，约每 5 秒检查。用 `watch --once` 可供用户自有调度器调用。Ctrl+C 只结束前台进程。无后台或前台运行器时，策略不会自己执行。所有命令须针对同一个 CODEX_HOME。全局参数 --home 放在子命令前。

## 停止和排查

```sh
python3 -B scripts/cleaner.py status
python3 -B scripts/cleaner.py auto-off
```

auto-off 关闭策略并尝试移除本安装创建的后台任务。已提交的删除无法撤回。status 中的 armed 表示策略已保存，不保证运行器存活。macOS 可用 `launchctl print "gui/$(id -u)/local.codex-cleaner.archives"` 核实服务。移动、更新、卸载前先关闭。

策略、保护规则和最近一批结果位于 CODEX_HOME/cleaner-v1。跳过项不会在本轮自动重试。一次超过 10 个可删目标、执行异常或中断会暂停。发现 paused 时检查最近结果，关闭策略，执行 scan 后按 UUID 手动复核，再按需重新启用。不要直接删除进度文件或放宽权限。

## 受保护的边界

- 仅支持唯一 state_N.sqlite、可验证的本地 archived_sessions 文件、完整 UUID 和支持原生删除的 CLI。识别 .jsonl 和 .jsonl.zst。置顶、关联子会话、附件关联表条目、正在写入或路径异常时保守跳过。
- 使用默认数据目录 ~/.codex 时，work 和 task 才会尝试清理工作区。自定义数据目录的工作区文件保留。只识别 ~/Documents/Codex/YYYY-MM-DD/任务名，目录顶层须仅含 work、outputs 和可选的 .DS_Store。登记项目、与其他会话共用或不符合布局时，仅处理允许的会话及专属资源。work 保留 outputs，task 会删除 outputs。两档均包含 full 的专属附件与生成文件。工作区根的 .codex-keep、保护规则或候选树中的仓库标记、链接等可阻止整个目标。建议在重要项目启用前执行 protect。
- 检查和 Codex 实际删除是分开的操作。不要在删除期间恢复会话、编辑目标或切换配置。文件变更、命令失败和未清理干净都应如实报告。不能保证安全擦除 SSD、APFS 快照、云端副本、共享日志或其他程序的备份。
