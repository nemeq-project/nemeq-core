"""kisib: envelope-хранилище zikru-su (VAULT_v0.1 §5–§7)."""

from __future__ import annotations

from pathlib import Path

import pytest

from massaru.kisib import KisibError, KisibLocked, KisibTampered, KisibVault


def _vault(tmp_path: Path) -> KisibVault:
    return KisibVault("epi-1", tmp_path / "epishu", tmp_path / "keys")


def test_roundtrip_and_manifest(tmp_path):
    v = _vault(tmp_path)
    v.init()
    out = v.put("note", b"secret payload", aad=b"user")
    assert out["size"] == len(b"secret payload")
    assert v.get("note") == b"secret payload"
    assert v.list() == ["note"]
    m = v.manifest()
    assert m["schema"] == "kisib/v1"
    assert m["entries"]["note"]["sha256"] == out["sha256"]
    # никакого plaintext в vault-каталоге
    for p in (tmp_path / "epishu").rglob("*"):
        if p.is_file():
            assert b"secret payload" not in p.read_bytes()


def test_tampered_blob_rejected(tmp_path):
    v = _vault(tmp_path)
    v.put("n", b"data")
    blob = next((tmp_path / "epishu" / "epi-1" / "zikru-su.vault" / "blobs").iterdir())
    blob.write_bytes(blob.read_bytes()[:-1] + b"\x00")
    with pytest.raises(KisibTampered):
        v.get("n")


def test_tampered_aad_rejected(tmp_path):
    """AAD привязан в манифесте: подмена aad → отказ."""
    import json
    v = _vault(tmp_path)
    v.put("n", b"data", aad=b"one")
    mpath = tmp_path / "epishu" / "epi-1" / "zikru-su.vault" / "manifest.json"
    m = json.loads(mpath.read_text())
    m["entries"]["n"]["aad"] = b"two".hex()
    mpath.write_text(json.dumps(m, sort_keys=True))
    with pytest.raises(KisibTampered):
        v.get("n")


def test_delete_removes_entry_and_blob(tmp_path):
    v = _vault(tmp_path)
    v.put("n", b"data")
    assert v.delete("n") is True
    assert v.list() == []
    with pytest.raises(KisibError):
        v.get("n")
    assert v.delete("n") is False


def test_crypto_shred(tmp_path):
    v = _vault(tmp_path)
    v.put("n", b"data")
    v.shred()
    with pytest.raises(KisibLocked):
        v.get("n")


def test_key_file_permissions(tmp_path):
    v = _vault(tmp_path)
    v.init()
    mode = (tmp_path / "keys" / "kisib" / "epi-1.key").stat().st_mode & 0o777
    assert mode == 0o600
