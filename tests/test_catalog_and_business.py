from bi_mcp.business_tools import BusinessConfig, BusinessTools, ClientSource, Section, q
from bi_mcp.catalog import Catalog, import_metadata_csv
from bi_mcp.sql_guard import validate_sql

import pytest


def test_import_metadata_preserves_descriptions(tmp_path, catalog):
    csv_path = tmp_path / "meta.csv"
    csv_path.write_text(
        "table_schema,view_name,ordinal_position,column_name,data_type,is_nullable\n"
        "rpt,StatementAccount,2,CustomerName,nvarchar(150),YES\n"
        "rpt,StatementAccount,1,CustomerNo,nvarchar(20),NO\n"
        "rpt,NewView,1,Id,int,NO\n"
        "dbo,Ignored,1,X,int,NO\n",
        encoding="utf-8",
    )
    out = import_metadata_csv(csv_path, catalog)
    sa = out.get("StatementAccount")
    assert [c.name for c in sa.columns] == ["CustomerNo", "CustomerName"]  # ordinal order
    assert sa.columns[0].description == "Customer id"  # kept
    assert sa.columns[1].type == "nvarchar(150)"        # updated
    assert sa.columns[0].nullable is False
    assert sa.business_rules  # kept
    assert out.get("NewView") is not None
    assert out.get("Ignored") is None

    path = tmp_path / "views.yaml"
    out.save(path)
    again = Catalog.load(path)
    assert again.get("rpt.StatementAccount").columns[0].description == "Customer id"


def test_catalog_get_variants(catalog):
    assert catalog.get("StatementAccount")
    assert catalog.get("rpt.statementaccount")
    assert catalog.get("[rpt].[StatementAccount]")
    assert catalog.get("stg.StatementAccount") is None


def test_identifier_quoting_rejects_injection():
    assert q("CustomerNo") == "[CustomerNo]"
    for bad in ["x]; DROP TABLE y --", "a.b", "", "1abc", "x'"]:
        with pytest.raises(ValueError):
            q(bad)


def test_generated_section_sql_passes_guard(business, executor):
    tools = BusinessTools(business, executor)
    for sec in business.sections:
        if sec.status == "enabled":
            detail, kpi = tools.build_section_sql(sec)
            assert validate_sql(detail).tables and validate_sql(kpi).tables
            assert detail.count("?") == 1 and kpi.count("?") == 1


def test_config_validation_against_catalog(catalog):
    cfg = BusinessConfig(
        client_sources=[ClientSource("StatementAccount", "CustomerNo", "WrongName")],
        sections=[Section(key="x", title="x", view="Missing", client_column="A")],
    )
    problems = cfg.validate(catalog)
    assert any("WrongName" in p for p in problems)
    assert any("Missing" in p for p in problems)


def test_not_configured(executor):
    tools = BusinessTools(BusinessConfig(), executor)
    assert tools.search_client("x")["status"] == "not_configured"
    assert tools.get_client_briefing("x")["status"] == "not_configured"


def test_broken_section_does_not_kill_briefing(business, executor):
    executor.routes.insert(0, (r"\[Task\]", lambda s, p: (_ for _ in ()).throw(RuntimeError("boom"))))
    r = BusinessTools(business, executor).get_client_briefing("C001")
    s = {x["key"]: x for x in r["sections"]}
    assert s["debt"]["status"] == "ok" and s["tasks"]["status"] == "error"


def test_load_example_yaml():
    from pathlib import Path

    cfg = BusinessConfig.load(Path(__file__).parents[1] / "catalog" / "business_tools.example.yaml")
    assert cfg.configured and {s.key for s in cfg.sections} >= {"sales", "debt", "quotations", "tasks", "renewals"}
