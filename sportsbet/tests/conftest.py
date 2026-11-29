import pytest


@pytest.fixture(autouse=True)
def _no_espn(monkeypatch):
    """Tests never reach ESPN: a test that wants scoreboard data patches ``schedule._fetch`` itself."""
    from cfbmodel import schedule

    def offline(params):
        raise OSError("ESPN is not reachable from tests")
    monkeypatch.setattr(schedule, "_fetch", offline)


@pytest.fixture(autouse=True)
def _no_cfbd_key(monkeypatch):
    """Tests never reach CollegeFootballData: without a key a cache miss raises MissingKey.

    A test of the client sets ``CFBD_API_KEY`` itself and patches the network."""
    monkeypatch.delenv("CFBD_API_KEY", raising=False)
    from cfbmodel import prior
    prior.clear_cache()
