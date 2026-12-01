import os
import redis

#One shared connection pool for the queue and the semantic cache.
#Returns None when REDIS_URL isn't set (local dev, tests) so callers can fall back gracefully.
#decode_responses stays False because the semantic cache stores raw float32 embedding bytes
_client = None

def get_redis():
    global _client
    if _client is None:
        url = os.getenv("REDIS_URL")
        if not url:
            return None
        _client = redis.Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2, health_check_interval=30)
    return _client
