from agents.capd import save_state_atomic


def test_capd_state_group_readable(tmp_path):
    path = tmp_path / "capd_state.json"
    save_state_atomic(path, {"grants": {"mudu": ["llm.call"]}})
    assert path.stat().st_mode & 0o777 == 0o640


def test_capd_state_mode_set_before_publish(tmp_path, monkeypatch):
    """Режим 0640 выставляется на временном файле до os.replace (читатель не видит 0600)."""
    import os as _os
    from agents import capd

    path = tmp_path / "capd_state.json"
    real_replace = _os.replace
    seen = {}

    def spy_replace(src, dst):
        seen["mode"] = _os.stat(src).st_mode & 0o777
        return real_replace(src, dst)

    monkeypatch.setattr(capd.os, "replace", spy_replace)
    capd.save_state_atomic(path, {"grants": {}})
    assert seen["mode"] == 0o640
    assert path.stat().st_mode & 0o777 == 0o640


def test_capd_status_readable_for_subur_handler(tmp_path):
    """handler capd (агент subur-capd, не в группе nemeq) читает capd_status.json → 0644."""
    from agents.capd import _write_status
    _write_status(tmp_path, "running")
    p = tmp_path / "capd_status.json"
    assert p.stat().st_mode & 0o777 == 0o644
    # state остаётся 0640
    from agents.capd import save_state_atomic
    save_state_atomic(tmp_path / "capd_state.json", {"grants": {}})
    assert (tmp_path / "capd_state.json").stat().st_mode & 0o777 == 0o640
