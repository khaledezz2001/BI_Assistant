"""View catalog: the model-facing documentation of the rpt schema.

Source of truth is `catalog/views.yaml`. Column structure comes from the
production metadata export (see `bi-mcp import-metadata`); descriptions,
business rules and example questions are written by humans and preserved on
re-import.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class Column:
    name: str
    type: str
    nullable: bool = True
    description: str = ""


@dataclass
class View:
    name: str
    description: str = ""
    grain: str = ""
    columns: list[Column] = field(default_factory=list)
    business_rules: list[str] = field(default_factory=list)
    example_questions: list[str] = field(default_factory=list)

    def column_names(self) -> set[str]:
        return {c.name.lower() for c in self.columns}

    def summary(self, schema: str) -> dict[str, Any]:
        return {
            "view": f"{schema}.{self.name}",
            "description": self.description or "(no description yet)",
            "grain": self.grain,
            "column_count": len(self.columns),
        }

    def detail(self, schema: str) -> dict[str, Any]:
        return {
            "view": f"{schema}.{self.name}",
            "description": self.description,
            "grain": self.grain,
            "columns": [
                {
                    "name": c.name,
                    "type": c.type,
                    "nullable": c.nullable,
                    **({"description": c.description} if c.description else {}),
                }
                for c in self.columns
            ],
            "business_rules": self.business_rules,
            "example_questions": self.example_questions,
        }


@dataclass
class Catalog:
    schema: str = "rpt"
    views: dict[str, View] = field(default_factory=dict)  # key: lower-case name

    def get(self, name: str) -> View | None:
        n = name.strip().strip("[]")
        if "." in n:
            schema, n = n.split(".", 1)
            if schema.strip("[]").lower() != self.schema.lower():
                return None
        return self.views.get(n.strip("[]").lower())

    def names(self) -> list[str]:
        return [v.name for v in self.views.values()]

    # ------------------------------------------------------------ io

    @classmethod
    def load(cls, path: Path) -> "Catalog":
        if not path.exists():
            return cls()
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        cat = cls(schema=data.get("schema", "rpt"))
        for v in data.get("views", []) or []:
            view = View(
                name=v["name"],
                description=v.get("description", "") or "",
                grain=v.get("grain", "") or "",
                columns=[
                    Column(
                        name=c["name"],
                        type=c.get("type", ""),
                        nullable=bool(c.get("nullable", True)),
                        description=c.get("description", "") or "",
                    )
                    for c in v.get("columns", []) or []
                ],
                business_rules=list(v.get("business_rules", []) or []),
                example_questions=list(v.get("example_questions", []) or []),
            )
            cat.views[view.name.lower()] = view
        return cat

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "schema": self.schema,
            "views": [
                {
                    "name": v.name,
                    "description": v.description,
                    "grain": v.grain,
                    "columns": [
                        {"name": c.name, "type": c.type, "nullable": c.nullable, "description": c.description}
                        for c in v.columns
                    ],
                    "business_rules": v.business_rules,
                    "example_questions": v.example_questions,
                }
                for v in sorted(self.views.values(), key=lambda x: x.name.lower())
            ],
        }
        path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120), encoding="utf-8"
        )


# ---------------------------------------------------------------- metadata import

_ALIASES = {
    "view": {"view_name", "view", "table_name", "object_name", "name_view"},
    "schema": {"schema", "schema_name", "table_schema"},
    "column": {"column_name", "column", "col_name"},
    "type": {"data_type", "type", "sql_type", "type_name"},
    "ordinal": {"ordinal", "ordinal_position", "column_id", "column_order", "position"},
    "nullable": {"is_nullable", "nullable", "null"},
}


def _pick(row: dict[str, str], key: str) -> str | None:
    lower = {k.strip().lower(): v for k, v in row.items() if k}
    for alias in _ALIASES[key]:
        if alias in lower:
            return (lower[alias] or "").strip()
    return None


def _to_bool(v: str | None) -> bool:
    return (v or "").strip().lower() in {"yes", "y", "true", "1", "t"}


def import_metadata_csv(csv_path: Path, existing: Catalog, schema: str = "rpt") -> Catalog:
    """Merge a metadata CSV into the catalog. Structure is replaced, descriptions kept."""
    with csv_path.open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise ValueError(f"{csv_path} is empty")

    grouped: dict[str, list[tuple[int, Column]]] = {}
    for i, row in enumerate(rows):
        row_schema = _pick(row, "schema")
        if row_schema and row_schema.lower() != schema.lower():
            continue
        view = _pick(row, "view")
        col = _pick(row, "column")
        if not view or not col:
            raise ValueError(f"Row {i + 2}: missing view or column name (headers: {list(row)})")
        ordinal = _pick(row, "ordinal")
        grouped.setdefault(view, []).append(
            (int(ordinal) if ordinal and ordinal.isdigit() else i,
             Column(name=col, type=_pick(row, "type") or "", nullable=_to_bool(_pick(row, "nullable"))))
        )

    out = Catalog(schema=schema)
    for view_name, cols in grouped.items():
        old = existing.get(view_name)
        old_desc = {c.name.lower(): c.description for c in old.columns} if old else {}
        columns = []
        for _, c in sorted(cols, key=lambda t: t[0]):
            c.description = old_desc.get(c.name.lower(), "")
            columns.append(c)
        out.views[view_name.lower()] = View(
            name=view_name,
            description=old.description if old else "",
            grain=old.grain if old else "",
            columns=columns,
            business_rules=old.business_rules if old else [],
            example_questions=old.example_questions if old else [],
        )
    return out
