import logging
import os
import sys
import time
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from getpass import getpass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence

import psycopg
import yaml
from psycopg import errors, sql

WHITELIST = {"host", "port", "dbname", "sslmode", "connect_timeout", "application_name"}
LOG_ENV_VAR = "APP_LOG_FILE"
CONFIG_ENV_VAR = "APP_CONFIG_PATH"
MAX_DISPLAY_ROWS = 50


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    data_type: str
    is_identity: bool
    has_default: bool
    is_nullable: bool


@dataclass(frozen=True)
class ForeignKeyInfo:
    constraint_name: str
    column_name: str
    ref_table: str
    ref_column: str


@dataclass
class TableInfo:
    name: str
    columns: List[ColumnInfo] = field(default_factory=list)
    pk_columns: List[str] = field(default_factory=list)
    foreign_keys: List[ForeignKeyInfo] = field(default_factory=list)

    def column_map(self) -> Dict[str, ColumnInfo]:
        return {column.name: column for column in self.columns}


@dataclass(frozen=True)
class RelationInfo:
    parent_table: str
    parent_column: str
    child_table: str
    child_column: str
    constraint_name: str


class MaxLevelFilter(logging.Filter):
    def __init__(self, exclusive_max: int):
        super().__init__()
        self.exclusive_max = exclusive_max

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno < self.exclusive_max


def setup_logging() -> logging.Logger:
    logger = logging.getLogger("db_app")
    logger.handlers.clear()
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    logging.Formatter.converter = time.gmtime
    datefmt = "%Y-%m-%dT%H:%M:%S"
    console_fmt = "%(asctime)s.%(msecs)03dZ %(levelname)s %(message)s"
    file_fmt = "%(asctime)s.%(msecs)03dZ %(levelname)s %(name)s %(message)s"

    console_formatter = logging.Formatter(console_fmt, datefmt=datefmt)
    file_formatter = logging.Formatter(file_fmt, datefmt=datefmt)

    stdout_handler = logging.StreamHandler(stream=sys.stdout)
    stdout_handler.setLevel(logging.INFO)
    stdout_handler.addFilter(MaxLevelFilter(logging.WARNING))
    stdout_handler.setFormatter(console_formatter)
    logger.addHandler(stdout_handler)

    stderr_handler = logging.StreamHandler(stream=sys.stderr)
    stderr_handler.setLevel(logging.WARNING)
    stderr_handler.setFormatter(console_formatter)
    logger.addHandler(stderr_handler)

    log_file = os.getenv(LOG_ENV_VAR, "").strip()
    if log_file:
        try:
            path = Path(log_file)
            if path.is_dir():
                path = path / "db_app.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.FileHandler(path, encoding="utf-8")
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(file_formatter)
            logger.addHandler(file_handler)
        except Exception as exc:
            logger.warning("File logging disabled: %s", exc)

    return logger


def load_config(cfg_path: str | Path) -> Dict[str, Any]:
    path = Path(cfg_path)
    if not path.exists():
        raise FileNotFoundError(f"config file not found: {path}")

    if path.suffix.lower() not in {".yaml", ".yml"}:
        raise ValueError("config must be .yaml/.yml")

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError("config file must contain a key-value mapping")

    config: Dict[str, Any] = {}
    for key, value in data.items():
        if key not in WHITELIST:
            continue
        if key in {"port", "connect_timeout"}:
            config[key] = int(value)
        else:
            config[key] = value
    return config


def log_friendly_error(logger: logging.Logger, user_message: str, exc: Exception) -> None:
    logger.error(user_message)
    logger.debug("DETAIL: %s", str(exc))
    logger.debug("TRACE: %s", traceback.format_exc())


def connection_error_message(exc: Exception) -> str:
    text = str(exc).lower()
    if "password authentication failed" in text:
        return "Connection failed: invalid username or password."
    if "connection refused" in text:
        return "Connection failed: database host refused the connection."
    if "timeout" in text or "timed out" in text:
        return "Connection failed: timeout while reaching the database."
    if "does not exist" in text and "database" in text:
        return "Connection failed: configured database was not found."
    return "Connection failed. Please verify credentials and host."


