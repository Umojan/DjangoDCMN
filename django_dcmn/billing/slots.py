"""At most two billing tasks at once on the shared worker (DESIGN §4.3)."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from django.conf import settings
from django.core.cache import cache

KEYS = ('billing:slot:1', 'billing:slot:2')
NO_SLOT_WAIT_S = 5
TTL_S = 125   # longer than the longest task: a killed worker gives its slot back


@contextmanager
def take() -> Iterator[bool]:
    """False when both slots are busy: the task puts itself back."""
    owner = uuid.uuid4().hex
    key = next((key for key in KEYS if cache.add(key, owner, TTL_S)), None)
    try:
        yield key is not None
    finally:
        if key is not None and cache.get(key) == owner:
            cache.delete(key)


def put_back(task, *args) -> str:
    """No slot: again in 5 s. Eager Celery ignores the countdown and would never end, so the tick has to find it."""
    if not getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', False):
        task.apply_async(args, countdown=NO_SLOT_WAIT_S)
    return 'no_slot'
