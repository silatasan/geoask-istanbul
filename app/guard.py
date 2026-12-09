"""
LLM'in ürettiği SQL'i çalıştırmadan önce doğrular.

Katmanlı güvenlik:
  1. Bu modül: sadece tek bir SELECT, sadece izinli tablolar, dosya/ağ fonksiyonu yok
  2. db.py: read-only bağlantı + enable_external_access=false + zaman aşımı + satır limiti
"""
import sqlglot
from sqlglot import exp

from .errors import UnsafeSQL

ALLOWED_TABLES = {"ilceler", "mahalleler", "poi", "yerler", "mahalle_karnesi"}
ALLOWED_TABLE_FUNCS = {"range", "generate_series", "unnest"}

FORBIDDEN_FUNCS = {
    "read_csv", "read_csv_auto", "read_parquet", "parquet_scan", "read_json", "read_json_auto",
    "read_json_objects", "read_ndjson", "read_ndjson_auto", "read_text", "read_blob", "read_xlsx",
    "st_read", "st_read_meta", "st_readosm", "st_readshp", "st_read_shp", "glob", "sniff_csv",
    "query", "query_table", "getenv", "current_setting", "duckdb_secrets", "duckdb_settings",
}

_FORBIDDEN_NODE_NAMES = [
    "Insert", "Update", "Delete", "Create", "Drop", "Alter", "AlterTable", "Command", "Copy",
    "Pragma", "Set", "Attach", "Detach", "Use", "Merge", "TruncateTable", "Install", "Load",
    "Transaction", "Commit", "Rollback", "LoadData", "Export",
]
FORBIDDEN_NODES = tuple(getattr(exp, n) for n in _FORBIDDEN_NODE_NAMES if hasattr(exp, n))
QUERY_ROOTS = tuple(
    getattr(exp, n) for n in ("Query", "Select", "Union", "Intersect", "Except", "SetOperation")
    if hasattr(exp, n)
)


def _func_name(node: exp.Expression) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name).lower()
    try:
        return node.sql_name().lower()
    except Exception:
        return type(node).__name__.lower()


def validate(sql: str) -> str:
    if not sql or not sql.strip():
        raise UnsafeSQL("Boş SQL.")
    sql = sql.strip().rstrip(";").strip()

    try:
        statements = [s for s in sqlglot.parse(sql, read="duckdb") if s is not None]
    except sqlglot.errors.ParseError as e:
        raise UnsafeSQL(f"SQL ayrıştırılamadı: {e}") from e

    if len(statements) != 1:
        raise UnsafeSQL("Tam olarak tek bir SELECT ifadesi olmalı.")
    tree = statements[0]

    if not isinstance(tree, QUERY_ROOTS):
        raise UnsafeSQL("Sadece SELECT sorgularına izin veriliyor.")

    if FORBIDDEN_NODES and any(True for _ in tree.find_all(*FORBIDDEN_NODES)):
        raise UnsafeSQL("Veri değiştiren veya sistem komutu içeren ifadelere izin verilmiyor.")

    for fn in tree.find_all(exp.Func):
        if _func_name(fn) in FORBIDDEN_FUNCS:
            raise UnsafeSQL(f"İzin verilmeyen fonksiyon: {_func_name(fn)}")

    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    for table in tree.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            fname = _func_name(table.this) if isinstance(table.this, exp.Expression) else ""
            if fname not in ALLOWED_TABLE_FUNCS:
                raise UnsafeSQL(f"İzin verilmeyen tablo fonksiyonu: {fname or table.sql()}")
            continue
        if table.args.get("db") or table.args.get("catalog"):
            raise UnsafeSQL(f"Şema/katalog belirtilen tablolara izin verilmiyor: {table.sql()}")
        name = table.name.lower()
        if name not in ALLOWED_TABLES and name not in cte_names:
            raise UnsafeSQL(
                f"Bilinmeyen tablo: {table.name}. Kullanılabilir tablolar: {', '.join(sorted(ALLOWED_TABLES))}"
            )

    return sql
