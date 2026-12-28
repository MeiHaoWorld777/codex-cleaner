"""Install only the skill files. No service, cleanup or network access."""
import os
from pathlib import Path
import shutil
import sys
import tempfile

FILES = ("SKILL.md","agents/openai.yaml","references/operations.md",
         "scripts/cleaner.py","scripts/storage.py")


def install():
    if os.name != "posix" or sys.version_info < (3,9):
        raise SystemExit("需要 macOS 或 Linux 以及 Python 3.9+")
    src = Path(__file__).resolve().parent/"skills/codex-cleaner"
    home = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser().resolve()
    parent = home/"skills"
    dest = parent/"codex-cleaner"
    if parent.is_symlink() or os.path.lexists(dest):
        raise SystemExit("安装位置已有文件或使用链接，未覆盖。升级前请关闭自动模式并检查现有版本。")
    parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as stage:
        child = Path(stage)/dest.name
        for name in FILES:
            p = src/name
            if not p.is_file() or p.resolve()!=p:
                raise SystemExit("缺少文件或文件指向其他位置")
            target = child/name
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(p,target)
            target.chmod(0o700 if name=="scripts/cleaner.py" else 0o600)
        child.rename(dest)
    print("技能已安装到", dest)
    print("安装不会启动监听或删除会话。新开一个对话，输入 $codex-cleaner 检查占用。")


if __name__=="__main__":
    install()
