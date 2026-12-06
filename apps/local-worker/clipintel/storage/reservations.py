"""Durable byte reservations and fenced job leases; resource exhaustion never deletes."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Reservation:
    id: str
    job_id: str
    root_id: str
    max_bytes: int
    state: str
    used_bytes: int = 0


@dataclass(frozen=True)
class JobLease:
    job_id: str
    lease_owner: str
    fence: int
    attempts: int
    lease_until: str
    revision: int
