"""SQL guard: application-level validation of model-generated T-SQL.

This is a *second* line of defense. The first is the database itself: the
`mis_ai_reader` login only has SELECT on the `rpt` schema. The guard exists so
that bad queries are rejected early with an error message the model can act on,
and so that safety does not depend on a single DB permission being correct.

Rules enforced:
  1. Exactly one statement.
  2. The statement is a read-only query (SELECT / UNION / INTERSECT / EXCEPT, CTEs allowed).
  3. No SELECT ... INTO, no DML/DDL anywhere in the tree, no EXEC / commands.
  4. No dangerous functions (OPENROWSET, OPENQUERY, OPENDATASOURCE, xp_*, sp_* ...).
  5. Every referenced table/view is `<allowed_schema>.<name>` (2-part name, no
     cross-database or linked-server references). CTE names are allowed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

DIALECT = "tsql"

_READ_ROOTS = (exp.Select, exp.Union, exp.Intersect, exp.Except)

_FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = tuple(
    t
    for t in (
        getattr(exp, name, None)
        for name in (
            "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter",
            "TruncateTable", "Command", "Into", "Grant", "Revoke", "Use",
            "Transaction", "Commit", "Rollback", "Set", "Copy", "LoadData",
            "Declare", "Execute", "Pragma",
        )
    )
    if isinstance(t, type)
)

_FORBIDDEN_FUNCTIONS = {
    "OPENROWSET", "OPENQUERY", "OPENDATASOURCE", "OPENXML",
    "FN_GET_AUDIT_FILE", "FN_DBLOG", "FN_DUMP_DBLOG",
}
_FORBIDDEN_FUNCTION_PREFIXES = ("XP_", "SP_")

# Keywords sqlglot may not model as nodes; checked on the token stream.
_FORBIDDEN_KEYWORDS = {"WAITFOR", "SHUTDOWN", "RECONFIGURE", "DBCC", "BACKUP", "RESTORE", "KILL"}


class SqlGuardError(ValueError):
    """Raised when a query violates the guard rules. Message is model-facing."""


@dataclass
class GuardResult:
    sql: str                       # normalized SQL that will be executed
    tables: list[str] = field(default_factory=list)  # e.g. ["rpt.Task"]


def _function_name(node: exp.Expression) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.this).upper()
    return (node.sql_name() or "").upper()


def validate_sql(sql: str, allowed_schema: str = "rpt") -> GuardResult:
    if not sql or not sql.strip():
        raise SqlGuardError("Empty query.")

    allowed = allowed_schema.lower()

    # --- token-level checks (catch things the parser may treat loosely) ---
    try:
        tokens = sqlglot.tokenize(sql, read=DIALECT)
    except Exception as e:  # tokenizer errors
        raise SqlGuardError(f"Could not tokenize SQL: {e}") from e
    for tok in tokens:
        if tok.text.upper() in _FORBIDDEN_KEYWORDS and tok.token_type.name not in ("STRING", "IDENTIFIER"):
            raise SqlGuardError(f"Keyword '{tok.text}' is not allowed. Only read-only SELECT queries are permitted.")

    # --- parse ---
    try:
        statements = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
    except ParseError as e:
        raise SqlGuardError(f"SQL syntax error (T-SQL dialect): {e}") from e

    if len(statements) != 1:
        raise SqlGuardError(f"Exactly one statement is allowed; got {len(statements)}.")
    root = statements[0]

    if not isinstance(root, _READ_ROOTS):
        raise SqlGuardError(
            f"Only SELECT queries are allowed (got {root.key.upper()})."
        )

    # --- forbidden nodes anywhere in the tree ---
    for node in root.walk():
        if isinstance(node, _FORBIDDEN_NODES):
            raise SqlGuardError(
                f"'{node.key.upper()}' is not allowed. Only read-only SELECT queries are permitted."
            )
        if isinstance(node, exp.Func):
            fname = _function_name(node)
            if fname in _FORBIDDEN_FUNCTIONS or fname.startswith(_FORBIDDEN_FUNCTION_PREFIXES):
                raise SqlGuardError(f"Function '{fname}' is not allowed.")

    # --- table references ---
    cte_names = {cte.alias_or_name.lower() for cte in root.find_all(exp.CTE)}
    tables: list[str] = []
    for table in root.find_all(exp.Table):
        name = table.name
        schema = table.db
        catalog = table.catalog

        # table-valued function used in FROM, e.g. FROM OPENROWSET(...)
        if isinstance(table.this, exp.Func):
            fname = _function_name(table.this)
            raise SqlGuardError(f"Table function '{fname}' is not allowed.")

        if not schema and not catalog and name.lower() in cte_names:
            continue
        if catalog:
            raise SqlGuardError(
                f"Cross-database reference '{table.sql(dialect=DIALECT)}' is not allowed. "
                f"Use two-part names like {allowed_schema}.<ViewName>."
            )
        if not schema:
            raise SqlGuardError(
                f"Table '{name}' must be schema-qualified, e.g. {allowed_schema}.{name}."
            )
        if schema.lower() != allowed:
            raise SqlGuardError(
                f"Access to schema '{schema}' is not allowed. Only '{allowed_schema}' views can be queried."
            )
        qualified = f"{allowed_schema}.{name}"
        if qualified not in tables:
            tables.append(qualified)

    if not tables:
        # SELECT 1, SELECT GETDATE() etc. are harmless but useless; allow.
        pass

    return GuardResult(sql=sql.strip().rstrip(";").strip(), tables=tables)
