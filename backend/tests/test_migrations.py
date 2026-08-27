from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text

from alembic import command
from alembic.config import Config
from app.config import settings


def _config() -> Config:
    return Config(str(Path(__file__).parents[1] / "alembic.ini"))


def test_commercial_terms_upgrade_preflight_and_downgrade_cleanup(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'migration.db'}"
    previous_url = settings.database_url
    previous_role = settings.app_role
    settings.database_url = database_url
    settings.app_role = "migrate"
    engine = create_engine(database_url)
    try:
        command.upgrade(_config(), "0004")
        with engine.begin() as connection:
            # V0001 historically creates current metadata, so reconstruct the real
            # V0004 shape before exercising the V0005 legacy-data preflight.
            connection.exec_driver_sql("DROP INDEX uq_commercial_terms_order")
            connection.exec_driver_sql("DROP INDEX uq_commercial_terms_customer_default")
            for row_id in ("duplicate-1", "duplicate-2"):
                connection.execute(
                    text("""
                        INSERT INTO commercial_terms
                            (id, order_type, order_id, operator, created_at)
                        VALUES (:id, 'formal', 'same-order', 'migration-test', CURRENT_TIMESTAMP)
                    """),
                    {"id": row_id},
                )

        with pytest.raises(RuntimeError, match="duplicate order-scoped rows"):
            command.upgrade(_config(), "0005")

        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM commercial_terms WHERE id = 'duplicate-2'")
            )
        command.upgrade(_config(), "0005")
        index_names = {index["name"] for index in inspect(engine).get_indexes("commercial_terms")}
        assert "uq_commercial_terms_order" in index_names
        assert "uq_commercial_terms_customer_default" in index_names

        command.downgrade(_config(), "0004")
        downgraded = inspect(engine)
        assert "mcp_write_requests" not in downgraded.get_table_names()
        index_names = {
            index["name"] for index in downgraded.get_indexes("commercial_terms")
        }
        assert "uq_commercial_terms_order" not in index_names
        assert "uq_commercial_terms_customer_default" not in index_names
    finally:
        engine.dispose()
        settings.database_url = previous_url
        settings.app_role = previous_role


def test_alembic_config_accepts_reserved_characters_in_database_password():
    from app.config import Settings

    configured = Settings(
        _env_file=None,
        database_user="runtime",
        database_password="p@ss:/%word",
        database_host="db",
        database_name="customer_orders",
    ).database_url
    config = _config()

    config.set_main_option("sqlalchemy.url", configured.replace("%", "%%"))

    assert config.get_main_option("sqlalchemy.url") == configured
