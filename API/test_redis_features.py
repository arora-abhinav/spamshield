#Integration tests for the Redis ingest queue + worker and the semantic cache.
#Needs a real Redis 8 (search module) and Postgres; skipped when REDIS_URL isn't set:
#  REDIS_URL=redis://localhost:6379/0 CONNECTION_STRING=... SECRET_KEY=... pytest test_redis_features.py
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pytest

if not os.getenv("REDIS_URL"):
    pytest.skip("REDIS_URL not set", allow_module_level=True)

from fastapi.testclient import TestClient
from sqlalchemy import text

import ingest_queue
import semantic_cache
import worker
from database import engine
from main import app
from rate_limiter import limiter
from redis_client import get_redis

limiter.enabled = False
client = TestClient(app)

def post_text(path, body, headers):
    """Raw-text body sent the way the Android app sends it (text/plain)."""
    return client.post(path, content=body, headers={**headers, "Content-Type": "text/plain"})
r = get_redis()
SPAM = "URGENT: your bank account is suspended, verify your identity at secure-bank-verify.example now"


def register():
    data = client.get("/register").json()
    return {"Authorization": f"Bearer {data['access_token']}"}


def submit_spam_feedback(headers):
    pred = post_text("/predict", SPAM, headers).json()
    r_ = client.post("/feedback", json={"prediction_id": pred["Prediction ID"], "actual": "spam", "message": SPAM},
                     headers=headers)
    assert r_.status_code == 200
    with engine.connect() as c:
        return c.execute(text("SELECT id FROM feedback WHERE prediction_id = :p"), {"p": pred["Prediction ID"]}).scalar()


def stored_message(feedback_id):
    with engine.connect() as c:
        return c.execute(text("SELECT message FROM feedback WHERE id = :id"), {"id": feedback_id}).scalar()


def run_worker_once():
    raw = r.blmove(ingest_queue.QUEUE_KEY, ingest_queue.PROCESSING_KEY, 1, "RIGHT", "LEFT")
    assert raw is not None, "expected a queued job"
    worker.process(r, raw)


@pytest.fixture(autouse=True)
def clean_queue():
    r.delete(ingest_queue.QUEUE_KEY, ingest_queue.PROCESSING_KEY, ingest_queue.DEAD_KEY)
    yield


def test_consented_spam_goes_through_queue():
    headers = register()
    client.post("/allow_messages/true", headers=headers)
    feedback_id = submit_spam_feedback(headers)
    assert stored_message(feedback_id) is None          # not written synchronously
    assert r.llen(ingest_queue.QUEUE_KEY) == 1
    run_worker_once()
    assert stored_message(feedback_id) == SPAM
    assert r.llen(ingest_queue.PROCESSING_KEY) == 0


def test_not_consented_never_queued():
    headers = register()
    submit_spam_feedback(headers)
    assert r.llen(ingest_queue.QUEUE_KEY) == 0


def test_delete_while_queued_drops_message():
    headers = register()
    client.post("/allow_messages/true", headers=headers)
    feedback_id = submit_spam_feedback(headers)
    client.delete("/delete_stored_spam", headers=headers)
    run_worker_once()
    assert stored_message(feedback_id) is None


def test_opt_out_while_queued_drops_message():
    headers = register()
    client.post("/allow_messages/true", headers=headers)
    feedback_id = submit_spam_feedback(headers)
    client.delete("/opt_out", headers=headers)
    run_worker_once()
    assert stored_message(feedback_id) is None


def test_opt_out_then_back_in_does_not_revive_old_message():
    headers = register()
    client.post("/allow_messages/true", headers=headers)
    feedback_id = submit_spam_feedback(headers)
    client.delete("/opt_out", headers=headers)
    client.post("/allow_messages/true", headers=headers)
    run_worker_once()
    assert stored_message(feedback_id) is None


def test_crash_recovery_requeues_processing_jobs():
    r.lpush(ingest_queue.PROCESSING_KEY, b'{"feedback_id": 1, "message": "x"}')
    worker.recover(r)
    assert r.llen(ingest_queue.PROCESSING_KEY) == 0
    assert r.llen(ingest_queue.QUEUE_KEY) == 1


def test_malformed_job_dead_lettered_without_text():
    r.lpush(ingest_queue.QUEUE_KEY, b"not json")
    run_worker_once()
    assert r.llen(ingest_queue.DEAD_KEY) == 1
    assert b"not json" not in r.lindex(ingest_queue.DEAD_KEY, 0)


def test_semantic_cache_hit_on_predict():
    message = "WINNER!! You have won a 1000 pound prize, call 09061701461 to claim before midnight"
    semantic_cache.add_entries([message], ["spam"], [0.9991], source="test")
    headers = register()
    body = post_text("/predict", "  winner!! you have won a 1000 pound prize, call 09061701461 to claim before midnight ",
                     headers).json()
    assert body["Source"] == "semantic_cache"
    assert body["Classification"] == "spam" and body["Confidence"] == 0.9991
    assert body["Model Version"] == "v1"
    assert isinstance(body["Prediction ID"], int)      # still recorded for stats/feedback


def test_unrelated_message_uses_model():
    headers = register()
    body = post_text("/predict", "Running 10 minutes late, save me a seat", headers).json()
    assert body["Source"] == "model"


def test_batch_mixes_cache_and_model():
    message = "Your parcel is held at customs, pay the 2.99 release fee at parcel-release.example"
    semantic_cache.add_entries([message], ["spam"], [0.97], source="test")
    headers = register()
    body = client.post("/predict-multiple", json=[message, "See you at dinner"], headers=headers).json()
    sources = [p["Source"] for p in body["Batch Predictions"]]
    assert sources == ["semantic_cache", "model"]
