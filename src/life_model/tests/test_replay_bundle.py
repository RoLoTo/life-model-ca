"""Optimizer restore packages validate the contents before running bundled code."""

import json
import subprocess
import sys

import pytest

from life_model import replay_bundle


@pytest.mark.parametrize("path", ["starting-spec.json", "source-code/life-model-ca/src/life_model/optimize.py"])
def test_replay_detects_changed_input_or_source(tmp_path, path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "starting-spec.json").write_text("{}")
    replay_bundle.write_replay_bundle(bundle, kind="native", sampler="grid")
    (bundle / path).write_text("changed")
    result = subprocess.run(
        [sys.executable, "-I", str(bundle / "replay.py"), "--output", str(tmp_path / "new")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "Integrity check failed" in result.stderr
    assert not (tmp_path / "new").exists()


@pytest.mark.parametrize("member", ["../escape", "/escape", "C:\\escape", "nested\\..\\escape"])
def test_replay_rejects_manifest_paths_outside_bundle(tmp_path, member):
    replay_bundle.write_replay_bundle(tmp_path, kind="native", sampler="grid")
    manifest_path = tmp_path / "replay-manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][member] = "0" * 64
    manifest_path.write_text(json.dumps(manifest))
    result = subprocess.run(
        [sys.executable, "-I", str(tmp_path / "replay.py"), "--check"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 2
    assert "Unsafe bundle member" in result.stderr


def test_bundle_preserves_existing_manifest_and_rejects_symlink_members(tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir()
    manifest = existing / "replay-manifest.json"
    manifest.write_text("original")
    with pytest.raises(ValueError, match="already exists"):
        replay_bundle.write_replay_bundle(existing, kind="native", sampler="grid")
    assert manifest.read_text() == "original"
    assert not (existing / "source-code").exists()

    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "starting-spec.json").symlink_to(manifest)
    with pytest.raises(ValueError, match="Unsafe bundle member"):
        replay_bundle.write_replay_bundle(linked, kind="native", sampler="grid")
    assert not (linked / "source-code").exists()


def test_replay_rejects_dangling_output_link(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    replay_bundle.write_replay_bundle(archive, kind="native", sampler="grid")
    resolved = tmp_path / "would-be-output"
    link = tmp_path / "link"
    link.symlink_to(resolved, target_is_directory=True)
    result = subprocess.run(
        [sys.executable, "-I", str(archive / "replay.py"), "--output", str(link)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "symbolic link" in result.stderr
    assert link.is_symlink()
    assert not resolved.exists()


def test_publish_preserves_replaced_empty_directory(tmp_path):
    from life_model.replay_launcher import OutputDirectory

    output = tmp_path / "output"
    output.mkdir()
    target = OutputDirectory(output, allow_empty=True)
    output.rename(tmp_path / "original")
    output.mkdir()
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "result.json").write_text("{}")
    with pytest.raises(ValueError, match="output changed"):
        target.publish(staged)
    assert staged.is_dir()
    assert not list(output.iterdir())
