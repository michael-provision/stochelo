import pytest
from postgres_test_database import (
    POSTGRES_TEST_DATABASE,
    get_postgres_test_database,
    get_postgres_test_settings,
)


@pytest.mark.parametrize("name", ["postgres", "app_primary", "template1", "my_stochelo"])
def test_refuses_a_database_that_may_hold_other_data(monkeypatch, name):
    monkeypatch.setenv("PGDATABASE", name)
    with pytest.raises(RuntimeError, match="these tests drop tables"):
        get_postgres_test_database()


@pytest.mark.parametrize(
    ("configured", "expected"),
    [(None, "stochelo_test"), ("", "stochelo_test"), ("stochelo_pr1", "stochelo_pr1")],
)
def test_uses_a_database_of_its_own(monkeypatch, configured, expected):
    if configured is None:
        monkeypatch.delenv("PGDATABASE", raising=False)
    else:
        monkeypatch.setenv("PGDATABASE", configured)
    assert get_postgres_test_database() == expected


def test_aliases_use_the_configured_postgres_server(monkeypatch):
    monkeypatch.setenv("PGHOST", "/tmp/postgresql")
    monkeypatch.setenv("PGPORT", "55432")
    default = get_postgres_test_settings()
    unified = get_postgres_test_settings("stochelo.backends.postgresql")
    assert default == {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": "/tmp/postgresql",
        "PORT": "55432",
    }
    assert unified == {**default, "ENGINE": "stochelo.backends.postgresql"}


def test_default_postgres_server(monkeypatch):
    monkeypatch.delenv("PGHOST", raising=False)
    monkeypatch.delenv("PGPORT", raising=False)
    settings = get_postgres_test_settings()
    assert settings["HOST"] == "localhost"
    assert settings["PORT"] == "5432"
