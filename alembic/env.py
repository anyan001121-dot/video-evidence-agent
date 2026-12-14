from alembic import context
from video_evidence.config import get_settings
from video_evidence.db import Base, make_sessions

target_metadata = Base.metadata
settings = get_settings()
if context.is_offline_mode():
    context.configure(
        url=settings.database_url, target_metadata=target_metadata, literal_binds=True
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    sessions = make_sessions(settings)
    with sessions.kw["bind"].connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    sessions.kw["bind"].dispose()
