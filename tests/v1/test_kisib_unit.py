"""kisib systemd-юнит: генератор и обязательные директивы."""

from __future__ import annotations

import pytest

from massaru.kisib_unit import KisibUnitError, render_kisib_unit


def test_unit_contains_service_and_paths(tmp_path):
    unit = render_kisib_unit(
        service_user="nemeq-proto",
        epishu_root=tmp_path / "epishu",
        keys_root=tmp_path / "keys",
        sock_path=tmp_path / "run" / "kisib.sock",
        uid_map="0:root,999:nemeq",
        python="/usr/bin/python3",
    )
    assert "ExecStart=/usr/bin/python3 -m massaru.kisib_server" in unit
    assert f"NEMEQ_KISIB_EPISHU_ROOT={tmp_path / 'epishu'}" in unit
    assert "NoNewPrivileges=true" in unit
    assert "ProtectSystem=strict" in unit
    assert "WantedBy=multi-user.target" in unit
    for spec in ("%h", "%u", "%U", "%s", "%S", "%t"):
        assert spec not in unit


def test_unit_rejects_specifier(tmp_path, monkeypatch):
    # подкладываем specifier через python-путь
    with pytest.raises(KisibUnitError):
        render_kisib_unit(
            service_user="u",
            epishu_root=tmp_path / "e",
            keys_root=tmp_path / "k",
            python="/usr/bin/%h/python",
        )
