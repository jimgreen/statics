"""Publish ordinary SQLite table definitions for RTDB's native reader."""

import hashlib
import json
import math
import re


METADATA_TABLES = ("rtdb_schema_database", "rtdb_schema_tables", "rtdb_schema_columns")
_IDENTIFIER = re.compile(r"[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff]*")


def _data_type(declaration):
    declaration = declaration.upper()
    if "INT" in declaration:
        return "int"
    if any(part in declaration for part in ("CHAR", "CLOB", "TEXT")):
        return "str"
    if declaration in ("BOOL", "BOOLEAN"):
        return "bool"
    if not declaration or "BLOB" in declaration:
        return "blob"
    return "float"


def _literal_default(sql, kind):
    if sql is None:
        return None
    if kind == "str" and re.fullmatch(r"'(?:[^']|'')*'", sql):
        return sql[1:-1].replace("''", "'")
    if kind in ("int", "bool") and re.fullmatch(r"[+-]?\d{1,19}", sql):
        value = int(sql)
        if kind == "bool":
            return bool(value) if value in (0, 1) else None
        return value if -(2**63) <= value < 2**63 else None
    if kind == "float" and re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", sql):
        value = float(sql)
        return value if math.isfinite(value) else None
    return None


def _table_definition(conn, table):
    physical = conn.execute(
        'SELECT name, type, dflt_value, pk FROM pragma_table_info(?) ORDER BY cid', (table,)
    ).fetchall()
    if (not _IDENTIFIER.fullmatch(table) or not any(row[3] for row in physical)
            or any(not _IDENTIFIER.fullmatch(row[0]) for row in physical)):
        return None

    columns = []
    for name, declaration, default, key_position in physical:
        kind = _data_type(declaration)
        column = dict(eng_name=name, chn_name=name, data_type=kind, primary_key=bool(key_position),
                      disp_type=kind, disp_menu="")
        value = _literal_default(default, kind)
        if value is not None:
            column["default_value"] = value
        columns.append(column)
    return dict(head=dict(eng_name=table, chn_name=table), columns=columns)


def sync_rtdb_schema(conn, database_name, tables=None):
    """Reconcile metadata with physical DDL in the caller's transaction.

    By default publish keyed tables usable by RTDB. Explicitly listed tables
    must all be representable, so an invalid application schema fails early.
    """
    if not conn.in_transaction:
        raise RuntimeError("RTDB schema synchronization requires a transaction")
    physical = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    existing = physical.intersection(METADATA_TABLES)
    if existing and (existing != set(METADATA_TABLES) or not conn.execute(
        "SELECT 1 FROM pragma_table_info('rtdb_schema_database') WHERE name='storage_format'"
    ).fetchone() or not conn.execute(
        "SELECT 1 FROM rtdb_schema_database WHERE version=1 AND storage_format='native'"
    ).fetchone()):
        raise ValueError("数据库已包含不兼容的 RTDB 内置结构")

    definitions = {}
    candidates = sorted(physical) if tables is None else tables
    for table in candidates:
        if table.lower().startswith(("sqlite_", "rtdb_schema_")):
            continue
        definition = _table_definition(conn, table)
        if definition is not None:
            definitions[table] = definition
        elif tables is not None:
            raise ValueError(f"RTDB 需要有效的表名、字段名和主键：{table}")

    conn.execute("""CREATE TABLE IF NOT EXISTS rtdb_schema_database (
        version INTEGER PRIMARY KEY CHECK(version=1), eng_name TEXT NOT NULL, chn_name TEXT NOT NULL,
        storage_format TEXT NOT NULL CHECK(storage_format='native')
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS rtdb_schema_tables (
        table_name TEXT PRIMARY KEY, chn_name TEXT NOT NULL, ordinal INTEGER NOT NULL,
        fingerprint TEXT NOT NULL, indexes_json TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS rtdb_schema_columns (
        table_name TEXT NOT NULL REFERENCES rtdb_schema_tables(table_name) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL, eng_name TEXT NOT NULL, chn_name TEXT NOT NULL, data_type TEXT NOT NULL,
        primary_key INTEGER NOT NULL CHECK(primary_key IN (0,1)), disp_type TEXT NOT NULL,
        disp_menu TEXT NOT NULL, has_default INTEGER NOT NULL CHECK(has_default IN (0,1)),
        default_json TEXT, PRIMARY KEY(table_name, ordinal), UNIQUE(table_name, eng_name)
    )""")
    name = re.sub(r"[^A-Za-z0-9_\u4e00-\u9fff]", "_", database_name)
    if not _IDENTIFIER.fullmatch(name):
        name = "db_" + name
    conn.execute("""INSERT INTO rtdb_schema_database VALUES (1, ?, ?, 'native')
        ON CONFLICT(version) DO UPDATE SET eng_name=excluded.eng_name, chn_name=excluded.chn_name
        WHERE eng_name IS NOT excluded.eng_name OR chn_name IS NOT excluded.chn_name
    """, (name, database_name or name))

    previous = {row[0]: tuple(row[1:]) for row in conn.execute(
        "SELECT table_name, ordinal, fingerprint FROM rtdb_schema_tables"
    )}
    for table in previous.keys() - definitions.keys():
        conn.execute("DELETE FROM rtdb_schema_columns WHERE table_name=?", (table,))
        conn.execute("DELETE FROM rtdb_schema_tables WHERE table_name=?", (table,))
    for ordinal, (table, definition) in enumerate(definitions.items()):
        fingerprint = hashlib.sha256(
            json.dumps(definition, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if previous.get(table) == (ordinal, fingerprint):
            continue
        conn.execute("""INSERT INTO rtdb_schema_tables (table_name, chn_name, ordinal, fingerprint)
            VALUES (?, ?, ?, ?) ON CONFLICT(table_name) DO UPDATE SET chn_name=excluded.chn_name,
                ordinal=excluded.ordinal, fingerprint=excluded.fingerprint, indexes_json=NULL
        """, (table, table, ordinal, fingerprint))
        conn.execute("DELETE FROM rtdb_schema_columns WHERE table_name=?", (table,))
        conn.executemany("""INSERT INTO rtdb_schema_columns (
            table_name, ordinal, eng_name, chn_name, data_type, primary_key, disp_type, disp_menu,
            has_default, default_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", [
            (table, index, column["eng_name"], column["chn_name"], column["data_type"], column["primary_key"],
             column["disp_type"], column["disp_menu"], "default_value" in column,
             json.dumps(column["default_value"], ensure_ascii=False) if "default_value" in column else None)
            for index, column in enumerate(definition["columns"])
        ])
