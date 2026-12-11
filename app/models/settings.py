"""What the owner changed in Video settings: one record of {setting key:
value}. Defaults and validation live in app/core/settings.py; this only
stores the overrides. Encrypted at rest like every record -- it can hold the
Google client secret.

The settings are the whole server's (worker counts, CPU limits, the Google
OAuth client, detection tunables), so the record lives in control.db, never
in an instance's database. adopt_legacy_overrides moves the one a server
from before instances kept in its app.db."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

from app.core.db import BUCKET_SETTINGS, Store

if TYPE_CHECKING:
    from app.core.instances import Manager

KEY = "overrides"


def get_overrides(store: Store) -> dict[str, Any]:
    record = store.get(BUCKET_SETTINGS, KEY)
    return dict(record.get("values", {})) if record else {}


def update_overrides(store: Store, change: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """Read, change, and write in one transaction, so two admins saving at
    once cannot drop each other's edits. `change` may raise to abort."""
    with store.transaction() as tx:
        record = tx.get(BUCKET_SETTINGS, KEY) or {"values": {}}
        values = change(dict(record.get("values", {})))
        tx.put(BUCKET_SETTINGS, KEY, {"values": values})
        return values


def adopt_legacy_overrides(manager: "Manager") -> int:
    """Move the overrides of a server from before instances, which the move
    into instances carried into the Default instance's database, up to
    control.db, where the server reads them. Done once: control.db's record
    wins if both have one, and the instance's is removed either way, so no
    instance holds a copy of the whole server's settings. Returns how many
    keys moved."""
    iid, _legacy_on = manager.legacy()
    instance = manager.get(iid) if iid else None
    if instance is None or not instance.active:
        return 0
    with manager.borrow(iid) as store:
        record = store.get(BUCKET_SETTINGS, KEY)
        if record is None:
            return 0
        values = dict(record.get("values", {}))
        moved = 0
        with manager.control.transaction() as tx:
            if tx.get(BUCKET_SETTINGS, KEY) is None and values:
                tx.put(BUCKET_SETTINGS, KEY, {"values": values})
                moved = len(values)
        store.delete(BUCKET_SETTINGS, KEY)
        return moved
