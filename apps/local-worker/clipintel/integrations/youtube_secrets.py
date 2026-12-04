"""One-process YouTube key references; no files, environment or DPAPI fallback."""
from dataclasses import dataclass, field
import re
import threading
from uuid import uuid4

from .secrets import CredentialError


@dataclass(frozen=True)
class YouTubeCredentials:
    api_key: str = field(repr=False)
    project_reference: str
    generation: str


class MemoryYouTubeKeyStore:
    def __init__(self):
        self._lock = threading.RLock()
        self._credentials = None

    def status(self):
        with self._lock:
            value = self._credentials
            return {'configured': value is not None,
                    'generation': value.generation if value is not None else None,
                    'state': 'memory' if value is not None else 'missing',
                    'project_reference': value.project_reference if value is not None else None}

    def store_key(self, api_key, project_reference):
        if (not isinstance(api_key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,256}', api_key)
                or not isinstance(project_reference, str)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}', project_reference)
                or api_key in project_reference):
            raise CredentialError('Provide a valid YouTube API key and nonsecret project reference locally.')
        with self._lock:
            self._credentials = YouTubeCredentials(api_key, project_reference, uuid4().hex)
            return self.status()

    def load_key(self):
        with self._lock:
            if self._credentials is None:
                raise CredentialError('Enter the YouTube API key privately for this session.')
            return self._credentials

    def clear(self):
        with self._lock:
            self._credentials = None

    def generation_guard(self):
        """Fence final publication/commit with clear or replacement; no I/O here."""
        return self._lock
