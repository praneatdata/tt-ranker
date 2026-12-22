"""
The whole database for tt-ranker: Redis-style commands, kept in Postgres.

The bot speaks Redis (hashes, sets, lists, counters, keys with a TTL). kv_pg.execute()
runs a batch of such commands inside Postgres (DATABASE_URL), in one round trip and one
transaction.

There is no degraded fallback mode — ratings have to live somewhere — so callers check
kv_available() and say so plainly instead.
"""
import os


def kv_available():
    return bool(os.environ.get("DATABASE_URL"))


def _post(path, payload):
    """Run one command (path "") or a batch ("/pipeline", "/multi-exec"). The tests put an
    in-memory Redis in its place (tests/fake_kv.py)."""
    import kv_pg
    if not path:
        return {"result": kv_pg.execute([payload])[0]}
    return [{"result": r} for r in kv_pg.execute(payload)]


def _command(cmd):
    """Run one Redis command (a list like ["HSET", key, field, val]) and return
    its `result`. Raises kv_pg.KVError, a requests.RequestException."""
    return _post("", [str(c) for c in cmd]).get("result")


def pipeline(cmds, atomic=False):
    """Run several commands in one round trip; returns a list of results in order.

    Every batch is one transaction. `atomic=True` says that the caller depends on
    it: nothing may interleave, and no reader may see half of it.
    """
    if not cmds:
        return []
    return [entry.get("result") for entry in
            _post("/multi-exec" if atomic else "/pipeline", [[str(c) for c in cmd] for cmd in cmds])]


MGET_CHUNK = 200   # keys per MGET; keeps one reply comfortably small


def mget(keys):
    """GET many keys as one command per MGET_CHUNK keys, in one round trip.
    Missing keys come back as None, in order, exactly like GET."""
    keys = list(keys)
    if not keys:
        return []
    chunks = [keys[i:i + MGET_CHUNK] for i in range(0, len(keys), MGET_CHUNK)]
    if len(chunks) == 1:
        return _command(["MGET", *chunks[0]]) or []
    out = []
    for part in pipeline([["MGET", *chunk] for chunk in chunks]):
        out += part or []
    return out


# --- strings ---------------------------------------------------------------

def get(key):
    return _command(["GET", key])


def set_(key, value, ex=None, nx=False):
    """SET with optional TTL and NX. Returns None when NX loses the race, which
    is how a caller can claim a key exactly once."""
    cmd = ["SET", key, value]
    if ex:
        cmd += ["EX", int(ex)]
    if nx:
        cmd += ["NX"]
    return _command(cmd)


def incr(key):
    return _command(["INCR", key])


def delete(*keys):
    if not keys:
        return 0
    return _command(["DEL", *keys])


# --- hashes ----------------------------------------------------------------

def hset(key, field, value, nx=False):
    return _command(["HSETNX" if nx else "HSET", key, field, value])


def hget(key, field):
    return _command(["HGET", key, field])


def hmget(key, *fields):
    """Several fields of one hash in one command; None where a field is unset."""
    if not fields:
        return []
    return _command(["HMGET", key, *fields]) or []


def hgetall(key):
    """The hash as a dict (the answer is a flat [f1, v1, f2, v2, …])."""
    return unflatten(_command(["HGETALL", key]))


def unflatten(res):
    """Flat [f1, v1, f2, v2, …] → dict. Exposed because pipelined HGETALLs come
    back in the same shape and need the same treatment."""
    res = res or []
    return {res[i]: res[i + 1] for i in range(0, len(res) - 1, 2)}


def hset_many(key, mapping):
    """Set several hash fields in one round trip."""
    args = []
    for k, v in mapping.items():
        args += [k, v]
    return _command(["HSET", key, *args]) if args else 0


def hincrby(key, field, amount=1):
    """Add to a hash field (creating it at 0 first). Atomic, so concurrent
    confirmations can't lose a count the way read-modify-write would."""
    return _command(["HINCRBY", key, field, amount])


def hdel(key, *fields):
    if not fields:
        return 0
    return _command(["HDEL", key, *fields])


# --- sets ------------------------------------------------------------------

def sadd(key, *members):
    """Add members to a set; returns how many were NEW. That count is what makes
    an atomic claim possible — exactly one racing caller sees 1 for a member."""
    if not members:
        return 0
    return _command(["SADD", key, *members])


def srem(key, *members):
    """Remove members; returns how many were actually there. Like sadd, exactly
    one racing caller sees 1 — which is how a pending match is claimed."""
    if not members:
        return 0
    return _command(["SREM", key, *members])


def smembers(key):
    return _command(["SMEMBERS", key]) or []


def sismember(key, member):
    return bool(_command(["SISMEMBER", key, member]))


# --- lists -----------------------------------------------------------------

def lpush(key, *values):
    if not values:
        return 0
    return _command(["LPUSH", key, *values])


def lrange(key, start=0, stop=-1):
    return _command(["LRANGE", key, start, stop]) or []


def llen(key):
    return int(_command(["LLEN", key]) or 0)


def ltrim(key, start, stop):
    return _command(["LTRIM", key, start, stop])


def lrem(key, value, count=0):
    """Remove `value` from a list — how an undone match leaves the history."""
    return _command(["LREM", key, count, value])


# --- keys ------------------------------------------------------------------

def expire(key, seconds):
    """Give a key a TTL so it cleans itself up instead of living forever."""
    return _command(["EXPIRE", key, int(seconds)])


def scan(match="*", count=200):
    """Every key matching a pattern, following the cursor to the end.

    Only used by the admin reset script.
    """
    keys, cursor = [], "0"
    while True:
        cursor, batch = _command(["SCAN", cursor, "MATCH", match, "COUNT", count])
        keys += batch or []
        if str(cursor) == "0":
            return sorted(set(keys))
