from alembic import context
from sqlalchemy import create_engine

from property_check.config import get_settings
from property_check.models import Base

config = context.config
target_metadata = Base.metadata


def url() -> str:
    # Tests pass the URL explicitly; everything else reads PC_DATABASE_URL.
    return config.attributes.get("url") or get_settings().database_url


def run_migrations_offline() -> None:
    context.configure(url=url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = create_engine(url())
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
