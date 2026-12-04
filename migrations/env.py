from alembic import context
from sqlalchemy import create_engine

from property_check.config import get_settings
from property_check.models import Base

config = context.config
target_metadata = Base.metadata


# Serialises migrations: two deployments starting at once can't both apply them.
MIGRATION_LOCK = 7_302_026


def url() -> str:
    # Tests pass the URL explicitly. Otherwise a schema-owner connection (PC_MIGRATION_DATABASE_URL, so the
    # app itself can run without DDL rights) if one is configured, else PC_DATABASE_URL.
    from property_check import secretstore
    return (config.attributes.get("url") or secretstore.get("PC_MIGRATION_DATABASE_URL")
            or get_settings().database_url)


def include_object(obj, name, type_, reflected, compare_to) -> bool:
    # Partial, expression and trigram indexes are defined only in migrations (the models can't express
    # them all), so an index that exists in the database but not in the models is expected. Everything
    # else (tables, columns, types, constraints, model-declared indexes) is compared by `alembic check`.
    return not (type_ == "index" and reflected and compare_to is None)


def run_migrations_offline() -> None:
    context.configure(url=url(), target_metadata=target_metadata, literal_binds=True,
                      include_object=include_object)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = create_engine(url(), connect_args={"application_name": "property-check-migrate"})
    with connectable.connect() as connection:
        # Wait at most 10 s for a lock on a busy table instead of queueing behind traffic (and blocking
        # everything queued behind us); a deployment then fails cleanly and can be retried.
        connection.exec_driver_sql("SET lock_timeout = '10s'")
        connection.exec_driver_sql("SET statement_timeout = 0")
        connection.exec_driver_sql(f"SELECT pg_advisory_lock({MIGRATION_LOCK})")
        connection.commit()
        try:
            context.configure(connection=connection, target_metadata=target_metadata, transaction_per_migration=False,
                              include_object=include_object)
            with context.begin_transaction():
                context.run_migrations()
            connection.commit()
        finally:
            connection.exec_driver_sql(f"SELECT pg_advisory_unlock({MIGRATION_LOCK})")
            connection.commit()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
