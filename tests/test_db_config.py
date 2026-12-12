"""DuckDB kaynak ayarları (DUCKDB_THREADS / DUCKDB_MEMORY_LIMIT / DUCKDB_TEMP_DIR): bağlantıya gerçekten uygulanıyor,
boşken DuckDB varsayılanı kalıyor ve lock_configuration'dan sonra değiştirilemiyor."""
import duckdb
import pytest

from app import config
from app.db import Database


@pytest.fixture
def db_path(tmp_path):
    p = tmp_path / "kucuk.duckdb"
    con = duckdb.connect(str(p))
    con.execute("CREATE TABLE t AS SELECT 1 AS x")
    con.close()
    return str(p)


def ayar(db: Database, ad: str) -> str:
    return db.query(f"SELECT current_setting('{ad}')")[1][0][0]


def test_settings_are_applied_to_the_connection(db_path, tmp_path):
    tasma = (tmp_path / "duckdb_tmp").as_posix()
    db = Database(db_path, threads=1, memory_limit="256MB", temp_dir=tasma)
    beklenen = duckdb.connect(config={"memory_limit": "256MB"})   # DuckDB'nin aynı değeri gösterişi (244.1 MiB)
    assert ayar(db, "threads") == 1
    assert ayar(db, "memory_limit") == beklenen.execute("SELECT current_setting('memory_limit')").fetchone()[0]
    assert ayar(db, "temp_directory").replace("\\", "/") == tasma
    db.con.close()
    beklenen.close()


def test_empty_settings_keep_duckdb_defaults(db_path):
    db = Database(db_path)
    varsayilan = duckdb.connect()
    for ad in ("threads", "memory_limit"):
        assert ayar(db, ad) == varsayilan.execute(f"SELECT current_setting('{ad}')").fetchone()[0]
    db.con.close()
    varsayilan.close()


def test_settings_cannot_be_changed_after_lock(db_path):
    db = Database(db_path, threads=1)
    with pytest.raises(duckdb.Error):
        db.con.execute("SET threads = 4")
    assert ayar(db, "threads") == 1
    db.con.close()


def test_env_parsing(monkeypatch):
    monkeypatch.setenv("DUCKDB_THREADS", " 2 ")
    monkeypatch.setenv("DUCKDB_MEMORY_LIMIT", "256MB")
    monkeypatch.setenv("DUCKDB_TEMP_DIR", "")
    assert config._int_env_or_none("DUCKDB_THREADS") == 2
    assert config._env_or_none("DUCKDB_MEMORY_LIMIT") == "256MB"
    assert config._env_or_none("DUCKDB_TEMP_DIR") is None
    monkeypatch.delenv("DUCKDB_THREADS")
    assert config._int_env_or_none("DUCKDB_THREADS") is None
