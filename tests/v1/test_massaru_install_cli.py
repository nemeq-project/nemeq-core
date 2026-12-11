"""massaru install zi su: digest-pinned образы, 409 duplicate, 422 mismatch (#105)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from massaru.images import image_digest

ROOT = Path(__file__).resolve().parents[2]


def _image(root: Path, kind: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    image = root / kind
    image.mkdir()
    (image / "body.toml").write_text(f"kind={kind}\n", encoding="utf-8")
    (image / "manifest.json").write_text(json.dumps({
        "kind": kind, "name": kind, "version": "1", "digest": image_digest(image),
    }), encoding="utf-8")
    return image


def _run_argv(home: Path, argv: list[str]) -> tuple[int, dict]:
    env = dict(os.environ, NEMEQ_HOME=str(home))
    proc = subprocess.run([sys.executable, "-m", "massaru", *argv],
                          cwd=ROOT, env=env, capture_output=True, text=True)
    out = [line for line in proc.stdout.splitlines() if line.strip()]
    return proc.returncode, json.loads(out[-1]) if out else {}


def _run(home: Path, zi: Path, su: Path) -> tuple[int, dict]:
    return _run_argv(home, ["install", str(zi), str(su)])


def test_install_writes_digests_and_rejects_duplicate(tmp_path: Path) -> None:
    images = tmp_path / "images"
    zi, su = _image(images, "zi"), _image(images, "su")
    home = tmp_path / "home"
    code, payload = _run(home, zi, su)
    assert code == 0, payload
    assert payload["status"] == 201
    manifest = json.loads((home / "lib" / "INSTALL.json").read_text())
    assert manifest["images"] == {
        "zi": image_digest(zi), "su": image_digest(su)}
    code, listing = _run_argv(home, ["list"])
    assert code == 0 and listing["images"] == manifest["images"]
    assert listing["layout_version"] == 6
    code, payload = _run(home, zi, su)
    assert code == 0
    assert payload["status"] == 409 and "already installed" in payload["error"]


def test_install_digest_mismatch_422(tmp_path: Path) -> None:
    images = tmp_path / "images"
    zi, su = _image(images, "zi"), _image(images, "su")
    (zi / "body.toml").write_text("tampered\n", encoding="utf-8")
    code, payload = _run(tmp_path / "home", zi, su)
    assert code == 2
    assert payload["status"] == 422
