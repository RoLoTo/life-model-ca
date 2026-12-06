"""Entry point copied into a trusted optimizer archive."""

import argparse
import hashlib
import json
import os
import platform
import re
import stat
import sys
from importlib import metadata, util
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

if __name__ in {"__main__", "__mp_main__"}:
    sys.dont_write_bytecode = True


def file_hash(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def environment() -> dict[str, str]:
    return {
        "implementation": sys.implementation.name,
        "python": platform.python_version(),
        "platform": sys.platform,
        "machine": platform.machine(),
    }


class OutputDirectory:
    """Track an output destination without disturbing an existing empty directory."""

    def __init__(self, requested: Path, *, allow_empty: bool = False):
        requested = Path(requested).expanduser()
        if requested.is_symlink():
            raise ValueError("Archive output cannot be a symbolic link")
        self.path = requested.resolve()
        if self.path == Path.cwd().resolve():
            raise ValueError("Archive output cannot be the current directory")
        self.allow_empty = allow_empty
        self._original = self._state()

    def _state(self) -> tuple[int, int, int, int] | None:
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("Archive output cannot be a symbolic link")
        if not self.allow_empty or not stat.S_ISDIR(info.st_mode) or any(self.path.iterdir()):
            raise ValueError("Archive output directory must be empty or absent")
        return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns

    def publish(self, staged: Path) -> None:
        try:
            current = self._state()
        except ValueError as error:
            raise ValueError("Archive output changed during the run") from error
        if current != self._original:
            raise ValueError("Archive output changed during the run")
        try:
            staged.rename(self.path)
        except OSError as error:
            raise ValueError(f"Could not publish archive to {self.path}: {error.strerror}") from error


def bundle_members(root: Path) -> dict[str, Path]:
    """Accept regular files and directories only before reading bundle contents."""
    members = {}
    for path in root.rglob("*"):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        name = path.relative_to(root).as_posix()
        if not stat.S_ISREG(mode):
            raise ValueError(f"Unsafe bundle member: {name}")
        members[name] = path
    return members


def _string_map(value) -> bool:
    return isinstance(value, dict) and all(isinstance(item, str) and item for item in value.values())


def _valid_digest(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _verified_manifest(root: Path) -> dict:
    manifest_path = root / "replay-manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("Unsafe or missing bundle manifest")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("version")) is not int
        or manifest["version"] != 1
        or manifest.get("kind") not in ("native", "private")
        or not _string_map(manifest.get("files"))
        or not _string_map(manifest.get("packages"))
        or not manifest["packages"]
        or not _string_map(manifest.get("environment"))
        or set(manifest["environment"]) != set(environment())
        or not isinstance(manifest.get("engine"), dict)
    ):
        raise ValueError("Unsupported optimizer replay manifest")
    for name, expected in manifest["files"].items():
        if not _valid_digest(expected):
            raise ValueError(f"Invalid bundle digest: {name}")
        member = PurePosixPath(name)
        if (
            member.is_absolute()
            or ".." in member.parts
            or member.as_posix() != name
            or not member.parts
            or "\\" in name
            or ":" in name
        ):
            raise ValueError(f"Unsafe bundle member: {name}")
        target = root
        for part in member.parts:
            target = target / part
            if target.is_symlink():
                raise ValueError(f"Unsafe bundle member: {name}")
        if not target.is_file() or file_hash(target) != expected:
            raise ValueError(f"Integrity check failed: {name}")
    actual_files = set(bundle_members(root)) - {"replay-manifest.json"}
    if actual_files != manifest["files"].keys():
        raise ValueError("Bundle files differ from the manifest")
    engine = manifest["engine"]
    if (
        not {"source_hash", "commit", "dirty"} <= engine.keys()
        or not _valid_digest(engine["source_hash"])
        or (engine["commit"] is not None and not isinstance(engine["commit"], str))
        or (engine["dirty"] is not None and type(engine["dirty"]) is not bool)
        or ("configured_pin" in engine and not isinstance(engine["configured_pin"], str))
    ):
        raise ValueError("Invalid engine provenance in replay manifest")
    return manifest


def _check_environment(manifest: dict) -> None:
    if environment() != manifest["environment"]:
        raise ValueError("Replay needs the archived Python version, platform, and architecture")
    mismatches = []
    for name, expected in manifest["packages"].items():
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            installed = None
        if installed != expected:
            mismatches.append(f"{name}=={expected}")
    if mismatches:
        raise ValueError("Replay needs the pinned packages in requirements.txt: " + ", ".join(mismatches))


def _require_bundled_module(name: str, path: Path) -> None:
    spec = util.find_spec(name)
    if spec is None or spec.origin is None or Path(spec.origin).resolve() != path:
        raise ValueError(f"Replay could not select its bundled {name} package")


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify or replay a trusted optimizer archive")
    parser.add_argument("--check", action="store_true", help="verify archive files without loading the runtime")
    parser.add_argument("--mode", choices=("search", "winner"), default="search")
    parser.add_argument("--output", type=Path, help="new directory for replay results")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    try:
        manifest = _verified_manifest(root)
        if args.check:
            return 0
        if args.output is None or not sys.flags.isolated:
            raise ValueError("Run with python -I replay.py --output NEW_DIRECTORY")
        target = OutputDirectory(args.output)
        output = target.path
        if output.is_relative_to(root):
            raise ValueError("Replay needs a new directory outside the archive")
        _check_environment(manifest)

        os.umask(0o077)
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
        sys.dont_write_bytecode = True
        code = root / "source-code"
        engine = code / "life-model-ca"
        sys.path[:0] = [str(engine / "src"), str(code)]
        os.environ["LIFE_MODEL_CHECKOUT"] = str(engine)
        _require_bundled_module("life_model", engine / "src/life_model/__init__.py")
        if manifest["kind"] == "private":
            _require_bundled_module("models", code / "models/__init__.py")
            from models.integrated.optimizer_replay import replay
        else:
            from life_model.optimize import replay
        output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".replay-", dir=output.parent) as staging:
            pending = Path(staging) / "output"
            replay(root, pending, args.mode)
            target.publish(pending)
    except (ValueError, KeyError, OSError, RuntimeError) as error:
        print(f"Replay error: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    raise SystemExit(main())
