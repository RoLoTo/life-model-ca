"""Capture the optimizer runtime and inputs without copying either repository."""

import hashlib
import json
import shutil
import subprocess
from importlib import metadata
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from . import replay_launcher

_ENGINE_REQUIREMENTS = (
    "jinja2",
    "matplotlib",
    "mesa",
    "networkx",
    "numpy",
    "packaging",
    "pandas",
    "pydantic",
    "pyyaml",
)


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def runtime_files(source: Path) -> list[Path]:
    """List Python modules and packaged YAML resources in the engine."""
    resources = {("config", "data"), ("spec", "examples")}
    files = []
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        if any(part.startswith(".") or part in {"__pycache__", "tests"} for part in relative.parts):
            continue
        if path.is_symlink():
            raise ValueError(f"Cannot archive a linked engine member: {relative}")
        if path.is_file() and (path.suffix == ".py" or (path.suffix == ".yaml" and relative.parts[:2] in resources)):
            files.append(path)
    return files


def runtime_hash(source: Path) -> str:
    digest = hashlib.sha256()
    for path in runtime_files(source):
        digest.update(path.relative_to(source).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def engine_origin() -> dict[str, str | bool | None]:
    """Fingerprint the running package and record its source revision where available."""
    source = Path(__file__).resolve().parent
    checkout = source.parents[1]
    revision = dirty = None
    if (checkout / ".git").exists():
        git = ["git", "--no-optional-locks", "-C", str(checkout)]
        head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
        status = subprocess.run(
            [*git, "status", "--porcelain", "--", str(source.relative_to(checkout))],
            capture_output=True,
            text=True,
            check=False,
        )
        revision = head.stdout.strip() if head.returncode == 0 else None
        dirty = bool(status.stdout.strip()) if status.returncode == 0 else None
    elif (checkout / "REVISION").is_file():
        revision = (checkout / "REVISION").read_text(encoding="utf-8").strip() or None
    return {"commit": revision, "dirty": dirty, "source_hash": runtime_hash(source)}


def _pins(requirements: list[str]) -> dict[str, str]:
    pending = [Requirement(name) for name in requirements]
    seen: set[tuple[str, tuple[str, ...]]] = set()
    pinned = {}
    while pending:
        requirement = pending.pop()
        name = canonicalize_name(requirement.name)
        extras = tuple(sorted(requirement.extras))
        if (name, extras) in seen:
            continue
        seen.add((name, extras))
        package = metadata.distribution(name)
        pinned[name] = package.version
        for item in package.requires or ():
            dependency = Requirement(item)
            if dependency.marker is None or any(
                dependency.marker.evaluate({"extra": extra}) for extra in ("", *extras)
            ):
                pending.append(dependency)
    return dict(sorted(pinned.items()))


def write_replay_bundle(
    root: Path,
    *,
    kind: str,
    sampler: str,
    origin: dict | None = None,
) -> None:
    """Add an executable replay and manifest to an unpublished archive directory."""
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Replay bundle needs an unpublished archive directory")
    replay_launcher.bundle_members(root)
    for name in ("replay-manifest.json", "replay.py", "requirements.txt", "source-code/life-model-ca"):
        if (root / name).exists():
            raise ValueError(f"Replay bundle member already exists: {name}")

    selected = engine_origin()
    origin = selected if origin is None else origin
    if any(origin.get(key) != value for key, value in selected.items()):
        raise ValueError("Selected engine source changed before it could be archived")
    source = Path(__file__).resolve().parent
    engine = root / "source-code/life-model-ca"
    archived = engine / "src/life_model"
    for path in runtime_files(source):
        target = archived / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    actual_hash = runtime_hash(archived)
    if actual_hash != origin["source_hash"] or engine_origin() != selected:
        raise ValueError("Selected engine source changed before it could be archived")
    (engine / "REVISION").write_text((origin["commit"] or "") + "\n", encoding="utf-8")
    shutil.copyfile(archived / "replay_launcher.py", root / "replay.py")
    packages = list(_ENGINE_REQUIREMENTS)
    if kind == "private":
        packages.append("ruamel.yaml")
    if sampler == "tpe":
        packages.append("optuna")
    pins = _pins(packages)
    (root / "requirements.txt").write_text(
        "".join(f"{package}=={version}\n" for package, version in pins.items()), encoding="utf-8"
    )
    write_json(
        root / "replay-manifest.json",
        {
            "version": 1,
            "kind": kind,
            "engine": origin,
            "environment": replay_launcher.environment(),
            "packages": pins,
            "files": {
                name: replay_launcher.file_hash(path)
                for name, path in sorted(replay_launcher.bundle_members(root).items())
            },
        },
    )
