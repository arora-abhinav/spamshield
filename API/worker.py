#Retraining ingest worker: pops consented spam messages off the Redis queue and stores them in Postgres.
#Run as its own process:  python worker.py   (on Railway: a second service with this as the start command)
#Designed for a single worker instance: on startup it reclaims everything left in retrain:processing.
import json
import signal
import time

import redis

import ingest_queue
from database import engine
from redis_client import get_redis

running = True


def _stop(signum, frame):
    global running
    running = False
    print("[worker] shutting down after current job", flush=True)


def log(msg):
    print(f"[worker] {msg}", flush=True)


def recover(r):
    #Jobs left mid-flight by a crash go back to the front of the queue
    moved = 0
    while r.lmove(ingest_queue.PROCESSING_KEY, ingest_queue.QUEUE_KEY, "RIGHT", "RIGHT") is not None:
        moved += 1
    if moved:
        log(f"recovered {moved} unfinished job(s)")


def process(r, raw: bytes):
    try:
        job = json.loads(raw)
        feedback_id, message = int(job["feedback_id"]), job["message"]
    except (ValueError, KeyError, TypeError) as e:
        log(f"malformed job dropped: {e!r}")
        r.lpush(ingest_queue.DEAD_KEY, json.dumps({"error": "malformed", "at": time.time()}))
        r.lrem(ingest_queue.PROCESSING_KEY, 1, raw)
        return

    try:
        with engine.connect() as connection:
            stored = ingest_queue.store_message(connection, feedback_id, message)
            connection.commit()
        log(f"feedback {feedback_id}: {'stored' if stored else 'skipped (consent withdrawn, data deleted, or not spam)'}")
        r.lrem(ingest_queue.PROCESSING_KEY, 1, raw)
    except Exception as e:
        job["attempts"] = job.get("attempts", 0) + 1
        pipe = r.pipeline(transaction=True)
        if job["attempts"] >= ingest_queue.MAX_ATTEMPTS:
            #The dead-letter entry deliberately drops the message text: nothing is kept that the
            #user's consent/deletion checks haven't approved
            log(f"feedback {feedback_id}: giving up after {job['attempts']} attempts: {e!r}")
            pipe.lpush(ingest_queue.DEAD_KEY, json.dumps({"feedback_id": feedback_id, "error": repr(e), "at": time.time()}))
        else:
            log(f"feedback {feedback_id}: attempt {job['attempts']} failed, requeued: {e!r}")
            pipe.lpush(ingest_queue.QUEUE_KEY, json.dumps(job))
        pipe.lrem(ingest_queue.PROCESSING_KEY, 1, raw)
        pipe.execute()
        time.sleep(min(2 ** job["attempts"], 30))


def main():
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    r = get_redis()
    if r is None:
        raise SystemExit("REDIS_URL is not set")

    backoff = 1
    recovered = False
    log(f"listening on {ingest_queue.QUEUE_KEY}")
    while running:
        try:
            if not recovered:
                recover(r)
                recovered = True
            raw = r.blmove(ingest_queue.QUEUE_KEY, ingest_queue.PROCESSING_KEY, 1, "RIGHT", "LEFT")
            backoff = 1
            if raw is not None:
                process(r, raw)
        except redis.RedisError as e:
            log(f"Redis unavailable ({e!r}), retrying in {backoff}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)


if __name__ == "__main__":
    main()
