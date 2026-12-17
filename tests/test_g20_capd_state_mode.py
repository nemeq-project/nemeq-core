from agents.capd import save_state_atomic


def test_capd_state_group_readable(tmp_path):
    path = tmp_path / "capd_state.json"
    save_state_atomic(path, {"grants": {"mudu": ["llm.call"]}})
    assert path.stat().st_mode & 0o777 == 0o640
