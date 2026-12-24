from src.config import Settings


def test_listens_on_this_computer_only_by_default(monkeypatch):
    monkeypatch.delenv("HOST", raising=False)
    assert Settings(_env_file=None).HOST == "127.0.0.1"
    monkeypatch.setenv("HOST", "0.0.0.0")
    assert Settings(_env_file=None).HOST == "0.0.0.0"
