from supysonic.db_layer.core import db
from supysonic.db_layer.schema import execute_sql_resource_script


def apply(args: dict) -> None:
    # Older partial installations may not have the user table until setup ends.
    foreign_keys = db.pragma("foreign_keys")
    db.pragma("foreign_keys", 0)
    try:
        with db.atomic("IMMEDIATE"):
            execute_sql_resource_script("schema/migration/sqlite/_20261219.sql")
            if db.execute_sql("PRAGMA foreign_key_check(album_discovery_placement)").fetchone():
                raise RuntimeError("Invalid daily discovery references after migration")
    finally:
        db.pragma("foreign_keys", foreign_keys)
