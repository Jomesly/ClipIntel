"""One owner-scoped accounting view for visible and private managed copies."""


class MediaInventory:
    def __init__(self, store):
        self.db, self.owner = store.conn, store.owner_id

    def stored_bytes(self):
        return self.db.execute("SELECT COALESCE(sum(byte_size),0) FROM media_assets WHERE owner_id=? AND state IN ('present','quarantined')", (self.owner,)).fetchone()[0]

    def reserved_bytes(self):
        return self.db.execute("SELECT COALESCE(sum(max_bytes),0) FROM media_reservations WHERE owner_id=? AND state='reserved'", (self.owner,)).fetchone()[0]
