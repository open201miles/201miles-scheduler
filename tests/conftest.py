import pytest


@pytest.fixture(autouse=True)
def _countdowns_stay_out_of_home(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("COUNTDOWN_DIR", str(tmp_path_factory.mktemp("countdowns")))
    monkeypatch.delenv("COUNTDOWN_ID", raising=False)
