"""Durable byte reservations; resource exhaustion never authorizes deletion."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Reservation:
    id: str
    job_id: str
    root_id: str
    max_bytes: int
    state: str
