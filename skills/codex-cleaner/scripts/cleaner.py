#!/usr/bin/env python3
"""Local Codex archive cleaner. Python 3.9+, macOS/Linux. No third-party modules."""
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import time

from storage import (Refuse, atomic, dbfile, history, leftovers, overlap, plan, records,
                     remove_extras, require, safe_dir, stamp, token, uid, usage, shared_paths, recheck_extras)

VERSION = "1.0.1"
SCOPES = ("chat", "full", "work", "task")
LABEL = "local.codex-cleaner.archives"
SCRIPT = Path(__file__).resolve()
MAC_PLIST = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
FAILURES = (sqlite3.Error, Refuse, OSError, ValueError, subprocess.SubprocessError)


def emit(**data):
    print(json.dumps(data, ensure_ascii=False, indent=2), flush=True)


def read(p, default):
    if not os.path.lexists(p):
        return default
    stamp(p)
    return json.loads(p.read_text(encoding="utf-8"))


def write(p, obj):
    atomic(p, (json.dumps(obj, sort_keys=True) + "\n").encode())


def cli_path():
    cli = (os.environ.get("CODEX_APP_RUNTIME_CLI_PATH") or shutil.which("codex")
           or "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
    p = Path(cli)
    require(p.is_absolute() and p.name == "codex" and p.is_file() and os.access(p, os.X_OK),
            "请安装支持 codex delete --force 的官方 Codex CLI")
    p = p.resolve()
    require(p.stat().st_uid in (0, os.getuid()) and not p.stat().st_mode & 0o022, "CLI 权限不安全")
    return p


def native(home, cli, *argv):
    env = {k:v for k,v in os.environ.items() if k in
           ("HOME", "PATH", "LANG", "LC_ALL", "TMPDIR", "USER", "LOGNAME", "XDG_CONFIG_HOME")}
    env["CODEX_HOME"] = str(home)
    return subprocess.run([str(cli), "delete", *argv], cwd=home, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=40)


def verify_cli(home, cli):
    p = native(home, cli, "--help")
    require(p.returncode == 0 and b"--force" in p.stdout and b"codex delete" in p.stdout.lower(),
            "当前 CLI 不支持按 UUID 删除，请先升级；不会手改数据库")


def mac_profile():
    return Path.home().resolve()/"Library/Caches/Codex/Default"


def cache_items(root, days, keep):
    out = {}
    cutoff = time.time() - days * 86400
    for profile in (root, root/'Partitions/codex-browser-app'):
        for name in ("Cache/Cache_Data", "Code Cache/js", "Code Cache/wasm"):
            folder = profile/name
            if not folder.is_dir():
                continue
            safe_dir(folder)
            if any(overlap(folder, Path(p)) for p in keep["paths"]):
                continue
            for p in folder.iterdir():
                if re.fullmatch(r"[0-9a-f]{16}_[0-9s]", p.name):
                    s = stamp(p)
                    if s[3] < cutoff * 1e9:
                        out[p] = s
    return out


def idle_cache(root):
    ps = subprocess.check_output(["/bin/ps","-axo","comm="], text=True, timeout=10)
    require(not any(w in ps.lower() for w in ("/chatgpt.app/", "/codex.app/", "codex framework")),
            "请先退出 Codex 和 ChatGPT 桌面端，在终端重新预览并确认")
    handles = subprocess.check_output(["/usr/sbin/lsof","-nP","-u",str(os.getuid()),"-Fn"],
                                      timeout=30)
    require(len(handles)>500 and os.fsencode(root) not in handles, "有缓存仍在使用，跳过")


def mac_plist(home):
    return {"Label":LABEL, "ProgramArguments":[sys.executable, "-B", str(SCRIPT),
            "--home", str(home), "watch", "--once"], "StartInterval":15, "RunAtLoad":True,
            "ProcessType":"Background", "WatchPaths":[str(home/'archived_sessions')],
            "EnvironmentVariables":{"PATH":"/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
                                    "CODEX_APP_RUNTIME_CLI_PATH":str(cli_path())}}


def remove_agent(home):
    if sys.platform != "darwin" or not os.path.lexists(MAC_PLIST):
        return
    stamp(MAC_PLIST)
    obj = plistlib.loads(MAC_PLIST.read_bytes())
    require(obj.get("Label") == LABEL and obj.get("ProgramArguments", [])[2:] ==
            [str(SCRIPT), "--home", str(home), "watch", "--once"], "另一个安装目录管理此服务，保留 plist")
    cmd = ["/bin/launchctl","bootout","gui/"+str(os.getuid()),str(MAC_PLIST)]
    result = subprocess.run(cmd, capture_output=True, timeout=15)
    if result.returncode:
        probe = subprocess.run(["/bin/launchctl","print","gui/"+str(os.getuid())+"/"+LABEL],
                               capture_output=True, timeout=10)
        require(probe.returncode != 0, "已关闭清理，launchd 仍在运行")
    MAC_PLIST.unlink()


def reason(e):
    return str(e) if isinstance(e, Refuse) else type(e).__name__


class Cleaner:
    def __init__(self, home):
        self.home = home
        safe_dir(home)
        require(home != Path.home().resolve() and home != Path("/"), "请使用专属的 CODEX_HOME")
        self.folder = home/"cleaner-v1"
        if os.path.lexists(self.folder):
            safe_dir(self.folder)
        self.exclusions = self.folder/"protect.json"
        self.automatic = self.folder/"auto.json"
        self.last = self.folder/"last.json"
        self.progress = self.folder/"progress.json"

    def init(self):
        self.folder.mkdir(mode=0o700, exist_ok=True)
        safe_dir(self.folder)
        require(not self.folder.stat().st_mode & 0o077, "cleaner-v1 必须仅限本人访问")

    @contextlib.contextmanager
    def locked(self):
        self.init()
        fd = os.open(self.folder/"run.lock", os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'rb+') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refuse("已有清理任务运行")
            yield

    @contextlib.contextmanager
    def policy_lock(self):
        self.init()
        fd = os.open(self.folder/"policy.lock", os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "rb+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def shared(self, rows, remember=False):
        p = self.folder/"shared.json"
        seen = set(read(p, [])) | shared_paths(rows)
        if remember:
            write(p, sorted(seen))
        return seen

    def keep(self):
        keep = read(self.exclusions, {"ids":[], "paths":[]})
        require(isinstance(keep, dict) and set(keep) == {"ids","paths"}
                and all(isinstance(v,list) for v in keep.values())
                and all(uid(i)==i for i in keep["ids"])
                and all(isinstance(p,str) and Path(p).is_absolute() for p in keep["paths"]),
                "保留规则格式无效")
        return keep

    def protection(self, a):
        with self.locked():
            keep = self.keep()
            key = "ids" if a.id else "paths"
            entry = uid(a.id) if a.id else str(Path(a.path).expanduser().resolve())
            values = set(keep[key])
            if a.cmd == "protect":
                values.add(entry)
            else:
                require(entry in values, "未找到精确匹配的保护规则")
                values.remove(entry)
            keep[key] = sorted(values)
            write(self.exclusions, keep)
            emit(protected=keep)

    def cache(self, a):
        require(sys.platform == "darwin" and self.home == (Path.home()/".codex").resolve(),
                "仅支持 macOS 默认配置的桌面网页缓存")
        root = mac_profile()
        items = cache_items(root, a.days, self.keep())
        key = token(["cache",a.days, sorted((str(k),v) for k,v in items.items())])
        info = dict(files=len(items), bytes=sum(v[2] for v in items.values()), days=a.days)
        if not a.apply:
            emit(preview=info, apply_token=key if items else None)
            return
        require(a.apply == key and items, "缓存清单变化，请重新预览")
        with self.locked():
            idle_cache(root)
            require(items == cache_items(root, a.days, self.keep()), "缓存或保护规则有更新，请重新预览")
            remove_extras({"files":items, "dirs":[]})
            emit(removed=info)

    def inspect(self, a):
        rows = records(self.home, a.titles)
        keep = self.keep()
        shared = self.shared(rows)
        result = []
        for r in rows.values():
            if r["archived"] != 1:
                continue
            item = {"id":r["id"], "archived_at":r["archived_at"]}
            if a.titles:
                item["title"] = (r.get('title') or '')[:90]
            try:
                item.update(plan(self.home,r,rows,a.scope,keep,shared)["preview"])
            except FAILURES as e:
                item["skip"] = reason(e)
            result.append(item)
        data = usage(self.home)
        if sys.platform == "darwin" and self.home == (Path.home()/".codex").resolve():
            data["desktop_cache_older_than_7_days"] = sum(
                s[2] for s in cache_items(mac_profile(), 7, keep).values())
        if a.redact:
            eligible = [x for x in result if "skip" not in x]
            emit(scope=a.scope, local_bytes=data, archived_count=len(result),
                 unarchived=len(rows)-len(result), eligible=len(eligible), skipped=len(result)-len(eligible),
                 extra_files=sum(x["extra_files"] for x in eligible),
                 extra_bytes=sum(x["extra_bytes"] for x in eligible),
                 auto=bool(read(self.automatic, None)))
            return
        emit(scope=a.scope, local_bytes=data, archived=result,
             unarchived=len(rows)-len(result), auto=bool(read(self.automatic,None)))

    def execute(self, i, saved, scope, cli, shared, auto=None):
        started = False
        try:
            rows = records(self.home)
            require(i in rows, "会话已不存在")
            updated = plan(self.home, rows[i], rows, scope, self.keep(), shared)
            require(updated["key"] == saved["key"], "清单变化，重新预览")
            if auto is not None:
                require(read(self.automatic,None) == auto, "自动清理已停止")
            # Do not call delete by name. Never pass a remote endpoint.
            started = True
            done = native(self.home, cli, "--force", uid(i))
            require(done.returncode == 0, "官方删除失败，请复查本地状态")
            issues = leftovers(self.home,i)
            require(not issues, "原生删除后仍有残留 " + ", ".join(issues))
            if auto is not None:
                require(read(self.automatic,None) == auto, "自动模式已停止，保留剩余文件")
            recheck_extras(self.home, rows[i], updated, scope, self.keep(), shared)
            history(self.home,i,True,updated["history"])
            require(not history(self.home,i)[0], "共享输入历史仍有匹配项")
            remove_extras(updated)
            return {"id":i, "result":"deleted", "extra_files":len(updated["files"])}
        except FAILURES as e:
            return {"id":i,"result":"verify-needed" if started else "skipped","why":reason(e)}

    def clean(self, a):
        rows = records(self.home)
        keep = self.keep()
        shared = self.shared(rows)
        ids = sorted(set(uid(i) for i in a.id)) if a.id else sorted(
            i for i,r in rows.items() if r["archived"]==1)
        items = {}
        skipped = []
        for i in ids:
            try:
                require(i in rows, "无此本地会话")
                r = rows[i]
                if a.days:
                    require(isinstance(r["archived_at"],int)
                            and 0 < r["archived_at"] <= time.time()-86400*a.days,"未达到归档天数")
                items[i] = plan(self.home,r,rows,a.scope,keep,shared)
            except FAILURES as e:
                skipped.append({"id":i,"why":reason(e)})
        key = token([self.home, a.scope, a.days, ids, keep, [v['key'] for v in items.values()]])
        if not a.apply:
            emit(scope=a.scope, preview=[v["preview"] for v in items.values()],
                 skipped=skipped, apply_token=key if items else None)
            return
        require(items and a.apply == key, "无可执行项目或预览已过期")
        with self.locked():
            cli = cli_path()
            verify_cli(self.home, cli)
            self.shared(rows, True)
            before = shutil.disk_usage(self.home).free
            results = []
            for i,saved in items.items():
                result = self.execute(i,saved,a.scope,cli,shared)
                results.append(result)
                if result["result"] != "deleted":
                    break
            emit(results=results, skipped=skipped, unprocessed=len(items)-len(results),
                 volume_free_delta=shutil.disk_usage(self.home).free-before)
            return 3 if any(r["result"]!="deleted" for r in results) else 0

    def enable(self, a):
        require(not os.path.lexists(self.automatic), "已有自动清理策略，请先运行 auto-off")
        if a.background:
            require(sys.platform == 'darwin' and not os.path.lexists(MAC_PLIST),
                    "后台安装仅支持 macOS，且不能覆盖已有服务")
            require(not any(overlap(SCRIPT, Path.home()/name) for name in
                            ('Desktop','Documents','Downloads')),
                    "请先把技能安装到 ~/.codex/skills，再注册后台清理")
        cli = cli_path()
        rows = records(self.home)
        baseline = {i:r['archived_at'] for i,r in rows.items() if r['archived']==1}
        cfg = {"home":str(self.home), "scope":a.scope, "delay":a.delay, "version":VERSION,
               "background":a.background, "ignore":baseline, "shared":sorted(self.shared(rows)),
               "database":list(stamp(dbfile(self.home))[:2]), "cli":str(cli)}
        key = token(["arm-new-archives", cfg, self.keep()])
        if not a.apply:
            emit(action="永久删除以后新归档的本机会话", scope=a.scope, delay_seconds=a.delay,
                 existing_archives_excluded=len(baseline), background=a.background, apply_token=key)
            return
        require(a.apply == key, "启用预览已变化")
        with self.policy_lock(), self.locked():
            require(not os.path.lexists(self.automatic), "已启用自动模式")
            verify_cli(self.home, cli)
            cfg["since"] = int(time.time())
            now = records(self.home)
            require({i:r['archived_at'] for i,r in now.items() if r['archived']==1} == baseline
                    and sorted(self.shared(now)) == cfg["shared"]
                    and list(stamp(dbfile(self.home))[:2]) == cfg["database"]
                    and token(["arm-new-archives", {k:v for k,v in cfg.items() if k!="since"},
                               self.keep()]) == key, "归档或保留规则已变化，请重新预览")
            cfg["generation"] = os.urandom(12).hex()
            write(self.progress, {"generation":cfg["generation"], "ignore":{}, "shared":[]})
            write(self.last, {"enabled_at": cfg["since"]})
            write(self.automatic, cfg)
            if a.background:
                created = False
                try:
                    MAC_PLIST.parent.mkdir(exist_ok=True)
                    safe_dir(MAC_PLIST.parent)
                    with MAC_PLIST.open("xb") as fp:
                        created = True
                        plistlib.dump(mac_plist(self.home),fp)
                    subprocess.run(["/bin/launchctl","bootstrap","gui/"+str(os.getuid()),str(MAC_PLIST)],
                                   check=True,capture_output=True,timeout=15)
                except BaseException:
                    self.automatic.unlink()
                    if created:
                        MAC_PLIST.unlink(missing_ok=True)
                    raise
        emit(armed=True, scope=a.scope, background=a.background,
             next="launchd" if a.background else "运行 watch 前台监听，或由调度器执行 watch --once")

    def disable(self):
        with self.policy_lock():
            if os.path.lexists(self.automatic):
                stamp(self.automatic)
                self.automatic.unlink()
            if sys.platform == "darwin" and os.path.lexists(MAC_PLIST):
                remove_agent(self.home)
        emit(armed=False, note="关闭后普通归档保留。已执行或已提交的删除无法撤回。")

    def status(self):
        cfg = read(self.automatic,None)
        emit(version=VERSION, armed=bool(cfg), protected=self.keep(),
             policy={k:v for k,v in (cfg or {}).items() if k in
                     ("scope","since","background","delay")}, last=read(self.last,{}))

    def tick(self):
        with self.locked():
            cfg = read(self.automatic,None)
            require(cfg and cfg.get('home')==str(self.home) and cfg.get('version')==VERSION
                    and cfg.get('scope') in SCOPES and cfg.get('since',0)>0
                    and cfg.get('database') == list(stamp(dbfile(self.home))[:2]),
                    "未启用、配置变化或索引已更换")
            require(not read(self.last,{}).get("paused"), "上次执行异常，先检查 status 并 auto-off")
            progress = read(self.progress, {})
            require(progress.get("generation") == cfg.get("generation") and cfg.get("generation"), "进度记录不匹配")
            now = int(time.time())
            rows = records(self.home)
            ids = sorted(i for i,r in rows.items()
                         if r['archived']==1 and isinstance(r['archived_at'],int)
                         and cfg['since'] <= r['archived_at'] <= now - cfg['delay']
                         and i not in cfg["ignore"] and i not in progress["ignore"])
            if not ids:
                return 0
            keep = self.keep()
            shared = set(cfg["shared"]) | set(progress["shared"]) | self.shared(rows, True)
            targets = {}
            skipped = []
            for i in ids:
                try:
                    targets[i] = plan(self.home, rows[i], rows, cfg["scope"], keep, shared)
                except FAILURES as e:
                    skipped.append({"id":i,"why":reason(e)})
            # A skipped archive must not disappear later when a protection is removed.
            for i in ids:
                progress["ignore"][i] = rows[i]["archived_at"]
            progress["shared"] = sorted(shared)
            require(read(self.automatic,None) is not None, "自动模式已停止")
            # Commit exclusions before the first side effect. No retry after interruption.
            # A concurrent auto-off may unlink the policy; never recreate it here.
            if len(targets)>10:
                write(self.last, {"paused":True,"time":now,"reason":"一次超过 10 条，暂停并等待人工预览"})
                raise Refuse("一次超过 10 条，已暂停")
            cli = cli_path()
            require(str(cli) == cfg["cli"], "CLI 路径已更换")
            if targets:
                verify_cli(self.home, cli)
            require(os.path.lexists(self.automatic), "自动模式已停止")
            write(self.progress,progress)
            results = []
            for i,saved in targets.items():
                write(self.last, {"paused":True,"time":now,"started":i})
                result = self.execute(i, saved, cfg["scope"], cli, shared, cfg)
                results.append(result)
                if result["result"] != "deleted":
                    break
            paused = any(r['result']!='deleted' for r in results)
            summary = dict(time=now, results=results, skipped=skipped,
                           unprocessed=len(targets)-len(results), paused=paused)
            write(self.last, summary)
            emit(**summary)
            return 3 if paused else 0

    def watch(self,a):
        require(self.automatic.exists(), "尚未启用自动清理")
        while self.automatic.exists():
            result = self.tick()
            if result or a.once:
                return result
            time.sleep(5)


def number(value):
    n = int(value)
    if not 0 <= n <= 31536000:
        raise argparse.ArgumentTypeError("需要非负整数")
    return n


def parser():
    p = argparse.ArgumentParser(description="Codex 本地清理 · 先预览，按完整 UUID 操作")
    p.add_argument('--home', type=Path, default=Path(os.getenv('CODEX_HOME') or '~/.codex'))
    p.add_argument('--version',action='version',version=VERSION)
    sub = p.add_subparsers(dest='cmd',required=True)
    for cmd,desc in [
        ('scan','只读占用与归档清单'), ('clean','预览或清理归档会话'),
        ('cache','预览或清理闲置的 macOS 桌面网页缓存'), ('protect','保护会话或路径'),
        ('unprotect','移除指定保护规则'), ('auto-on','预览或启用新归档自动删除'),
        ('auto-off','关闭自动删除，恢复普通归档'), ('status','查看保护与自动策略'),
        ('watch','执行已启用的自动策略')]:
        c = sub.add_parser(cmd,help=desc)
        if cmd in ('clean','scan','auto-on'):
            c.add_argument('--scope',choices=SCOPES,default='chat',help='会话 / 加专属资源 / 再加 work / 再加 outputs')
        if cmd in ('clean','cache','auto-on'):
            c.add_argument('--apply',metavar='TOKEN',help='指定本次预览确认码才执行')
        if cmd in ('clean','cache'):
            c.add_argument('--days',type=number,default=7 if cmd=='cache' else 0)
        if cmd == 'scan':
            group = c.add_mutually_exclusive_group()
            group.add_argument('--titles',action='store_true')
            group.add_argument('--redact', action='store_true', help='只输出统计值，隐藏路径、会话标识和标题')
        if cmd == 'clean':
            group = c.add_mutually_exclusive_group(required=True)
            group.add_argument('--id',action='append',metavar='UUID')
            group.add_argument('--all',action='store_true')
        if cmd in ('protect','unprotect'):
            group = c.add_mutually_exclusive_group(required=True)
            group.add_argument('--id',metavar='UUID')
            group.add_argument('--path')
        if cmd=='auto-on':
            c.add_argument('--background',action='store_true',help='安装 macOS 登录后台任务')
            c.add_argument('--delay',type=number,default=0,help='延迟秒数，默认下一次检查即删除')
        if cmd=='watch':
            c.add_argument('--once',action='store_true')
    return p


def main():
    a = parser().parse_args()
    c = Cleaner(a.home.expanduser().resolve(strict=True))
    if a.cmd == 'status':
        return c.status()
    if a.cmd == 'auto-off':
        return c.disable()
    return {"scan":c.inspect, "clean":c.clean, "cache":c.cache, "protect":c.protection,
            "unprotect":c.protection, "auto-on":c.enable, "watch":c.watch}[a.cmd](a)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(main() or 0)
    except KeyboardInterrupt:
        sys.exit(130)
    except (Refuse, OSError, ValueError, KeyError, TypeError, sqlite3.Error,
            subprocess.SubprocessError) as exc:
        emit(error=reason(exc))
        sys.exit(2)
