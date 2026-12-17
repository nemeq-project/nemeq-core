"""Фикстуры для тестов Hisabu."""

from __future__ import annotations

import pytest

from tests.hisabu.helpers import Clock


@pytest.fixture
def clock() -> Clock:
    return Clock()
