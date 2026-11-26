from contextlib import contextmanager
from sqlalchemy import MetaData, create_engine, inspect, text

from core.config import DATABASE_URL

metadata = MetaData()
engine = create_engine(DATABASE_URL, pool_pre_ping=True)

# 早期快照库可能已建好 playing_zones，create_all 不会补列，这里幂等补齐。
_EXTRA_COLUMNS = {
    "playing_zones": {
        "sample_rev": "INTEGER NOT NULL DEFAULT 0",
        "active_cal_code": "VARCHAR(40) NULL",
    },
}


def ensure_columns():
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    with engine.begin() as conn:
        for table, columns in _EXTRA_COLUMNS.items():
            if table not in existing_tables:
                continue
            present = {col["name"] for col in inspector.get_columns(table)}
            for name, ddl in columns.items():
                if name not in present:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


@contextmanager
def transaction():
    with engine.begin() as conn:
        yield conn
