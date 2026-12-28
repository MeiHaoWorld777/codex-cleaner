"""Read-only Codex discovery and bounded, identity-checked file operations."""
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import unicodedata
import uuid


class Refuse(Exception):
    """Short diagnostic suitable for display without printing chat content."""


def require(ok, why):
    if not ok:
        raise Refuse(why)


def uid(s):
    try:
        return str(uuid.UUID(s))
    except (ValueError, TypeError, AttributeError):
        raise Refuse("需要完整的会话 UUID")


def token(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:20]


def regular(st):
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.getuid()


def stamp(p):
    st = p.lstat()
    require(regular(st) and p.resolve(strict=True) == p, "文件链接或所有者异常")
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def safe_dir(p):
    st = p.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()
            and p.resolve(strict=True) == p, "目录链接或所有者异常")


def atomic(p, data, expected=None):
    safe_dir(p.parent)
    if os.path.lexists(p):
        stamp(p)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".cleaner-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if expected is not None:
            require(stamp(p) == expected, "写入前历史已变化，保留原记录")
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextlib.contextmanager
def reader(p):
    stamp(p)
    db = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        yield db
    finally:
        db.close()


def dbfile(home):
    names = [p for p in home.glob("state_*.sqlite") if re.fullmatch(r'state_\d+\.sqlite', p.name)]
    require(len(names) == 1, "未找到唯一的 state_N.sqlite，停止处理会话")
    return names[0]


def records(home, titles=False):
    with reader(dbfile(home)) as db:
        cols = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
        required = {"id", "cwd", "rollout_path", "archived", "archived_at"}
        require(required <= cols, "无法识别会话索引")
        fields = required | ({"is_pinned", "attached_thread_parent_id", "project_id"} & cols)
        if titles and "title" in cols:
            fields.add("title")
        rows = [dict(r) for r in db.execute("SELECT " + ",".join(sorted(fields)) + " FROM threads")]
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        attached = set()
        if 'thread_attachments' in tables:
            attached.update(r[0] for r in db.execute("SELECT DISTINCT thread_id FROM thread_attachments"))
        if 'thread_spawn_edges' in tables:
            for row in db.execute("SELECT parent_thread_id,child_thread_id FROM thread_spawn_edges"):
                attached.update(row)
        attached.update(r.get('attached_thread_parent_id') for r in rows)
        for r in rows:
            r["linked"] = r["id"] in attached or bool(r.get('attached_thread_parent_id'))
        require(len({r['id'] for r in rows}) == len(rows), "会话索引中有重复标识")
        return {r['id']: r for r in rows}


def roll(home, r):
    i = uid(r["id"])
    require(i == r["id"] and r["archived"] == 1, "未归档或 ID 无效")
    require(not r.get('is_pinned'), "已置顶")
    require(not r["linked"], "有子会话、父会话或关联资源")
    require(i not in (os.getenv("CODEX_THREAD_ID"), os.getenv("CODEX_SESSION_ID")), "当前会话")
    path = Path(r["rollout_path"])
    base = home / "archived_sessions"
    require(path.parent == base and re.fullmatch(
        r"rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-" + re.escape(i) + r"\.jsonl(?:\.zst)?",
        path.name), "索引与归档路径不符")
    safe_dir(base)
    matches = list(base.glob("*" + i + ".jsonl*"))
    require(len(matches) == 1 and matches[0] in (path, Path(str(path)+".zst")), "归档文件缺失或重名")
    p = matches[0]
    meta = stamp(p)
    require(meta[2] > 0, "归档文件为空")
    return p, meta


def check_writer(home, i):
    lock = home / 'thread-writer-locks' / (i + '.lock')
    if os.path.lexists(lock):
        stamp(lock)
        with lock.open('rb') as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise Refuse("会话仍在写入")


