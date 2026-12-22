import pytest
from postgres_test_database import get_postgres_test_database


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
