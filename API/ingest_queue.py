#Redis list that carries consented spam messages from /feedback to the retraining store.
#
#  /feedback --LPUSH--> retrain:ingest --BLMOVE--> retrain:processing --worker--> feedback.message (Postgres)
#                                                         |
#                                                         +-- after MAX_ATTEMPTS failures --> retrain:dead (no message text)
#
#BLMOVE makes the pop reliable: a job stays in retrain:processing until the worker finishes it, so a
#crash mid-job doesn't lose it (worker.py moves leftovers back on startup).
import json
import time

import redis
from sqlalchemy import text

from redis_client import get_redis

QUEUE_KEY = "retrain:ingest"
PROCESSING_KEY = "retrain:processing"
DEAD_KEY = "retrain:dead"
MAX_ATTEMPTS = 5


def enqueue(feedback_id: int, message: str, model_version: str) -> bool:
    """Returns False if Redis isn't configured or reachable; the caller then stores synchronously."""
    r = get_redis()
    if r is None:
        return False
    job = {"feedback_id": feedback_id, "message": message, "model_version": model_version,
           "enqueued_at": time.time(), "attempts": 0}
    try:
        r.lpush(QUEUE_KEY, json.dumps(job))
        return True
    except redis.RedisError as e:
        print(f"[ingest_queue] enqueue failed, storing synchronously: {e!r}", flush=True)
        return False


def store_message(connection, feedback_id: int, message: str) -> bool:
    """Writes the message onto its feedback row only if the privacy rules STILL hold at write time:
    labelled spam, device currently opted in, the feedback was given during the current opt-in period,
    and the user hasn't deleted their stored data since. A message that was queued before an opt-out
    or a delete is therefore dropped, never stored. Returns True if stored."""
    result = connection.execute(text("""
        UPDATE feedback f SET message = :message
        FROM prediction p, consent c
        WHERE f.id = :feedback_id
          AND p.id = f.prediction_id
          AND c.device_id = p.device_id
          AND f.actual = 'spam'
          AND f.message IS NULL
          AND c.opt_in
          AND c.opted_in_at IS NOT NULL AND f."timestamp" >= c.opted_in_at
          AND (c.data_deleted_at IS NULL OR f."timestamp" > c.data_deleted_at)
    """), {"feedback_id": feedback_id, "message": message})
    return result.rowcount == 1
