from contextlib import suppress
from functools import lru_cache
from uuid import UUID


@lru_cache(maxsize=1)
def enrolled_ids(cohort: str) -> frozenset[str]:
    identifiers = set()
    for entry in cohort.split(","):
        with suppress(ValueError):
            identifiers.add(str(UUID(entry.strip())))
    return frozenset(identifiers)
