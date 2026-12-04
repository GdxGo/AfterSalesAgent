from alembic import context

from aftersales.db import get_database_url, make_engine
from aftersales.models import Base


def run_migrations() -> None:
    if context.is_offline_mode():
        context.configure(url=get_database_url(), target_metadata=Base.metadata, literal_binds=True)
        with context.begin_transaction():
            context.run_migrations()
        return

    engine = make_engine(get_database_url())
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=Base.metadata)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


run_migrations()
