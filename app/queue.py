from typing import Any

import redis
from rq import Queue
from rq.job import Job

from .config import settings
from .log import get_log_context


class CorrelatedQueue(Queue):
    """RQ Queue that propagates active correlation IDs into job metadata."""

    def enqueue_call(self, *args: Any, **kwargs: Any) -> Job:
        request_id = get_log_context().get('request_id')
        if request_id:
            meta = dict(kwargs.get('meta') or {})
            meta.setdefault('request_id', request_id)
            kwargs['meta'] = meta
        return super().enqueue_call(*args, **kwargs)


redis_conn = redis.from_url(settings.redis_url)

light_queue = CorrelatedQueue('light', connection=redis_conn)
heavy_queue = CorrelatedQueue('heavy', connection=redis_conn)
