"""Local online SQLite backups. Restore only into a new directory."""
from contextlib import closing
from datetime import date
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile

DATABASES = ("radar.db", "brain.db", "quant.db")


def _manifest(root: Path) -> dict:
    files = [root / name for name in DATABASES] + sorted((root / "snapshots").glob("*.json"))
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


def verify(root: Path):
    if json.loads((root / "manifest.json").read_text()) != _manifest(root):
        raise ValueError("备份文件校验失败")
    for name in DATABASES:
        with closing(sqlite3.connect((root / name).as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError(f"{name} 完整性检查失败")


def backup(data: Path, day: date, keep: int = 7) -> Path:
    folder = data.resolve() / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    target = folder / day.isoformat()
    if target.exists():
        verify(target)
        return target
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        stage = Path(tmp) / "stage"
        stage.mkdir(mode=0o700)
        for name in DATABASES:
            with closing(sqlite3.connect((folder.parent / name).as_uri() + "?mode=ro", uri=True)) as src:
                with closing(sqlite3.connect(stage / name)) as dest:
                    src.backup(dest)
        (stage / "snapshots").mkdir()
        for path in (folder.parent / "snapshots").glob("*.json"):
            shutil.copyfile(path, stage / "snapshots" / path.name)
        (stage / "manifest.json").write_text(json.dumps(_manifest(stage)))
        verify(stage)
        (stage / ".radar-backup").touch()
        stage.rename(target)
    copies = sorted(p for p in folder.glob("????-??-??") if (p / ".radar-backup").is_file() and not p.is_symlink())
    for old in copies[:-max(1, keep)]:
        if old != target:
            shutil.rmtree(old)
    return target


def restore(source: Path, destination: Path):
    source = source.resolve()
    verify(source)
    destination.mkdir(mode=0o700)
    for name in DATABASES:
        shutil.copyfile(source / name, destination / name)
    shutil.copytree(source / "snapshots", destination / "snapshots")
    if _manifest(destination) != _manifest(source):
        raise ValueError("恢复校验失败")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("--restore-to", type=Path)
    args = parser.parse_args()
    if args.restore_to:
        restore(args.source, args.restore_to)
    else:
        print(backup(args.source, date.today()))
