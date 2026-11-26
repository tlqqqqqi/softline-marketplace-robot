"""Tests never touch the dev database: only TEST_DATABASE_URL, only a local *_test database."""

import pytest
from conftest import assert_disposable_db, resolve_test_url


@pytest.mark.parametrize("url", [
    "postgresql+asyncpg://u:p@127.0.0.1:5433/mp_x",  # dev database
    "postgresql+asyncpg://u:p@db.example.com:5433/mp_x_test",  # remote
    "postgresql+asyncpg://u:p@127.0.0.1:5432/mp_x_test",  # other server
    None,
])
def test_guard_refuses(url):
    with pytest.raises(RuntimeError):
        assert_disposable_db(url)


def test_guard_accepts_local_test_db():
    assert_disposable_db("postgresql+asyncpg://u:p@localhost:5433/mp_x_test")


def test_no_fallback_to_database_url():
    assert resolve_test_url({"DATABASE_URL": "postgresql+asyncpg://u:p@127.0.0.1:5433/dev"}, {}) is None
    url = "postgresql+asyncpg://u:p@127.0.0.1:5433/t_test"
    assert resolve_test_url({}, {"TEST_DATABASE_URL": url}) == url
