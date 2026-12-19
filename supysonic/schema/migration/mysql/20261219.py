from supysonic.db_layer.core import db


def apply(args: dict) -> None:
    # MariaDB commits DDL separately. Resume safely after either index change.
    columns = {}
    for name, column in db.execute_sql(
        "SELECT INDEX_NAME, COLUMN_NAME FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'album_discovery_placement' "
        "AND NON_UNIQUE = 0 ORDER BY INDEX_NAME, SEQ_IN_INDEX"
    ).fetchall():
        columns.setdefault(name, []).append(column)
    if ["user_id", "day", "position"] not in columns.values():
        # The user foreign key needs a covering index before the old one can go.
        db.execute_sql(
            "ALTER TABLE album_discovery_placement "
            "ADD UNIQUE INDEX idx_discovery_day_position (user_id, day, position)"
        )
    for name, fields in columns.items():
        if fields == ["user_id", "day"]:
            quoted = name.replace("`", "``")
            db.execute_sql(f"ALTER TABLE album_discovery_placement DROP INDEX `{quoted}`")
