"""
Copy tt-ranker's data from Upstash into the Postgres store (kv_pg), once.

    python scripts/migrate_upstash_to_postgres.py [--dry-run] [--force]

Needs both stores configured: KV_REST_API_URL / KV_REST_API_TOKEN (or the
UPSTASH_REDIS_REST_* pair) and DATABASE_URL. Run it while nothing writes to
either store (the box's tt-ranker-deploy cutover stops the app first).

Copies every key starting with "tt:" with its type (string, hash, set, list)
and its TTL; the Upstash database is shared with pr-raiser, whose keys are left
alone. Everything is written in one transaction, then read back from Postgres
and compared with Upstash, key by key; any difference aborts with a non-zero
exit. Refuses to run when Postgres already holds tt: keys (that data would be
newer than Upstash's), unless --force. Upstash is only read: it stays as is.
"""
import math
import os
import re
import sys
from collections import Counter

sys.path.insert(0, __file__.rsplit("/scripts/", 1)[0])

import kv     # noqa: E402
import kv_pg  # noqa: E402

OWN = re.compile(r"^tt:")
BATCH = 300


def upstash(cmds):
    """Results of a batch of commands on Upstash, in batches of BATCH."""
    out = []
    for i in range(0, len(cmds), BATCH):
        body = kv._upstash_post("/pipeline", [[str(c) for c in cmd] for cmd in cmds[i:i + BATCH]], 60)
        for entry in body:
            if "error" in entry:
                raise RuntimeError(f"upstash: {entry['error']}")
            out.append(entry.get("result"))
    return out


def read_upstash():
    """{key: (type, value, ttl_ms or None)} for every tt: key, plus a count of other keys."""
    keys, cursor = set(), "0"
    while True:
        cursor, batch = kv._upstash_post("", ["SCAN", cursor, "COUNT", "1000"], 30)["result"]
        keys.update(batch)
        if str(cursor) == "0":
            break
    own = sorted(k for k in keys if OWN.match(k))
    meta = upstash([cmd for k in own for cmd in (["TYPE", k], ["PTTL", k])])
    kinds, ttls = dict(zip(own, meta[0::2])), dict(zip(own, meta[1::2]))
    readers = {"string": lambda k: ["GET", k], "hash": lambda k: ["HGETALL", k],
               "set": lambda k: ["SMEMBERS", k], "list": lambda k: ["LRANGE", k, 0, -1]}
    unsupported = sorted(k for k in own if kinds[k] not in readers)
    if unsupported:
        raise RuntimeError(f"keys of unsupported types: {[(k, kinds[k]) for k in unsupported][:5]}")
    values = dict(zip(own, upstash([readers[kinds[k]](k) for k in own])))
    data = {k: (kinds[k], values[k], int(ttls[k]) if ttls[k] is not None and int(ttls[k]) > 0 else None)
            for k in own}
    return data, len(keys) - len(own)


def write_commands(data):
    cmds = []
    for k, (kind, value, ttl_ms) in data.items():
        if kind == "string":
            cmds.append(["SET", k, value] + (["PX", ttl_ms] if ttl_ms else []))
            continue
        if kind == "hash" and value:
            cmds.append(["HSET", k, *value])                 # HGETALL's flat [f, v, ...]
        elif kind == "set" and value:
            cmds.append(["SADD", k, *value])
        elif kind == "list" and value:
            cmds.append(["LPUSH", k, *reversed(value)])      # pushes the tail first: same order back
        else:
            continue                                         # an empty container does not exist in Redis
        if ttl_ms:
            cmds.append(["EXPIRE", k, math.ceil(ttl_ms / 1000)])
    return cmds


def normalized(kind, value):
    if kind == "hash":
        value = value or []
        return dict(zip(value[0::2], value[1::2]))
    if kind == "set":
        return sorted(value or [])
    return value


def verify(data, conn):
    """Keys whose type or value differ in Postgres (empty when the copy is exact)."""
    keys = sorted(data)
    readers = {"string": lambda k: ["GET", k], "hash": lambda k: ["HGETALL", k],
               "set": lambda k: ["SMEMBERS", k], "list": lambda k: ["LRANGE", k, 0, -1]}
    got_types = []
    for i in range(0, len(keys), BATCH):
        got_types += kv_pg.execute([["TYPE", k] for k in keys[i:i + BATCH]], conn=conn)
    got_values = []
    for i in range(0, len(keys), BATCH):
        got_values += kv_pg.execute([readers[data[k][0]](k) for k in keys[i:i + BATCH]], conn=conn)
    bad = []
    for k, kind_pg, value_pg in zip(keys, got_types, got_values):
        kind, value, _ = data[k]
        if kind_pg != kind or normalized(kind, value_pg) != normalized(kind, value):
            bad.append(k)
    return bad


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    dry, force = "--dry-run" in argv, "--force" in argv
    url, token = kv._config()
    if not (url and token) or not os.environ.get("DATABASE_URL"):
        print("needs both Upstash (KV_REST_API_URL/TOKEN) and DATABASE_URL", file=sys.stderr)
        return 2
    data, others = read_upstash()
    print(f"upstash: {len(data)} tt: keys {dict(Counter(kind for kind, _, _ in data.values()))}, "
          f"{sum(1 for _, _, t in data.values() if t)} with a TTL; {others} other keys left alone")
    cmds = write_commands(data)
    if dry:
        print(f"dry run: would write {len(cmds)} commands")
        return 0
    with kv_pg._get_pool().connection() as conn:
        kv_pg.install(conn)
        existing = kv_pg.execute([["SCAN", "0", "MATCH", "tt:*"]], conn=conn)[0][1]
        if existing and not force:
            print(f"postgres already holds {len(existing)} tt: keys; not overwriting them (--force to)",
                  file=sys.stderr)
            return 1
        with conn.transaction():
            for i in range(0, len(cmds), BATCH):
                kv_pg.execute(cmds[i:i + BATCH], conn=conn)
            bad = verify(data, conn)
            if bad:
                raise SystemExit(f"{len(bad)} keys differ after the copy, e.g. {bad[:5]}; rolled back")
    print(f"copied {len(data)} keys ({len(cmds)} commands); every key read back identical")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        kv_pg.close()
