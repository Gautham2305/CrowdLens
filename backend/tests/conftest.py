"""Release pooled connections with the event loop that opened them."""
import contextlib

import pytest
from backend.app.db import session


@pytest.fixture(autouse=True)
async def release_database_pools():
    yield
    for engine in (session._app_engine, session._admin_engine, *session._service_engines.values()):
        if engine is not None:
            with contextlib.suppress(Exception):
                await engine.dispose()
    session.reset_engines()
