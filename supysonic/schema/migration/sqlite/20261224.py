from supysonic.db import db, execute_sql_resource_script


def apply(args: dict) -> None:
    # Dropping the old release table with foreign keys enabled would cascade
    # into selections and placements and null Bilibili candidates' release IDs.
    foreign_keys = db.pragma("foreign_keys")
    db.pragma("foreign_keys", 0)
    try:
        with db.atomic("IMMEDIATE"):
            # The migration itself is atomic, but the version is saved separately.
            if any(c.name == "storefront" for c in db.get_columns("album_discovery_release")):
                return
            execute_sql_resource_script("schema/migration/sqlite/_20261224.sql")
            if db.execute_sql("PRAGMA foreign_key_check").fetchone() is not None:
                raise RuntimeError("Foreign key check failed after album discovery migration")
    finally:
        db.pragma("foreign_keys", foreign_keys)
