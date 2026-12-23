import os
import uuid

import pytest
import sqlalchemy as sa

from data.import_claims import import_claims
from sim.claims import make_claim
from sim.local import Local


@pytest.fixture
def db_url(tmp_path):
    """SQLite by default; a fresh schema on Postgres when TEST_DATABASE_URL is set."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        yield f"sqlite:///{tmp_path}/t.db"
        return
    schema = "t" + uuid.uuid4().hex[:10]
    admin = sa.create_engine(url)
    with admin.begin() as c:
        c.execute(sa.text(f"CREATE SCHEMA {schema}"))
    yield f"{url}?options=-csearch_path%3D{schema}"
    with admin.begin() as c:
        c.execute(sa.text(f"DROP SCHEMA {schema} CASCADE"))
    admin.dispose()


@pytest.fixture
def local(db_url):
    made = Local(db_url)
    yield made
    made.store.engine.dispose()


@pytest.fixture
def loaded(local):
    import_claims(local.store, [make_claim(i) for i in range(12)], 8, 4)
    return local
