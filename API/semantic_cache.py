#Semantic cache: known-spam messages stored as Redis hashes with a MiniLM embedding, searched with an
#HNSW vector index. A new message reuses a cached answer only if it is near-identical in meaning
#(cosine similarity >= SEMANTIC_CACHE_THRESHOLD) AND the entry was produced by the current model version.
#
#Every function here fails open: if Redis is down, the search module is missing, or the embedding model
#can't load, callers just get "no hit" and fall through to the classifier.
import hashlib
import os
import threading
import time

import numpy as np
import redis
from redis.commands.search.field import NumericField, TagField, TextField, VectorField
from redis.commands.search.query import Query
try:
    from redis.commands.search.index_definition import IndexDefinition, IndexType
except ImportError:  #redis-py < 6
    from redis.commands.search.indexDefinition import IndexDefinition, IndexType

from classifier_model import MODEL_VERSION
from redis_client import get_redis

ENABLED = os.getenv("SEMANTIC_CACHE_ENABLED", "true").lower() == "true"
THRESHOLD = float(os.getenv("SEMANTIC_CACHE_THRESHOLD", "0.95"))
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2")

INDEX_NAME = "idx:semcache"
KEY_PREFIX = "semcache:"

_model = None
_model_lock = threading.Lock()
_index_ready = False
#Set permanently when the Redis server has no search module (e.g. plain Redis 7): retrying won't help
_unsupported = False


def _log(msg):
    print(f"[semantic_cache] {msg}", flush=True)


def normalize(text: str) -> str:
    #MiniLM is uncased, so the exact-match key ignores case and whitespace differences too
    return " ".join(text.lower().split())


def message_key(text: str, model_version: str = MODEL_VERSION) -> str:
    digest = hashlib.sha256(normalize(text).encode()).hexdigest()
    return f"{KEY_PREFIX}{model_version}:{digest}"


def _escape_tag(value: str) -> str:
    #TAG query syntax treats punctuation (e.g. the dot in "v1.1") as a separator unless escaped
    return "".join(c if c.isalnum() or c == "_" else "\\" + c for c in value)


def get_model():
    global _model
    if _model is None:
        with _model_lock:
            if _model is None:
                from sentence_transformers import SentenceTransformer  #heavy import: only when used
                _model = SentenceTransformer(EMBEDDING_MODEL, device="cpu")
                _log(f"loaded {EMBEDDING_MODEL} (dim {_model.get_embedding_dimension()})")
    return _model


def embed(texts):
    #Normalized vectors, so cosine distance in the index is exactly 1 - dot product
    vectors = get_model().encode(texts, batch_size=64, normalize_embeddings=True, convert_to_numpy=True)
    return vectors.astype(np.float32)


def ensure_index(r) -> bool:
    global _index_ready, _unsupported
    if _index_ready:
        return True
    if _unsupported:
        return False
    try:
        #FT._LIST instead of parsing FT.INFO's "missing index" error, whose wording varies by version
        existing = {name.decode() if isinstance(name, bytes) else name for name in r.execute_command("FT._LIST")}
    except redis.ResponseError as e:
        if "unknown command" in str(e).lower():
            _unsupported = True
            _log("Redis has no search module (needs Redis 8 or Redis Stack); semantic cache disabled")
            return False
        raise
    if INDEX_NAME in existing:
        _index_ready = True
        return True
    dim = get_model().get_embedding_dimension()
    schema = (
        TagField("model_version"),
        TagField("classification"),
        TextField("text", no_stem=True),
        NumericField("created_at"),
        VectorField("embedding", "HNSW", {
            "TYPE": "FLOAT32",
            "DIM": dim,
            "DISTANCE_METRIC": "COSINE",
            "M": 16,
            "EF_CONSTRUCTION": 200,
        }),
    )
    try:
        r.ft(INDEX_NAME).create_index(schema, definition=IndexDefinition(prefix=[KEY_PREFIX], index_type=IndexType.HASH))
        _log(f"created index {INDEX_NAME} (HNSW, cosine, dim {dim})")
    except redis.ResponseError as e:
        if "already exists" not in str(e).lower():  #another process created it first
            raise
    _index_ready = True
    return True


def _available():
    if not ENABLED or _unsupported:
        return None
    r = get_redis()
    if r is None:
        return None
    return r if ensure_index(r) else None


def lookup_many(messages):
    """Returns one entry per message: None on a miss, otherwise
    {"Classification", "Confidence", "Similarity", "Model Version"}."""
    results = [None] * len(messages)
    if not messages:
        return results
    try:
        r = _available()
        if r is None:
            return results

        #1. Exact match by key: no embedding needed
        pipe = r.pipeline(transaction=False)
        for m in messages:
            pipe.hmget(message_key(m), "classification", "confidence")
        for i, (classification, confidence) in enumerate(pipe.execute()):
            if classification is not None:
                results[i] = _hit(classification, confidence, 1.0)

        #2. Nearest neighbour over HNSW for the rest, restricted to the current model version
        misses = [i for i, hit in enumerate(results) if hit is None]
        if not misses:
            return results
        vectors = embed([messages[i] for i in misses])
        query = (
            Query(f"(@model_version:{{{_escape_tag(MODEL_VERSION)}}})=>[KNN 1 @embedding $vec AS distance]")
            .sort_by("distance")
            .return_fields("classification", "confidence", "distance")
            .dialect(2)
        )
        for i, vector in zip(misses, vectors):
            docs = r.ft(INDEX_NAME).search(query, query_params={"vec": vector.tobytes()}).docs
            if not docs:
                continue
            similarity = 1.0 - float(docs[0].distance)
            if similarity >= THRESHOLD:
                results[i] = _hit(docs[0].classification, docs[0].confidence, similarity)
        return results
    except Exception as e:
        _log(f"lookup failed, falling back to classifier: {e!r}")
        return [None] * len(messages)


def _hit(classification, confidence, similarity):
    if isinstance(classification, bytes):
        classification = classification.decode()
    return {
        "Classification": classification,
        "Confidence": round(float(confidence), 4),
        "Similarity": round(similarity, 4),
        "Model Version": MODEL_VERSION,
    }


def add_entries(messages, classifications, confidences, source="seed"):
    """Embeds and stores messages as cache entries for the current model version. Returns the count written."""
    r = get_redis()
    if r is None:
        raise RuntimeError("REDIS_URL is not set")
    if not ensure_index(r):
        raise RuntimeError("Redis has no search module; use Redis 8 or Redis Stack")
    vectors = embed(messages)
    now = int(time.time())
    pipe = r.pipeline(transaction=False)
    for text, classification, confidence, vector in zip(messages, classifications, confidences, vectors):
        pipe.hset(message_key(text), mapping={
            "text": text,
            "embedding": vector.tobytes(),
            "classification": classification,
            "confidence": confidence,
            "model_version": MODEL_VERSION,
            "source": source,
            "created_at": now,
        })
    pipe.execute()
    return len(messages)


def warm_up():
    #Called in a background thread at API startup so the first /predict doesn't pay the model load
    try:
        if _available() is not None:
            embed(["warm up"])
            _log("ready")
    except Exception as e:
        _log(f"warm-up failed (cache stays off until Redis is reachable): {e!r}")
