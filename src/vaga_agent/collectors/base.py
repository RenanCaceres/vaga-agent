from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import JobPosting


class BaseCollector(ABC):
    name: str = "base"

    @abstractmethod
    def collect(self) -> list[JobPosting]:
        """Collects candidate job postings without modifying database state."""
        raise NotImplementedError
