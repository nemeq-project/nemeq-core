from browserd.subur_child import _check_netns


def test_netns_env_unset_is_noop(monkeypatch):
    monkeypatch.delenv("BROWSERD_NETNS", raising=False)
    _check_netns()