def query_error_message(exc: Exception) -> str:
    if isinstance(exc, errors.UniqueViolation):
        return "Operation failed: the value must be unique."
    if isinstance(exc, errors.ForeignKeyViolation):
        return "Operation failed: a referenced row was not found."
    if isinstance(exc, errors.NotNullViolation):
        return "Operation failed: a required field is missing."
    if isinstance(exc, errors.CheckViolation):
        return "Operation failed: one of the values breaks a table rule."
    if isinstance(exc, errors.InvalidTextRepresentation):
        return "Operation failed: one of the values has an invalid format."
    return "Query failed. Please check the input data."


def fetch_schema(conn: psycopg.Connection) -> Dict[str, TableInfo]:
    schema: Dict[str, TableInfo] = {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
            ORDER BY table_name;
            """
        )
        for (table_name,) in cur.fetchall():
            schema[table_name] = TableInfo(name=table_name)

        if not schema:
            return schema

        table_names = list(schema)

        cur.execute(
            """
            SELECT table_name, column_name, data_type, is_identity, column_default, is_nullable
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = ANY(%s)
            ORDER BY table_name, ordinal_position;
            """,
            (table_names,),
        )
        for table_name, column_name, data_type, is_identity, column_default, is_nullable in cur.fetchall():
            schema[table_name].columns.append(
                ColumnInfo(
                    name=column_name,
                    data_type=data_type,
                    is_identity=(is_identity == "YES"),
                    has_default=(column_default is not None),
                    is_nullable=(is_nullable == "YES"),
                )
            )

        cur.execute(
            """
            SELECT tc.table_name, kcu.column_name
            FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu
              ON tc.constraint_name = kcu.constraint_name
             AND tc.table_schema = kcu.table_schema
            WHERE tc.table_schema = 'public' AND tc.constraint_type = 'PRIMARY KEY'
            ORDER BY tc.table_name, kcu.ordinal_position;
            """
        )
        for table_name, column_name in cur.fetchall():
            if table_name in schema:
                schema[table_name].pk_columns.append(column_name)

        cur.execute(
            """
            SELECT
                tc.constraint_name,
                tc.table_name,
                kcu.column_name,
                ccu.table_name AS ref_table_name,
                ccu.column_name AS ref_column_name
            FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu
              ON tc.constraint_name = kcu.constraint_name
             AND tc.table_schema = kcu.table_schema
            JOIN information_schema.constraint_column_usage ccu
              ON tc.constraint_name = ccu.constraint_name
             AND tc.table_schema = ccu.table_schema
            WHERE tc.table_schema = 'public' AND tc.constraint_type = 'FOREIGN KEY'
            ORDER BY tc.table_name, tc.constraint_name, kcu.ordinal_position;
            """
        )
        for constraint_name, table_name, column_name, ref_table_name, ref_column_name in cur.fetchall():
            if table_name in schema and ref_table_name in schema:
                schema[table_name].foreign_keys.append(
                    ForeignKeyInfo(
                        constraint_name=constraint_name,
                        column_name=column_name,
                        ref_table=ref_table_name,
                        ref_column=ref_column_name,
                    )
                )

    return schema


def format_table_label(table: TableInfo) -> str:
    pk = ",".join(table.pk_columns) if table.pk_columns else "-"
    foreign_keys = ", ".join(
        f"{fk.column_name}->{fk.ref_table}.{fk.ref_column}" for fk in table.foreign_keys
    ) or "-"
    return f"{table.name} | pk: {pk} | fk: {foreign_keys}"


def format_relation_label(relation: RelationInfo) -> str:
    return (
        f"{relation.parent_table}.{relation.parent_column} -> "
        f"{relation.child_table}.{relation.child_column}"
    )


def choose_number(prompt: str, min_value: int, max_value: int) -> int:
    while True:
        raw = input(prompt).strip()
        if not raw.isdigit():
            print("Enter a number.")
            continue
        value = int(raw)
        if min_value <= value <= max_value:
            return value
        print("Invalid choice.")


def choose_from_list(title: str, options: Sequence[Any], formatter) -> Any:
    if not options:
        raise ValueError(f"No options available for {title}.")
    print(f"\n{title}:")
    for index, option in enumerate(options, 1):
        print(f"{index}. {formatter(option)}")
    selected = choose_number("Choose number: ", 1, len(options))
    return options[selected - 1]


def parse_many_indexes(raw: str, size: int) -> List[int]:
    indexes: List[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part.isdigit():
            raise ValueError
        value = int(part)
        if value < 1 or value > size:
            raise ValueError
        if value not in indexes:
            indexes.append(value)
    return indexes


def choose_many_from_list(title: str, options: Sequence[Any], formatter, allow_empty: bool = False) -> List[Any]:
    if not options:
        return []
    print(f"\n{title}:")
    for index, option in enumerate(options, 1):
        print(f"{index}. {formatter(option)}")
    while True:
        raw = input("Choose numbers (comma separated): ").strip()
        if not raw and allow_empty:
            return []
        try:
            indexes = parse_many_indexes(raw, len(options))
        except ValueError:
            print("Enter valid numbers separated by commas.")
            continue
        if not indexes and not allow_empty:
            print("Choose at least one option.")
            continue
        return [options[index - 1] for index in indexes]


def table_options(schema: Dict[str, TableInfo]) -> List[TableInfo]:
    return [schema[name] for name in sorted(schema)]


def choose_table(schema: Dict[str, TableInfo]) -> TableInfo:
    return choose_from_list("Tables", table_options(schema), format_table_label)


def choose_columns(table: TableInfo, title: str, include_pk: bool = True, allow_empty: bool = False) -> List[ColumnInfo]:
    available = [column for column in table.columns if include_pk or column.name not in table.pk_columns]
    return choose_many_from_list(title, available, lambda column: f"{column.name} ({column.data_type})", allow_empty)


def insertable_columns(table: TableInfo, skip_names: Iterable[str] = ()) -> List[ColumnInfo]:
    skip = set(skip_names)
    return [column for column in table.columns if not column.is_identity and column.name not in skip]


def choose_insert_columns(table: TableInfo, skip_names: Iterable[str] = ()) -> List[ColumnInfo]:
    available = insertable_columns(table, skip_names)
    if not available:
        return []

    required = [column.name for column in available if not column.is_nullable and not column.has_default]

    print(f"\nInsert into {table.name}:")
    for index, column in enumerate(available, 1):
        flags: List[str] = []
        if column.name in required:
            flags.append("required")
        if column.has_default:
            flags.append("default")
        if column.is_nullable:
            flags.append("nullable")
        suffix = f" [{' | '.join(flags)}]" if flags else ""
        print(f"{index}. {column.name} ({column.data_type}){suffix}")

    while True:
        raw = input("Columns to include [Enter for required only, * for all]: ").strip()
        if not raw:
            return [column for column in available if column.name in required]
        if raw == "*":
            return available
        try:
            selected = [available[index - 1] for index in parse_many_indexes(raw, len(available))]
        except ValueError:
            print("Enter valid numbers separated by commas, * or blank.")
            continue
        selected_names = {column.name for column in selected}
        if any(name not in selected_names for name in required):
            print("Selected columns must include all required columns.")
            continue
        return selected


def parse_value(raw: str, data_type: str) -> Any:
    text = raw.strip()
    if text.lower() in {"null", "none"}:
        return None

    data_type = data_type.lower()
    try:
        if data_type in {"smallint", "integer", "bigint"}:
            return int(text)
        if data_type in {"real", "double precision", "numeric", "decimal"}:
            return Decimal(text)
        if data_type == "boolean":
            truth_map = {
                "1": True,
                "true": True,
                "t": True,
                "yes": True,
                "y": True,
                "0": False,
                "false": False,
                "f": False,
                "no": False,
                "n": False,
            }
            if text.lower() not in truth_map:
                raise ValueError("invalid boolean")
            return truth_map[text.lower()]
        if data_type == "date":
            return date.fromisoformat(text)
        if "timestamp" in data_type:
            return datetime.fromisoformat(text)
    except Exception as exc:
        raise ValueError(f"Invalid value for {data_type}: {text}") from exc

    return text


def prompt_value(column: ColumnInfo) -> Any:
    prompt = f"{column.name} ({column.data_type})"
    if column.is_nullable:
        prompt += " [blank/null for NULL]"
    prompt += ": "

    while True:
        raw = input(prompt)
        if raw.strip() == "":
            if column.is_nullable:
                return None
            print("Value required.")
            continue
        try:
            value = parse_value(raw, column.data_type)
        except ValueError as exc:
            print(exc)
            continue
        if value is None and not column.is_nullable:
            print("NULL is not allowed for this column.")
            continue
        return value


def prompt_positive_int(prompt: str, default: int | None = None) -> int:
    while True:
        raw = input(prompt).strip()
        if not raw and default is not None:
            return default
        if raw.isdigit() and int(raw) > 0:
            return int(raw)
        print("Enter a positive integer.")


def collect_row_values(columns: Sequence[ColumnInfo]) -> List[Any]:
    return [prompt_value(column) for column in columns]


def make_insert_query(table_name: str, column_names: Sequence[str], returning: str | None = None) -> sql.SQL:
    if column_names:
        query = (
            sql.SQL("INSERT INTO {} (").format(sql.Identifier(table_name))
            + sql.SQL(", ").join(sql.Identifier(name) for name in column_names)
            + sql.SQL(") VALUES (")
            + sql.SQL(", ").join(sql.Placeholder() for _ in column_names)
            + sql.SQL(")")
        )
    else:
        query = sql.SQL("INSERT INTO {} DEFAULT VALUES").format(sql.Identifier(table_name))

    if returning:
        query += sql.SQL(" RETURNING {}").format(sql.Identifier(returning))
    query += sql.SQL(";")
    return query


def make_select_query(table_name: str, filters: Sequence[tuple[str, Any]]) -> tuple[sql.SQL, tuple[Any, ...]]:
    if not filters:
        return sql.SQL("SELECT * FROM {};").format(sql.Identifier(table_name)), ()

    predicates: List[sql.SQL] = []
    params: List[Any] = []
    for column_name, value in filters:
        if value is None:
            predicates.append(sql.SQL("{} IS NULL").format(sql.Identifier(column_name)))
        else:
            predicates.append(sql.SQL("{} = %s").format(sql.Identifier(column_name)))
            params.append(value)

    query = (
        sql.SQL("SELECT * FROM {} WHERE ").format(sql.Identifier(table_name))
        + sql.SQL(" AND ").join(predicates)
        + sql.SQL(";")
    )
    return query, tuple(params)


def format_cell(value: Any) -> str:
    if value is None:
        return "NULL"
    return str(value)


def print_rows(description, rows: Sequence[Sequence[Any]]) -> None:
    if not rows:
        print("No rows.")
        return

    headers = [item.name for item in description]
    visible_rows = rows[:MAX_DISPLAY_ROWS]
    rendered_rows = [[format_cell(value) for value in row] for row in visible_rows]
    widths = [
        max(len(headers[index]), *(len(row[index]) for row in rendered_rows))
        for index in range(len(headers))
    ]

    print(" | ".join(headers[index].ljust(widths[index]) for index in range(len(headers))))
    print("-+-".join("-" * width for width in widths))
    for row in rendered_rows:
        print(" | ".join(row[index].ljust(widths[index]) for index in range(len(headers))))

    print(f"{len(rows)} row(s).")
    if len(rows) > MAX_DISPLAY_ROWS:
        print(f"Displayed first {MAX_DISPLAY_ROWS} row(s) only.")


def run_select(conn: psycopg.Connection, logger: logging.Logger, query: sql.SQL, params: Sequence[Any], label: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute(query, params)
            rows = cur.fetchall()
            print_rows(cur.description, rows)
        logger.info("OK: %s", label)
    except Exception as exc:
        log_friendly_error(logger, query_error_message(exc), exc)


def run_modify(conn: psycopg.Connection, logger: logging.Logger, query: sql.SQL, params: Sequence[Any], label: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute(query, params)
            affected_rows = cur.rowcount
        conn.commit()
        logger.info("OK: %s (%s row(s) affected)", label, affected_rows)
    except Exception as exc:
        conn.rollback()
        log_friendly_error(logger, query_error_message(exc), exc)


def insert_row(
    cur: psycopg.Cursor,
    table_name: str,
    column_names: Sequence[str],
    values: Sequence[Any],
    returning: str | None = None,
) -> Any:
    query = make_insert_query(table_name, column_names, returning)
    cur.execute(query, values)
    if returning:
        row = cur.fetchone()
        return row[0] if row else None
    return None


def single_pk_column(table: TableInfo) -> ColumnInfo | None:
    if len(table.pk_columns) != 1:
        return None
    return table.column_map().get(table.pk_columns[0])


def available_relations(schema: Dict[str, TableInfo]) -> List[RelationInfo]:
    relations: List[RelationInfo] = []
    for child_name in sorted(schema):
        child = schema[child_name]
        for fk in child.foreign_keys:
            parent = schema.get(fk.ref_table)
            if not parent or len(parent.pk_columns) != 1:
                continue
            if fk.ref_column not in parent.pk_columns:
                continue
            relations.append(
                RelationInfo(
                    parent_table=parent.name,
                    parent_column=fk.ref_column,
                    child_table=child.name,
                    child_column=fk.column_name,
                    constraint_name=fk.constraint_name,
                )
            )
    relations.sort(key=lambda relation: (relation.parent_table, relation.child_table, relation.child_column))
    return relations


def show_schema_overview(schema: Dict[str, TableInfo]) -> None:
    print("\nSchema overview:")
    for table in table_options(schema):
        print(f"- {format_table_label(table)}")
        for column in table.columns:
            flags: List[str] = []
            if column.name in table.pk_columns:
                flags.append("pk")
            if column.is_identity:
                flags.append("identity")
            if column.has_default:
                flags.append("default")
            if column.is_nullable:
                flags.append("nullable")
            for fk in table.foreign_keys:
                if fk.column_name == column.name:
                    flags.append(f"fk->{fk.ref_table}.{fk.ref_column}")
            suffix = f" [{' | '.join(flags)}]" if flags else ""
            print(f"    {column.name} ({column.data_type}){suffix}")


def view_table(conn: psycopg.Connection, logger: logging.Logger, schema: Dict[str, TableInfo]) -> None:
    table = choose_table(schema)
    query = sql.SQL("SELECT * FROM {};").format(sql.Identifier(table.name))
    run_select(conn, logger, query, (), f"select all from {table.name}")


def view_with_one_filter(conn: psycopg.Connection, logger: logging.Logger, schema: Dict[str, TableInfo]) -> None:
    table = choose_table(schema)
    column = choose_from_list(
        f"Filter column for {table.name}",
        table.columns,
        lambda item: f"{item.name} ({item.data_type})",
    )
    value = prompt_value(column)
    query, params = make_select_query(table.name, [(column.name, value)])
    run_select(conn, logger, query, params, f"select from {table.name} by {column.name}")


def view_with_many_filters(conn: psycopg.Connection, logger: logging.Logger, schema: Dict[str, TableInfo]) -> None:
    table = choose_table(schema)
    columns = choose_columns(table, f"Filter columns for {table.name}", include_pk=True)
    values = collect_row_values(columns)
    query, params = make_select_query(
        table.name,
        [(column.name, value) for column, value in zip(columns, values)],
    )
    run_select(conn, logger, query, params, f"select from {table.name} by multiple columns")


def update_one_row(conn: psycopg.Connection, logger: logging.Logger, schema: Dict[str, TableInfo]) -> None:
    table = choose_table(schema)
    pk_column = single_pk_column(table)
    if not pk_column:
        print("This action supports only tables with a single-column primary key.")
        return

    target_columns = choose_columns(table, f"Columns to update in {table.name}", include_pk=False)
    new_values = collect_row_values(target_columns)
    pk_value = prompt_value(pk_column)

    assignments = [sql.SQL("{} = %s").format(sql.Identifier(column.name)) for column in target_columns]
    query = (
        sql.SQL("UPDATE {} SET ").format(sql.Identifier(table.name))
        + sql.SQL(", ").join(assignments)
        + sql.SQL(" WHERE {} = %s;").format(sql.Identifier(pk_column.name))
    )
    run_modify(
        conn,
        logger,
        query,
        tuple(new_values + [pk_value]),
        f"update one row in {table.name}",
    )


def update_many_rows(conn: psycopg.Connection, logger: logging.Logger, schema: Dict[str, TableInfo]) -> None:
    table = choose_table(schema)
    set_column = choose_from_list(
        f"Column to update in {table.name}",
        [column for column in table.columns if column.name not in table.pk_columns],
        lambda item: f"{item.name} ({item.data_type})",
    )
    filter_column = choose_from_list(
        f"Column used in WHERE ... IN (...) for {table.name}",
        table.columns,
        lambda item: f"{item.name} ({item.data_type})",
    )
    set_value = prompt_value(set_column)
    raw_values = input(f"Values for {filter_column.name}, comma separated: ").strip()
    if not raw_values:
        print("At least one filter value is required.")
        return

    parsed_values: List[Any] = []
    for raw_value in raw_values.split(","):
        text = raw_value.strip()
        if not text:
            continue
        try:
            parsed_value = parse_value(text, filter_column.data_type)
        except ValueError as exc:
            print(exc)
            return
        if parsed_value is None:
            print("NULL cannot be used inside IN (...).")
            return
        parsed_values.append(parsed_value)

    if not parsed_values:
        print("At least one valid filter value is required.")
        return

    query = (
        sql.SQL("UPDATE {} SET {} = %s WHERE {} IN (").format(
            sql.Identifier(table.name),
            sql.Identifier(set_column.name),
            sql.Identifier(filter_column.name),
        )
        + sql.SQL(", ").join(sql.Placeholder() for _ in parsed_values)
        + sql.SQL(");")
    )
    run_modify(
        conn,
        logger,
        query,
        tuple([set_value] + parsed_values),
        f"bulk update in {table.name}",
    )


def insert_one_row(conn: psycopg.Connection, logger: logging.Logger, schema: Dict[str, TableInfo]) -> None:
    table = choose_table(schema)
    selected_columns = choose_insert_columns(table)
    values = collect_row_values(selected_columns)
    query = make_insert_query(table.name, [column.name for column in selected_columns])
    run_modify(conn, logger, query, tuple(values), f"insert one row into {table.name}")


def insert_many_rows(conn: psycopg.Connection, logger: logging.Logger, schema: Dict[str, TableInfo]) -> None:
    table = choose_table(schema)
    selected_columns = choose_insert_columns(table)
    row_count = prompt_positive_int("Number of rows to insert: ")

    try:
        with conn.cursor() as cur:
            for index in range(row_count):
                print(f"\nRow #{index + 1}")
                values = collect_row_values(selected_columns)
                insert_row(cur, table.name, [column.name for column in selected_columns], values)
        conn.commit()
        logger.info("OK: inserted %s row(s) into %s", row_count, table.name)
    except Exception as exc:
        conn.rollback()
        log_friendly_error(logger, query_error_message(exc), exc)


def insert_related_rows(conn: psycopg.Connection, logger: logging.Logger, schema: Dict[str, TableInfo]) -> None:
    relations = available_relations(schema)
    if not relations:
        print("No parent-child relations with a single-column parent key were found.")
        return

    relation = choose_from_list("Parent-child relations", relations, format_relation_label)
    parent_table = schema[relation.parent_table]
    child_table = schema[relation.child_table]
    child_count = prompt_positive_int("Number of child rows [default 1]: ", default=1)

    parent_columns = choose_insert_columns(parent_table)
    child_columns = choose_insert_columns(child_table, skip_names={relation.child_column})

    try:
        with conn.cursor() as cur:
            print(f"\nParent row for {parent_table.name}:")
            parent_values = collect_row_values(parent_columns)
            parent_id = insert_row(
                cur,
                parent_table.name,
                [column.name for column in parent_columns],
                parent_values,
                returning=relation.parent_column,
            )

            for index in range(child_count):
                print(f"\nChild row #{index + 1} for {child_table.name}:")
                child_values = collect_row_values(child_columns)
                insert_row(
                    cur,
                    child_table.name,
                    [relation.child_column] + [column.name for column in child_columns],
                    [parent_id] + child_values,
                )
        conn.commit()
        logger.info(
            "OK: inserted 1 row into %s and %s row(s) into %s",
            parent_table.name,
            child_count,
            child_table.name,
        )
    except Exception as exc:
        conn.rollback()
        log_friendly_error(logger, query_error_message(exc), exc)


def menu_loop(conn: psycopg.Connection, logger: logging.Logger, schema: Dict[str, TableInfo]) -> None:
    actions = {
        "1": ("Show schema overview", lambda: show_schema_overview(schema)),
        "2": ("View table without filters", lambda: view_table(conn, logger, schema)),
        "3": ("View table with one filter", lambda: view_with_one_filter(conn, logger, schema)),
        "4": ("View table with multiple filters", lambda: view_with_many_filters(conn, logger, schema)),
        "5": ("Update one row by primary key", lambda: update_one_row(conn, logger, schema)),
        "6": ("Update multiple rows with IN (...)", lambda: update_many_rows(conn, logger, schema)),
        "7": ("Insert one row into one table", lambda: insert_one_row(conn, logger, schema)),
        "8": ("Insert multiple rows into one table", lambda: insert_many_rows(conn, logger, schema)),
        "9": ("Insert parent row and child rows by FK", lambda: insert_related_rows(conn, logger, schema)),
        "0": ("Exit", None),
    }

    while True:
        print("\nMenu:")
        for key, (label, _) in actions.items():
            print(f"{key}. {label}")

        choice = input("Choose option: ").strip()
        if choice == "0":
            print("Bye.")
            return
        action = actions.get(choice)
        if not action:
            print("Invalid choice.")
            continue
        action[1]()


def main() -> int:
    logger = setup_logging()

    config_path = os.getenv(CONFIG_ENV_VAR) or str(Path(__file__).with_name("config.yaml"))
    try:
        base_config = load_config(config_path)
    except Exception as exc:
        log_friendly_error(logger, "Configuration error. Please check config.yaml.", exc)
        return 2

    user = input("DB user: ").strip()
    password = getpass("DB password: ")
    if not user or not password:
        logger.error("Database credentials are required.")
        return 2

    try:
        with psycopg.connect(**base_config, user=user, password=password) as conn:
            logger.info("Connected to DB.")
            schema = fetch_schema(conn)
            if not schema:
                logger.warning("No user tables found in schema public.")
                return 1
            menu_loop(conn, logger, schema)
        return 0
    except Exception as exc:
        log_friendly_error(logger, connection_error_message(exc), exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
