from typing import Tuple

from supysonic.db import db


def _add_storefront_key(table: str, old: Tuple[str, ...], new: Tuple[str, ...]) -> None:
    # MariaDB commits each ALTER independently. Inspect actual schema state so a
    # restart can continue after any step, even before schema_version was saved.
    if not any(c.name == "storefront" for c in db.get_columns(table)):
        db.execute_sql(
            f"ALTER TABLE `{table}` ADD COLUMN storefront VARCHAR(2) "
            "COLLATE utf8mb4_bin NOT NULL DEFAULT 'cn'"
        )
    by_name = {}
    for name, column in db.execute_sql(
        "SELECT INDEX_NAME, COLUMN_NAME FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND NON_UNIQUE = 0 "
        "ORDER BY INDEX_NAME, SEQ_IN_INDEX", (table,),
    ).fetchall():
        by_name.setdefault(name, []).append(column)
    indexes = {tuple(columns): name for name, columns in by_name.items()}
    if new not in indexes:
        columns = ", ".join(f"`{column}`" for column in new)
        db.execute_sql(f"ALTER TABLE `{table}` ADD UNIQUE INDEX `idx_{table}_storefront` ({columns})")
    if old in indexes:
        # The new index must already exist to support preview's user FK.
        old_name = indexes[old].replace("`", "``")
        db.execute_sql(f"ALTER TABLE `{table}` DROP INDEX `{old_name}`")


def apply(args: dict) -> None:
    version = db.execute_sql("SELECT VERSION()").fetchone()[0]
    if "mariadb" in version.lower():
        # MariaDB stores the old inline check on the column definition. DROP
        # CONSTRAINT only handles table-level checks, so redefine the column.
        # The early regional deployment already removed the check before
        # adding the preview column. Don't rebuild its active order table.
        if not any(c.name == "storefront" for c in db.get_columns("album_discovery_preview")):
            db.execute_sql("ALTER TABLE album_discovery_order MODIFY storefront VARCHAR(2) NOT NULL")
    else:
        # MySQL 8.0.16+ assigns this name to the first unnamed check.
        constraint = db.execute_sql(
            "SELECT 1 FROM information_schema.TABLE_CONSTRAINTS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'album_discovery_order' "
            "AND CONSTRAINT_TYPE = 'CHECK' AND CONSTRAINT_NAME = 'album_discovery_order_chk_1'"
        ).fetchone()
        if constraint is not None:
            db.execute_sql("ALTER TABLE album_discovery_order DROP CHECK album_discovery_order_chk_1")

    _add_storefront_key(
        "album_discovery_preview", ("user_id", "library_key", "day"),
        ("user_id", "library_key", "storefront", "day"),
    )
    _add_storefront_key(
        "album_discovery_release", ("library_key", "album_id"),
        ("library_key", "storefront", "album_id"),
    )
