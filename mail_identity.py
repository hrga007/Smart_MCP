"""Resolve Outlook items in their own store, including conversation table rows."""
from __future__ import annotations

STORE_ENTRY_ID = "http://schemas.microsoft.com/mapi/proptag/0x0FFB0102"


def store_of(item):
    return str(getattr(getattr(item, "Parent", None), "StoreID", "") or "")


def find_item(ns, entry_id, store_id=None):
    if store_id:
        item = ns.GetItemFromID(entry_id, store_id)
        if item is None or store_of(item).casefold() != store_id.casefold():
            raise ValueError("Poruka nije dostupna u zadanom sandučiću.")
        return item
    # Old callers and some providers only have EntryID. Preserve lookup across
    # mounted stores, but surface RPC errors instead of reporting missing mail.
    first_error = None
    try:
        item = ns.GetItemFromID(entry_id)
        if item is not None:
            return item
    except Exception as exc:
        first_error = exc
    for root in getattr(ns, "Folders", ()):
        try:
            item = ns.GetItemFromID(entry_id, root.StoreID)
            if item is not None:
                return item
        except Exception as exc:
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise first_error
    raise ValueError("Poruka nije pronađena za zadani entry_id.")


def row_store(row):
    try:
        return str(row.BinaryToString(STORE_ENTRY_ID) or "")
    except Exception:  # provider may reject this column even after Columns.Add succeeds
        return ""
