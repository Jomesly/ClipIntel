"""Media resource admission serialized by the existing SQLite transaction."""
from pathlib import Path
import shutil
from uuid import UUID, uuid4

from clipintel.discovery.store import DiscoveryStore
from clipintel.storage.inventory import MediaInventory
from clipintel.storage.paths import InspectedRoot
from clipintel.storage.reservations import Reservation


class MediaStore:
    def __init__(self, store, root_id, *, media_budget_bytes=50_000_000_000,
                 os_headroom_bytes=20_000_000_000, free_bytes=None):
        if type(media_budget_bytes) is not int or media_budget_bytes <= 0 or type(os_headroom_bytes) is not int or os_headroom_bytes < 0:
            raise ValueError('Invalid media budget')
        self.store, self.db, self.owner = store, store.conn, store.owner_id
        self.root_id = str(UUID(str(root_id)))
        self.budget, self.headroom = media_budget_bytes, os_headroom_bytes
        self.free = free_bytes or (lambda path:shutil.disk_usage(path).free)
        self.inventory = MediaInventory(store)

    def reserve(self, job_id, max_bytes, expected_revision) -> Reservation:
        job_id = str(UUID(str(job_id)))
        if type(max_bytes) is not int or not 0 < max_bytes < 2**63 or type(expected_revision) is not int:
            raise ValueError('Invalid reservation')
        with self.store.transaction():
            job = self.db.execute('SELECT * FROM media_jobs WHERE owner_id=? AND id=?',(self.owner,job_id)).fetchone()
            root = self.db.execute('SELECT * FROM media_roots WHERE owner_id=? AND id=?',(self.owner,self.root_id)).fetchone()
            if job is None or root is None or job['revision'] != expected_revision or job['state'] not in ('queued','running','paused'):
                raise ValueError('Media job/root revision is unavailable')
            inspected = InspectedRoot(Path(root['root_path']),root['root_identity'])
            inspected.revalidate()
            row = self.db.execute('SELECT * FROM media_reservations WHERE owner_id=? AND job_id=?',(self.owner,job_id)).fetchone()
            if row:
                if row['max_bytes'] != max_bytes or row['root_id'] != self.root_id or row['state'] != 'reserved':
                    raise ValueError('Reservation input/state conflict')
                return Reservation(row['id'],job_id,self.root_id,max_bytes,row['state'])
            if self.inventory.stored_bytes()+self.inventory.reserved_bytes()+max_bytes > self.budget:
                raise ValueError('Media budget exhausted; intake paused')
            volume = inspected.path.stat().st_dev
            volume_reserved = 0
            for other in self.db.execute("SELECT r.root_path,r.root_identity,COALESCE(sum(x.max_bytes),0) AS reserved FROM media_roots r JOIN media_reservations x ON x.owner_id=r.owner_id AND x.root_id=r.id WHERE r.owner_id=? AND x.state='reserved' GROUP BY r.id", (self.owner,)):
                other_root = InspectedRoot(Path(other['root_path']),other['root_identity'])
                other_root.revalidate()
                if other_root.path.stat().st_dev == volume:
                    volume_reserved += other['reserved']
            free = self.free(inspected.path)
            if type(free) is not int or free < self.headroom+volume_reserved+max_bytes:
                raise ValueError('Disk headroom exhausted; intake paused')
            DiscoveryStore(self.store).capacity(reservation=65_536)
            reservation = str(uuid4())
            self.db.execute('INSERT INTO media_reservations(id,owner_id,job_id,root_id,max_bytes) VALUES(?,?,?,?,?)',(reservation,self.owner,job_id,self.root_id,max_bytes))
            return Reservation(reservation,job_id,self.root_id,max_bytes,'reserved')
