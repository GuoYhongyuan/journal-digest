"""Back up the local journal state and restore it in a fresh directory."""

import argparse
import json
import re
import shutil
import sqlite3
from contextlib import closing, contextmanager
from hashlib import file_digest
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from journal_catalog import CATALOG_DB
from journal_marks import DB_NAME as MARKS_DB
from journal_store import DB_NAME as STATE_DB

DEFAULT_STATE = Path(__file__).resolve().parent / "周报运行"
DATABASES = {CATALOG_DB, MARKS_DB, STATE_DB}
MANIFEST = "journal-backup.json"
REPORT = re.compile(r"(?:weekly|preview)-\d{4}-\d{2}-\d{2}_\d{4}-\d{2}-\d{2}\.html")
MANUAL = re.compile(r"[a-f0-9]{16}\.(?:json|html)")


def allowed(name):
    path = PurePosixPath(name)
    if path.as_posix() != name:
        return False
    if len(path.parts) == 1:
        return name in DATABASES or name == "latest.json"
    if len(path.parts) != 2:
        return False
    folder, file = path.parts
    return bool(folder == "reports" and REPORT.fullmatch(file) or folder == "manual" and MANUAL.fullmatch(file))


def inputs(root):
    names = [name for name in sorted(DATABASES) if (root / name).is_file()]
    for folder in ("reports", "manual"):
        if (root / folder).is_dir():
            names.extend(name for entry in sorted((root / folder).iterdir())
                         if allowed(name := f"{folder}/{entry.name}") and entry.is_file())
    if (root / "latest.json").is_file():
        names.append("latest.json")
    return names


def verified_file(root, name):
    if not isinstance(name, str) or not allowed(name):
        raise ValueError("备份包含不可识别的路径")
    path = root / name
    if path.is_symlink() or not path.resolve().is_relative_to(root) or not path.is_file():
        raise ValueError(f"备份文件不可用：{name}")
    return path


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def database_check(db, name):
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError(f"SQLite 校验失败：{name}")


def check_pointer(root, names):
    if "latest.json" not in names:
        return
    pointer = json.loads((root / "latest.json").read_text(encoding="utf-8"))
    if not isinstance(pointer, dict) or not isinstance(pointer.get("file"), str):
        raise ValueError("latest.json 格式无效，请在采集和出报完成后重试")
    if f"reports/{pointer['file']}" not in names:
        raise ValueError("最新一期周报不在备份中，请在采集和出报完成后重试")


@contextmanager
def new_directory(destination):
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"请指定尚未创建的目录：{destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent, prefix="journal-digest-") as temp:
        stage = Path(temp) / "state"
        stage.mkdir()
        yield stage
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"目标目录已存在：{destination}")
        stage.rename(destination)


def backup(state, destination):
    state, destination = state.resolve(), destination.absolute()
    if destination.resolve().is_relative_to(state):
        raise ValueError("请把备份放在运行目录外")
    names = inputs(state)
    if not names:
        raise ValueError("该目录没有可备份的期刊周报数据")
    with new_directory(destination) as output:
        hashes = {}
        for name in names:
            source = verified_file(state, name)
            target = output / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if name in DATABASES:
                with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=10)) as original:
                    with closing(sqlite3.connect(target)) as clone:
                        original.backup(clone)
                        database_check(clone, name)
            else:
                shutil.copyfile(source, target)
            hashes[name] = digest(target)
        check_pointer(output, hashes)
        manifest = json.dumps({"format": 1, "sha256": hashes}, ensure_ascii=False, indent=2)
        (output / MANIFEST).write_text(manifest + "\n", encoding="utf-8")
    return len(names)


def restore(source, destination):
    source, destination = source.resolve(), destination.absolute()
    if destination.resolve().is_relative_to(source):
        raise ValueError("请把运行目录放在备份目录外")
    manifest = json.loads((source / MANIFEST).read_text(encoding="utf-8"))
    hashes = manifest["sha256"]
    if manifest["format"] != 1 or not isinstance(hashes, dict) or not hashes:
        raise ValueError("不支持此备份格式")
    with new_directory(destination) as output:
        for name, expected in hashes.items():
            original = verified_file(source, name)
            target = output / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, target)
            if digest(target) != expected:
                raise ValueError(f"文件校验失败：{name}")
            if name in DATABASES:
                with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as db:
                    database_check(db, name)
        check_pointer(output, hashes)
    return len(hashes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("backup", "restore"))
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--backup-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        count = (backup(args.state_dir, args.backup_dir) if args.action == "backup"
                 else restore(args.backup_dir, args.state_dir))
    except (OSError, sqlite3.Error, ValueError, KeyError) as error:
        parser.exit(1, f"{error}\n")
    print(f"{args.action} · {count} 个文件")


if __name__ == "__main__":
    main()
