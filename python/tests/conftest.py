import pytest


@pytest.fixture
def w(monkeypatch):
    from world import patched
    return patched(monkeypatch)