def history(home, i, apply=False, expected=None):
    """Keep all nonmatching lines byte-for-byte. No broad text matching."""
    p = home / 'history.jsonl'
    if not os.path.lexists(p):
        return (0, None)
    sig = stamp(p)
    require(sig[2] <= 128 * 1024**2, "共享输入记录过大，需人工检查")
    with p.open("rb") as src:
        if apply:
            fcntl.flock(src, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rest = bytearray()
        matched = hashlib.sha256()
        removed = 0
        for line in src:
            try:
                item = json.loads(line)
            except (ValueError, UnicodeError):
                item = None
            if isinstance(item, dict) and item.get("session_id") == i:
                removed += len(line)
                matched.update(line)
            elif apply:
                rest.extend(line)
        snapshot = (removed, matched.hexdigest() if removed else None)
        require(stamp(p) == sig, "输入历史有更新，保留共享记录")
        if apply and removed:
            require(snapshot == expected, "匹配的输入已改变，保留共享记录")
            atomic(p, rest, expected=sig)
    return snapshot


def leftovers(home, i):
    issues = []
    if i in records(home):
        issues.append("会话索引")
    if any((home/'archived_sessions').glob('*'+i+'.jsonl*')):
        issues.append("归档正文")
    for p in home.glob('thread_history_*.sqlite'):
        with reader(p) as db:
            for name in ("thread_items", "thread_turns", "thread_realtime_items",
                         "thread_history_projection_state"):
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone():
                    if db.execute("SELECT 1 FROM "+name+" WHERE thread_id=? LIMIT 1", (i,)).fetchone():
                        issues.append(name)
    return issues


def path_key(p):
    # Treat case and composed/decomposed Unicode aliases conservatively on every OS.
    real = Path(p).resolve()
    return Path(unicodedata.normalize("NFC", str(real).casefold()))


def overlap(a, b):
    a, b = path_key(a), path_key(b)
    return a == b or a in b.parents or b in a.parents


def shared_paths(rows):
    # Persist overlap even if the child thread is deleted first.
    from collections import Counter
    counts = Counter(path_key(r["cwd"]) for r in rows.values() if r["cwd"])
    shared = {p for p, n in counts.items() if n > 1}
    for p in counts:
        for parent in p.parents:
            if parent in counts:
                shared.update((p, parent))
    return {token(str(p)) for p in shared}


def task_root(r, rows, shared):
    """Only the standard single-thread Documents/Codex/date/slug layout."""
    p = Path(r['cwd'])
    root = Path.home().resolve() / "Documents" / "Codex"
    if (not p.is_absolute() or root != p.parent.parent or not p.is_dir()
            or r.get("project_id") or token(str(path_key(p))) in shared):
        return None
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", p.parent.name):
        return None
    try:
        datetime.date.fromisoformat(p.parent.name)
    except ValueError:
        return None
    if p.name.startswith('.') or p.resolve() != p or overlap(p, Path(__file__).resolve()):
        return None
    if any(x["id"] != r["id"] and x["cwd"] and overlap(Path(x["cwd"]).resolve(), p)
           for x in rows.values()):
        return None
    names = {q.name for q in p.iterdir()}
    if not {'work', 'outputs'} <= names or names - {'work', 'outputs', '.DS_Store'}:
        return None
    if not all((p/n).is_dir() and not (p/n).is_symlink() and not os.path.ismount(p/n)
               for n in ('work', 'outputs')):
        return None
    return p


def scoped_roots(home, r, rows, scope, shared):
    i = r["id"]
    if scope == 'chat':
        return [], False
    roots = [home / name / i for name in ("generated_images", "attachments")]
    vis = home / "visualizations"
    if vis.is_dir() and vis.resolve() == vis:
        for p in vis.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/[0-9][0-9]/" + i):
            roots.append(p)
    task = None
    # A database imported from a different profile must not select this user's Documents.
    if scope in ("work","task") and home == Path.home().resolve()/".codex":
        task = task_root(r, rows, shared)
    if task:
        roots.append(task/'work')
        if scope == 'task':
            roots.append(task/'outputs')
    return [p for p in roots if os.path.lexists(p)], bool(task)


MARKERS = {'.git', '.hg', '.svn', '.keep', '.codex-keep', 'node_modules', '.venv',
           'pyproject.toml', 'package.json', 'cargo.toml', 'go.mod', '.env', 'agents.md'}


def walk_scope(root):
    safe_dir(root)
    dev = root.stat().st_dev
    files = {}
    dirs = []
    stack = [root]
    while stack:
        d = stack.pop()
        safe_dir(d)
        require(d.stat().st_dev == dev and not os.path.ismount(d), "检测到挂载点")
        dirs.append(d)
        for p in d.iterdir():
            require(p.name.casefold() not in MARKERS, "检测到项目或保留标记")
            require(not p.is_symlink(), "目录中有符号链接")
            if p.is_dir():
                stack.append(p)
            else:
                files[p] = stamp(p)
                require(files[p][0] == dev, "不跨设备删除")
            require(len(files)+len(stack)+len(dirs) <= 50000, "文件太多，需人工复核")
    return files, dirs


def plan(home, r, rows, scope, keep, shared=()):
    i = r['id']
    p, sig = roll(home, r)
    require(i not in keep["ids"], "已保护会话")
    check_writer(home, i)
    require(r["cwd"] and Path(r["cwd"]).is_absolute(), "缺少可信的工作区路径")
    require(not os.path.lexists(Path(r["cwd"])/'.codex-keep'), "工作区含 .codex-keep")
    roots, task = scoped_roots(home, r, rows, scope, shared)
    protected = [Path(x) for x in keep["paths"]]
    for x in protected:
        require(not any(overlap(x, t) for t in [p, Path(r['cwd']).resolve(), *roots,
                                                   home/'history.jsonl']), "命中保留路径")
    files, dirs = {}, []
    for root in roots:
        require(not overlap(root, Path(__file__)), "保留正在运行的技能")
        require(not any(x['id'] != i and x['cwd'] and overlap(Path(x['cwd']).resolve(), root)
                        for x in rows.values()), "资源关联其他会话")
        found, ds = walk_scope(root)
        files.update(found)
        dirs.extend(ds)
    hist = history(home, i)
    preview = dict(id=i, archived_at=r["archived_at"], transcript_bytes=sig[2],
                   input_bytes=hist[0], extra_files=len(files), extra_bytes=sum(x[2] for x in files.values()),
                   task_files=task, roots=[str(q) for q in roots])
    if scope in ("task","work") and not task:
        preview["workspace_kept"] = "共享、登记项目或非标准独占任务目录"
    if task:
        preview["outputs_in_scope"] = scope == "task"
    fp = token([scope, i, r['archived_at'], r['cwd'], str(p), sig, hist,
                sorted((str(k), v) for k, v in files.items()), sorted(map(str, dirs))])
    return {"preview":preview, "history":hist, "key":fp, "files":files, "dirs":dirs, "roots":roots}


def recheck_extras(home, row, saved, scope, keep, shared):
    i = row['id']
    require(i not in keep["ids"] and not os.path.lexists(Path(row["cwd"])/".codex-keep"),
            "删除期间新增保护，保留其余文件")
    require(not any(overlap(Path(x),home/'history.jsonl') or overlap(Path(x),Path(row['cwd']))
                    for x in keep["paths"]), "目录或输入历史已受保护")
    if not saved["roots"]:
        return
    remaining = records(home)
    roots, _ = scoped_roots(home, row, remaining, scope, shared)
    require(set(roots) == set(saved["roots"]), "目录范围已变化")
    files = {}
    dirs = []
    for root in roots:
        require(not any(overlap(Path(x),root) or overlap(Path(x),Path(row["cwd"]))
                        for x in keep["paths"]), "目录已受保护")
        require(not any(x['cwd'] and overlap(Path(x["cwd"]), root) for x in remaining.values()),
                "目录已被其他会话使用")
        items, subdirs = walk_scope(root)
        files.update(items)
        dirs.extend(subdirs)
    require(files == saved["files"] and set(dirs) == set(saved["dirs"]), "目录内容发生变化")


def remove_extras(pl):
    # Never recursively delete a directory. A new or changed file cancels the pass.
    for p, before in pl["files"].items():
        require(stamp(p) == before, "清单已变化，保留其余文件")
    for p, before in pl["files"].items():
        require(stamp(p) == before, "文件有更新")
        p.unlink()
    for d in reversed(pl["dirs"]):
        with contextlib.suppress(OSError):
            if d.resolve() == d:
                d.rmdir()


def usage(home):
    def size(root):
        if root.is_symlink() or not root.is_dir():
            return 0
        total = 0
        for directory, _, files in os.walk(root):
            for name in files:
                try:
                    s = (Path(directory)/name).lstat()
                    if stat.S_ISREG(s.st_mode):
                        total += s.st_size
                except OSError:
                    continue
        return total
    keys = ("sessions", "archived_sessions", "generated_images", "attachments", "visualizations",
            "cache", "worktrees", "skills", "plugins")
    result = {k:size(home/k) for k in keys}
    result["databases"] = sum(p.lstat().st_size for p in home.glob("*.sqlite*") if not p.is_symlink())
    return result
