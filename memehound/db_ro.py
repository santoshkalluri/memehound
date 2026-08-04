"""Read-only SQLite helper for inspecting project databases."""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sqlite3
from pathlib import Path

SAFE_PRAGMAS = {
    "database_list",
    "foreign_key_list",
    "index_info",
    "index_list",
    "index_xinfo",
    "table_info",
    "table_list",
}


def discover_databases(root: str | os.PathLike = ".") -> list[Path]:
    base = Path(root)
    if base.is_file():
        return [base] if base.suffix == ".db" else []
    out = []
    for path in base.rglob("*.db"):
        parts = set(path.parts)
        if "__pycache__" in parts or ".git" in parts:
            continue
        out.append(path)
    return sorted(out, key=lambda p: str(p))


def _strip_leading_comments(sql: str) -> str:
    s = sql.lstrip()
    while True:
        if s.startswith("--"):
            nl = s.find("\n")
            if nl < 0:
                return ""
            s = s[nl + 1 :].lstrip()
            continue
        if s.startswith("/*"):
            end = s.find("*/")
            if end < 0:
                return ""
            s = s[end + 2 :].lstrip()
            continue
        return s


def _has_extra_statement(sql: str) -> bool:
    in_single = False
    in_double = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < len(sql) else ""
        if in_single:
            if ch == "'" and nxt == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
        elif in_double:
            if ch == '"' and nxt == '"':
                i += 2
                continue
            if ch == '"':
                in_double = False
        else:
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch == ";":
                return bool(sql[i + 1 :].strip())
        i += 1
    return False


def _first_word(sql: str) -> str:
    sql = _strip_leading_comments(sql)
    word = []
    for ch in sql:
        if ch.isalpha() or ch == "_":
            word.append(ch.lower())
        else:
            break
    return "".join(word)


def _pragma_name(sql: str) -> str:
    rest = _strip_leading_comments(sql)[len("pragma") :].strip()
    name = []
    for ch in rest:
        if ch.isalnum() or ch == "_":
            name.append(ch.lower())
        else:
            break
    return "".join(name)


def is_readonly_sql(sql: str) -> tuple[bool, str]:
    text = sql.strip()
    if not text:
        return False, "empty SQL"
    if _has_extra_statement(text):
        return False, "multiple SQL statements are not allowed"
    word = _first_word(text)
    if word in {"select", "with"}:
        return True, "read query"
    if word == "pragma":
        name = _pragma_name(text)
        if name in SAFE_PRAGMAS and "=" not in text:
            return True, "safe schema pragma"
        return False, f"unsafe pragma: {name or '?'}"
    return False, f"refusing non-read SQL starting with {word or '?'}"


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _open_readonly(path: str | os.PathLike) -> sqlite3.Connection:
    p = Path(path).resolve()
    uri = "file:" + str(p) + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5.0)
    con.execute("pragma query_only = on")
    con.set_authorizer(_authorizer)
    return con


def _authorizer(action, arg1, arg2, dbname, source):
    allowed = {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
    }
    if action in allowed:
        if action == sqlite3.SQLITE_FUNCTION and str(arg2 or arg1 or "").lower() == "load_extension":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA:
        return sqlite3.SQLITE_OK if str(arg1 or "").lower() in SAFE_PRAGMAS else sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_DENY


def inspect_schema(path: str | os.PathLike) -> dict:
    con = _open_readonly(path)
    try:
        rows = con.execute(
            """
            select name, type
            from sqlite_schema
            where type in ('table', 'view') and name not like 'sqlite_%'
            order by type, name
            """
        ).fetchall()
        tables = []
        for name, kind in rows:
            columns = [
                {
                    "cid": int(r[0]),
                    "name": str(r[1]),
                    "type": str(r[2] or ""),
                    "notnull": bool(r[3]),
                    "default": r[4],
                    "pk": bool(r[5]),
                }
                for r in con.execute(f"pragma table_info({_quote_ident(str(name))})").fetchall()
            ]
            row_count = None
            if kind == "table":
                try:
                    row_count = int(con.execute(f"select count(*) from {_quote_ident(str(name))}").fetchone()[0])
                except sqlite3.Error:
                    row_count = None
            tables.append({"name": str(name), "type": str(kind), "row_count": row_count, "columns": columns})
        return {"path": str(path), "tables": tables}
    finally:
        con.close()


def execute_read_query(path: str | os.PathLike, sql: str, *, max_rows: int = 200) -> dict:
    ok, reason = is_readonly_sql(sql)
    if not ok:
        raise ValueError(f"refusing query: {reason}")
    con = _open_readonly(path)
    try:
        cur = con.execute(sql)
        columns = [d[0] for d in (cur.description or [])]
        rows = [list(row) for row in cur.fetchmany(max(1, int(max_rows)))]
        return {"path": str(path), "columns": columns, "rows": rows, "max_rows": int(max_rows)}
    finally:
        con.close()


def _print_table(columns: list[str], rows: list[list]) -> None:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter="\t", lineterminator="\n")
    writer.writerow(columns)
    writer.writerows(rows)
    print(buf.getvalue(), end="")


def _cmd_list(args) -> int:
    rows = []
    for path in discover_databases(args.root):
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        rows.append([str(path), size])
    if args.json:
        print(json.dumps([{"path": r[0], "bytes": r[1]} for r in rows], indent=2))
    else:
        _print_table(["path", "bytes"], rows)
    return 0


def _cmd_schema(args) -> int:
    schema = inspect_schema(args.db)
    if args.json:
        print(json.dumps(schema, indent=2, sort_keys=True))
        return 0
    rows = []
    for table in schema["tables"]:
        cols = ", ".join(f"{c['name']} {c['type']}".strip() for c in table["columns"])
        rows.append([table["name"], table["type"], table["row_count"], cols])
    _print_table(["name", "type", "rows", "columns"], rows)
    return 0


def _cmd_query(args) -> int:
    result = execute_read_query(args.db, args.sql, max_rows=args.max_rows)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        _print_table(result["columns"], result["rows"])
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="read-only SQLite helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="list .db files under a root")
    p_list.add_argument("root", nargs="?", default=".")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=_cmd_list)

    p_schema = sub.add_parser("schema", help="show tables and columns")
    p_schema.add_argument("db")
    p_schema.add_argument("--json", action="store_true")
    p_schema.set_defaults(func=_cmd_schema)

    p_query = sub.add_parser("query", help="run one read-only query")
    p_query.add_argument("db")
    p_query.add_argument("sql")
    p_query.add_argument("--max-rows", type=int, default=200)
    p_query.add_argument("--json", action="store_true")
    p_query.set_defaults(func=_cmd_query)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: {exc}", file=os.sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
