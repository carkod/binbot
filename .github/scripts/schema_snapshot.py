"""Print the database schema that the SQLModel tables describe, as JSON.

The migrations workflow runs this on the base branch and on the pull request,
and asks for an Alembic revision only when the two outputs differ. It reads the
models alone, so no database is needed. Run it from the repository root with
PYTHONPATH=. so that it describes that checkout.
"""

from importlib import import_module
import json
from pkgutil import iter_modules

from sqlalchemy import Column, Enum, Table, UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlmodel import SQLModel

from api.databases import tables

DIALECT = postgresql.dialect()


def column_schema(column: Column) -> dict:
    default = column.server_default
    schema = {
        "type": str(column.type.compile(dialect=DIALECT)),
        "nullable": column.nullable,
        "primary_key": column.primary_key,
        "server_default": str(getattr(default, "arg", default)) if default else None,
        "foreign_keys": sorted(
            f"{key.target_fullname} ondelete={key.ondelete}"
            for key in column.foreign_keys
        ),
    }
    # A new enum member needs a migration too, for example from pybinbot.
    if isinstance(column.type, Enum):
        schema["values"] = sorted(column.type.enums)
    return schema


def table_schema(table: Table) -> dict:
    return {
        "columns": {column.name: column_schema(column) for column in table.columns},
        "indexes": sorted(
            f"{index.name} unique={bool(index.unique)} "
            f"({', '.join(str(expression) for expression in index.expressions)})"
            for index in table.indexes
        ),
        "unique": sorted(
            ", ".join(sorted(column.name for column in constraint.columns))
            for constraint in table.constraints
            if isinstance(constraint, UniqueConstraint)
        ),
    }


for module in iter_modules(tables.__path__):
    import_module(f"{tables.__name__}.{module.name}")

print(
    json.dumps(
        {name: table_schema(table) for name, table in SQLModel.metadata.tables.items()},
        indent=2,
        sort_keys=True,
    )
)
