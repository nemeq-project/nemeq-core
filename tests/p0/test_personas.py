"""Tests for Awilu persona definitions (core #93)."""

from __future__ import annotations

import pytest

from massaru.personas import (
    PERSONAS,
    create_all_epishu_bodies,
    create_epishu_body,
    create_epishu_body_ada,
    create_epishu_body_lira,
    create_epishu_body_octavia,
    update_status,
    update_status_ada,
    update_status_lira,
    update_status_octavia,
)


class TestPersonas:
    """Personas module correctness."""

    def test_three_personas(self):
        assert len(PERSONAS) == 3
        names = [p[0] for p in PERSONAS]
        assert names == ["octavia", "lira", "ada"]

    def test_kind_awilu(self):
        for _name, frag in PERSONAS:
            body = create_epishu_body(_name, frag)
            assert body["spec"]["kind"] == "awilu"

    def test_read_only_true(self):
        for _name, frag in PERSONAS:
            body = create_epishu_body(_name, frag)
            assert body["spec"]["readOnly"] is True

    def test_has_model(self):
        """Each persona has a model field in spec."""
        for _name, frag in PERSONAS:
            body = create_epishu_body(_name, frag)
            assert "model" in body["spec"]

    def test_octavia_model(self):
        body = create_epishu_body_octavia()
        assert body["spec"]["model"] == "octavia-v1"

    def test_lira_model(self):
        body = create_epishu_body_lira()
        assert body["spec"]["model"] == "lira-v1"

    def test_ada_model(self):
        body = create_epishu_body_ada()
        assert body["spec"]["model"] == "ada-v1"

    def test_all_bodies(self):
        bodies = create_all_epishu_bodies()
        assert len(bodies) == 3
        names = [b["name"] for b in bodies]
        assert names == ["octavia", "lira", "ada"]

    def test_update_status_ready(self):
        """Status update sets phase=Ready."""
        for name in ["octavia", "lira", "ada"]:
            body = update_status(name)
            assert body["status"]["phase"] == "Ready"

    def test_update_status_octavia(self):
        body = update_status_octavia()
        assert body["status"]["phase"] == "Ready"
        assert body["status"]["model"] == "octavia-v1"

    def test_update_status_lira(self):
        body = update_status_lira()
        assert body["status"]["phase"] == "Ready"
        assert body["status"]["model"] == "lira-v1"

    def test_update_status_ada(self):
        body = update_status_ada()
        assert body["status"]["phase"] == "Ready"
        assert body["status"]["model"] == "ada-v1"

    def test_quotas_empty(self):
        for _name, frag in PERSONAS:
            body = create_epishu_body(_name, frag)
            assert body["spec"]["quotas"] == {}

    def test_package_revision_one(self):
        for _name, frag in PERSONAS:
            body = create_epishu_body(_name, frag)
            assert body["spec"]["packageRevision"] == 1

    def test_body_has_name(self):
        for _name, frag in PERSONAS:
            body = create_epishu_body(_name, frag)
            assert body["name"] == _name
