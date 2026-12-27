"""G20 #376: Aura digest + nqctl init resources."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from apiserver.resources import validate_spec
from nqctl.awilu import run_cli_awilu
from nqctl.init import build_init_manifests, run_init


class FakeClient:
    def __init__(self):
        self.created = []
        self.objects = {}
    def create(self, plural, body):
        self.created.append((plural, body))
        self.objects[(plural, body["metadata"]["name"])] = body
        return body
    def get(self, plural, name):
        return self.objects[(plural, name)]
    def list(self, plural, limit=None, continue_token=None):
        return {"items": [v for (p, _), v in self.objects.items() if p == plural],
                "metadata": {}}


def test_nqctl_awilu_digest(tmp_path):
    pkg = tmp_path / "aura"
    pkg.mkdir()
    (pkg / "prompt.md").write_text("persona")
    (pkg / "manifest.json").write_text(json.dumps({
        "schema_version": "1", "id": "aura", "prompt": "prompt.md",
        "tools": [], "limits": {"context": 131072, "output": 8192},
    }))
    code, out = run_cli_awilu(awilu_action="digest", package_path=str(pkg))
    assert code == 0 and out["id"] == "aura"
    assert out["digest"].startswith("sha256:")


def test_resources_installation_and_kalam(tmp_path):
    inst = validate_spec("Installation", {
        "kalam_id": "0a7e7f6b-1c2d-4e3f-9a10-1234567890ab",
        "installation_id": "1a7e7f6b-1c2d-4e3f-9a10-1234567890ab",
        "profile": "minimal", "state_dir": str(tmp_path / "state"),
        "run_dir": str(tmp_path / "run"),
    })
    assert inst["epoch"] == 1
    kalam = validate_spec("Kalam", {
        "name": "nemeq-main", "llm_endpoint": "127.0.0.1:8455",
        "token_ref": "secrets/ui.env:NEMEQ_KALAM_TOKEN",
    })
    assert kalam["name"] == "nemeq-main"


def test_nqctl_init_creates_installation_and_kalam(tmp_path):
    conf = tmp_path / "etc"
    conf.mkdir()
    (conf / "kalam.toml").write_text(
        'name="nemeq-main"\nkalam_id="0a7e7f6b-1c2d-4e3f-9a10-1234567890ab"\n'
        'installation_id="1a7e7f6b-1c2d-4e3f-9a10-1234567890ab"\n'
        'profile="minimal"\n'
        f'data_dir="{tmp_path / "state"}"\nrun_dir="{tmp_path / "run"}"\n')
    (conf / "kalam_llm.toml").write_text('endpoint="127.0.0.1:8455"\n')
    (conf / "secrets").mkdir()
    (conf / "secrets" / "ui.env").write_text("AUTH_SECRET=x\nNEMEQ_KALAM_TOKEN=tok\n")
    inst, kal = build_init_manifests(conf)
    assert inst["kind"] == "Installation" and kal["kind"] == "Kalam"
    fake = FakeClient()
    code, out = run_init(conf, fake)
    assert code == 0 and out["installation"]["metadata"]["name"] == "nemeq-main"
    assert {p for p, _ in fake.created} == {"installations", "kalams"}


def _write_conf(tmp_path):
    conf = tmp_path / "etc"
    conf.mkdir()
    (conf / "kalam.toml").write_text(
        'name="nemeq-main"\nkalam_id="0a7e7f6b-1c2d-4e3f-9a10-1234567890ab"\n'
        'installation_id="1a7e7f6b-1c2d-4e3f-9a10-1234567890ab"\n'
        'profile="minimal"\n'
        f'data_dir="{tmp_path / "state"}"\nrun_dir="{tmp_path / "run"}"\n')
    (conf / "kalam_llm.toml").write_text('endpoint="127.0.0.1:8455"\n')
    return conf


def test_init_requires_kalam_token_in_ui_env(tmp_path):
    """token_ref на NEMEQ_KALAM_TOKEN: без ключа в secrets/ui.env init падает (не маскирует)."""
    from nqctl.init import run_init
    conf = _write_conf(tmp_path)
    (conf / "secrets").mkdir()
    (conf / "secrets" / "ui.env").write_text("AUTH_SECRET=x\n")
    code, out = run_init(conf, FakeClient())
    assert code == 1 and out["title"] == "InvalidConfig"
    assert "NEMEQ_KALAM_TOKEN" in out["detail"]


def test_init_409_with_different_spec_is_conflict(tmp_path):
    """409 не маскирует drift: существующий ресурс с другим spec — InitConflict."""
    from nqctl.init import run_init
    conf = _write_conf(tmp_path)
    (conf / "secrets").mkdir()
    (conf / "secrets" / "ui.env").write_text("NEMEQ_KALAM_TOKEN=tok\n")

    class ConflictClient(FakeClient):
        def create(self, plural, body):
            from nqctl.client import ApiError
            self.objects[(plural, body["metadata"]["name"])] = {
                **body, "spec": {**body["spec"], "profile": "managed"}}
            raise ApiError(409, "conflict")

    code, out = run_init(conf, ConflictClient())
    assert code == 1 and out["title"] == "InitConflict"
    assert "different spec" in out["detail"]


def test_init_409_with_same_spec_is_ok(tmp_path):
    from nqctl.init import run_init
    conf = _write_conf(tmp_path)
    (conf / "secrets").mkdir()
    (conf / "secrets" / "ui.env").write_text("NEMEQ_KALAM_TOKEN=tok\n")

    class ConflictClient(FakeClient):
        def create(self, plural, body):
            from nqctl.client import ApiError
            self.objects[(plural, body["metadata"]["name"])] = body
            raise ApiError(409, "conflict")

    code, out = run_init(conf, ConflictClient())
    assert code == 0 and out["installation"]["metadata"]["name"] == "nemeq-main"


def test_init_requires_state_and_run_dirs(tmp_path, monkeypatch):
    """Пути ОС не хардкодятся: state_dir/run_dir из kalam.toml или env, иначе отказ."""
    import pytest
    from nqctl.init import build_init_manifests
    conf = tmp_path / "etc"
    conf.mkdir()
    (conf / "kalam.toml").write_text(
        'name="nemeq-main"\nkalam_id="a"\ninstallation_id="b"\nprofile="minimal"\n')
    (conf / "kalam_llm.toml").write_text('endpoint="127.0.0.1:8455"\n')
    (conf / "secrets").mkdir()
    (conf / "secrets" / "ui.env").write_text("NEMEQ_KALAM_TOKEN=tok\n")
    monkeypatch.delenv("NEMEQ_STATE_ROOT", raising=False)
    monkeypatch.delenv("NEMEQ_RUN_DIR", raising=False)
    with pytest.raises(ValueError, match="state_dir required"):
        build_init_manifests(conf)
    monkeypatch.setenv("NEMEQ_STATE_ROOT", str(tmp_path / "state"))
    with pytest.raises(ValueError, match="run_dir required"):
        build_init_manifests(conf)
    monkeypatch.setenv("NEMEQ_RUN_DIR", str(tmp_path / "run"))
    inst, _ = build_init_manifests(conf)
    assert inst["spec"]["state_dir"].endswith("/state")
    assert inst["spec"]["run_dir"].endswith("/run")


def test_cli_init_requires_config_dir_or_env(monkeypatch, capsys):
    """nqctl init без --config-dir и NEMEQ_CONFIG_DIR → InvalidConfig (без ОС-дефолта)."""
    from nqctl import cli
    monkeypatch.delenv("NEMEQ_CONFIG_DIR", raising=False)
    code = cli.main(["init"])
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and out["title"] == "InvalidConfig"
    assert "NEMEQ_CONFIG_DIR" in out["detail"]
