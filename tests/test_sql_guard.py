import pytest

from bi_mcp.sql_guard import SqlGuardError, validate_sql

# ---------------------------------------------------------------- allowed

ALLOWED = [
    "SELECT * FROM rpt.Task",
    "SELECT TOP 10 * FROM rpt.VendorBalance ORDER BY 1 DESC;",
    "select count(*) from RPT.Task",  # schema is case-insensitive
    "SELECT t.TaskId FROM rpt.Task t JOIN rpt.TaskRecipient r ON r.TaskId = t.TaskId",
    "WITH x AS (SELECT * FROM rpt.Task) SELECT * FROM x",
    "SELECT a FROM rpt.Task UNION ALL SELECT a FROM rpt.TaskDueSummary",
    "SELECT * FROM rpt.Task WHERE Owner IN (SELECT Owner FROM rpt.TaskOwnerGrid)",
    "SELECT * FROM [rpt].[StatementAccount] WHERE Balance > 0",
    "SELECT * FROM rpt.Task WHERE Note = 'please DROP TABLE x; WAITFOR'",  # inside a string literal
    "SELECT * FROM rpt.StatementAccount WHERE ClientId = ?",  # parameter placeholder
    "SELECT GETDATE()",
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_allowed(sql):
    result = validate_sql(sql)
    assert not result.sql.endswith(";")


def test_tables_collected():
    r = validate_sql("SELECT * FROM rpt.Task t JOIN rpt.TaskRecipient r ON 1=1 JOIN rpt.Task t2 ON 1=1")
    assert r.tables == ["rpt.Task", "rpt.TaskRecipient"]


def test_cte_name_not_reported_as_table():
    r = validate_sql("WITH open_tasks AS (SELECT * FROM rpt.Task) SELECT * FROM open_tasks")
    assert r.tables == ["rpt.Task"]


# ---------------------------------------------------------------- blocked

BLOCKED = {
    "empty": "   ",
    "insert": "INSERT INTO rpt.Task (a) VALUES (1)",
    "update": "UPDATE rpt.Task SET a = 1",
    "delete": "DELETE FROM rpt.Task",
    "drop": "DROP VIEW rpt.Task",
    "truncate": "TRUNCATE TABLE rpt.Task",
    "create": "CREATE TABLE rpt.x (a int)",
    "alter": "ALTER VIEW rpt.Task AS SELECT 1 AS a",
    "merge": "MERGE rpt.Task AS t USING rpt.Task AS s ON 1=1 WHEN MATCHED THEN DELETE;",
    "select_into": "SELECT * INTO #tmp FROM rpt.Task",
    "exec": "EXEC sp_who",
    "execute": "EXECUTE('SELECT 1')",
    "multi_statement": "SELECT * FROM rpt.Task; DROP TABLE stg.Units",
    "two_selects": "SELECT 1; SELECT 2",
    "staging_schema": "SELECT * FROM stg.Units",
    "config_schema": "SELECT * FROM cfg.Companies",
    "dbo_schema": "SELECT * FROM dbo.Users",
    "sys_schema": "SELECT * FROM sys.tables",
    "information_schema": "SELECT * FROM INFORMATION_SCHEMA.TABLES",
    "unqualified": "SELECT * FROM Task",
    "cross_db": "SELECT * FROM OtherDb.rpt.Task",
    "linked_server": "SELECT * FROM LinkedSrv.MIS.rpt.Task",
    "join_into_staging": "SELECT * FROM rpt.Task t JOIN stg.Units u ON 1=1",
    "subquery_into_config": "SELECT * FROM rpt.Task WHERE a IN (SELECT a FROM cfg.Rules)",
    "cte_into_staging": "WITH x AS (SELECT * FROM stg.Units) SELECT * FROM x",
    "union_into_staging": "SELECT a FROM rpt.Task UNION SELECT a FROM stg.Units",
    "openrowset": "SELECT * FROM OPENROWSET('SQLNCLI', 'Server=x;', 'SELECT 1')",
    "openquery": "SELECT * FROM OPENQUERY(LinkedSrv, 'SELECT 1')",
    "xp_cmdshell": "SELECT xp_cmdshell('dir')",
    "waitfor": "WAITFOR DELAY '00:00:10'",
    "waitfor_after_select": "SELECT 1 FROM rpt.Task WAITFOR DELAY '00:00:10'",
    "declare": "DECLARE @x int",
    "set": "SET NOCOUNT ON",
    "use": "USE master",
    "grant": "GRANT SELECT ON SCHEMA::stg TO mis_ai_reader",
    "dbcc": "DBCC CHECKDB",
    "shutdown": "SHUTDOWN",
    "comment_smuggle": "SELECT * FROM rpt.Task /* x */; DELETE FROM rpt.Task",
    "garbage": "this is not sql at all )))",
}


@pytest.mark.parametrize("sql", BLOCKED.values(), ids=BLOCKED.keys())
def test_blocked(sql):
    with pytest.raises(SqlGuardError):
        validate_sql(sql)


def test_error_messages_are_actionable():
    with pytest.raises(SqlGuardError, match=r"schema-qualified.*rpt\.Task"):
        validate_sql("SELECT * FROM Task")
    with pytest.raises(SqlGuardError, match=r"Only 'rpt'"):
        validate_sql("SELECT * FROM stg.Units")


def test_custom_allowed_schema():
    validate_sql("SELECT * FROM reports.X", allowed_schema="reports")
    with pytest.raises(SqlGuardError):
        validate_sql("SELECT * FROM rpt.X", allowed_schema="reports")
