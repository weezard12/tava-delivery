"""The migrations build exactly the schema the models describe."""

from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from teva_delivery.persistence.database import Database
from teva_delivery.persistence.models import Base


def test_the_migrated_schema_matches_the_models(tmp_path: Path) -> None:
    db = Database(tmp_path / "schema.sqlite3")
    db.migrate()
    try:
        with db.engine.connect() as connection:
            differences = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    finally:
        db.dispose()
    assert differences == []
