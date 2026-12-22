"""The Postgres store (kv_pg) on its own: Redis semantics the in-memory model in
fake_kv.py does not cover (TTLs, LREM counts, negative indexes, SET options,
racing claims, all-or-nothing batches), and kv.py routing to it.

Needs a real Postgres: set TEST_DATABASE_URL (CI runs a postgres service). With
it set, the rest of the suite also runs every command against kv_pg through
fake_kv.py's differential mode.
"""
import os
import threading
import uuid

import pytest
import requests

import kv
import kv_pg

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DB, reason="set TEST_DATABASE_URL to run the Postgres store tests")


@pytest.fixture(autouse=True)
def store(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", TEST_DB)
    monkeypatch.setenv("TT_DB_SCHEMA", "t_" + uuid.uuid4().hex[:12])
    kv_pg._reset_for_tests()
    yield
    try:
        with kv_pg._get_pool().connection() as c:
            c.execute(f'DROP SCHEMA IF EXISTS "{kv_pg.schema()}" CASCADE')
    finally:
        kv_pg._reset_for_tests()


def run(*cmds):
    return kv_pg.execute(list(cmds))


def expire_now(key):
    with kv_pg._get_pool().connection() as c:
        c.execute(f'UPDATE "{kv_pg.schema()}".kv_expiry SET expires_at = now() - interval \'1 second\' '
                  'WHERE key = %s', (key,))


def test_kv_routes_through_postgres_in_upstash_shapes(monkeypatch):
    with pytest.MonkeyPatch.context() as m:   # the conftest's fake Upstash pair stays set
        assert kv.backend() == "postgres"
        m.setenv("TT_STORE", "upstash")
        assert kv.backend() == "upstash"
    kv.hset_many("tt:p:U1", {"rating": 1500, "name": "Asha"})
    assert kv.hgetall("tt:p:U1") == {"rating": "1500", "name": "Asha"}
    assert kv.pipeline([["HINCRBY", "tt:p:U1", "rating", 12], ["HGET", "tt:p:U1", "rating"]]) == [1512, "1512"]
    assert kv.set_("tt:claim", "1", ex=60, nx=True) == "OK"
    assert kv.set_("tt:claim", "1", ex=60, nx=True) is None
    assert kv.mget(["tt:claim", "tt:p:U1", "missing"]) == ["1", None, None]   # a hash is not a string
    assert kv.scan("tt:*") == ["tt:claim", "tt:p:U1"]


def test_set_options_and_ttl():
    assert run(["SET", "a", "1", "EX", "100"], ["TTL", "a"]) == ["OK", 100]
    assert run(["SET", "a", "2", "KEEPTTL"], ["TTL", "a"]) == ["OK", 100]
    assert run(["SET", "a", "3"], ["TTL", "a"]) == ["OK", -1]               # a plain SET drops the TTL
    assert run(["SET", "b", "x", "XX"], ["GET", "b"]) == [None, None]
    assert run(["SET", "a", "4", "XX"], ["GET", "a"]) == ["OK", "4"]
    assert run(["TTL", "nope"], ["TYPE", "a"], ["TYPE", "nope"]) == [-2, "string", "none"]
    run(["HSET", "h", "f", "v"])
    assert run(["SET", "h", "s"], ["TYPE", "h"], ["HGETALL", "h"]) == ["OK", "string", []]  # SET replaces any type


def test_expired_keys_read_as_absent_and_can_be_claimed_again():
    run(["SET", "s", "v", "EX", "60"], ["HSET", "h", "f", "v"], ["EXPIRE", "h", "60"],
        ["SADD", "claims", "m"], ["EXPIRE", "claims", "60"])
    for k in ("s", "h", "claims"):
        expire_now(k)
    assert run(["GET", "s"], ["HGETALL", "h"], ["SMEMBERS", "claims"], ["EXISTS", "s", "h", "claims"]) == \
        [None, [], [], 0]
    assert run(["SET", "s", "w", "NX"]) == ["OK"]
    assert run(["SADD", "claims", "m"], ["TTL", "claims"]) == [1, -1]       # a fresh key, no old TTL
    assert run(["EXPIRE", "missing", "10"]) == [0]


def test_emptied_keys_stop_existing_ttl_included():
    run(["SADD", "s", "a"], ["EXPIRE", "s", "100"], ["SREM", "s", "a"])
    assert run(["EXISTS", "s"], ["TTL", "s"]) == [0, -2]
    run(["SADD", "s", "b"])
    assert run(["TTL", "s"]) == [-1]


def test_counters():
    assert run(["INCR", "c"], ["INCR", "c"], ["INCRBY", "c", "5"], ["GET", "c"]) == [1, 2, 7, "7"]
    assert run(["HINCRBY", "h", "n", "-3"], ["HINCRBY", "h", "n", "10"]) == [-3, 7]
    run(["SET", "word", "abc"])
    with pytest.raises(requests.RequestException):
        run(["INCR", "word"])


def test_hashes():
    assert run(["HSET", "h", "a", "1", "b", "2"], ["HSET", "h", "a", "9", "c", "3"]) == [2, 1]
    assert run(["HSETNX", "h", "a", "x"], ["HSETNX", "h", "d", "4"]) == [0, 1]
    assert run(["HMGET", "h", "a", "zz", "d"], ["HLEN", "h"]) == [["9", None, "4"], 4]
    assert run(["HDEL", "h", "a", "zz"], ["HGET", "h", "a"]) == [1, None]
    with pytest.raises(requests.RequestException):
        run(["HSET", "h", "odd"])


def test_lists_follow_redis():
    assert run(["LPUSH", "l", "a", "b", "c"], ["LRANGE", "l", "0", "-1"]) == [3, ["c", "b", "a"]]
    run(["LPUSH", "l", "b", "x"])                                            # x b c b a
    assert run(["LRANGE", "l", "-2", "-1"], ["LRANGE", "l", "1", "100"], ["LRANGE", "l", "3", "1"]) == \
        [["b", "a"], ["b", "c", "b", "a"], []]
    assert run(["LREM", "l", "1", "b"], ["LRANGE", "l", "0", "-1"]) == [1, ["x", "c", "b", "a"]]
    run(["LPUSH", "l", "a"])                                                 # a x c b a
    assert run(["LREM", "l", "-1", "a"], ["LRANGE", "l", "0", "-1"]) == [1, ["a", "x", "c", "b"]]
    assert run(["LREM", "l", "0", "nope"], ["LLEN", "l"]) == [0, 4]
    assert run(["LTRIM", "l", "0", "1"], ["LRANGE", "l", "0", "-1"]) == ["OK", ["a", "x"]]
    assert run(["LTRIM", "l", "5", "9"], ["EXISTS", "l"]) == ["OK", 0]


def test_scan_matches_literally_apart_from_star():
    run(["SET", "tt:a_b", "1"], ["SET", "tt:aXb", "1"], ["SET", "tt:100%", "1"], ["SET", "pr:x", "1"])
    assert run(["SCAN", "0", "MATCH", "tt:a_b", "COUNT", "10"]) == [["0", ["tt:a_b"]]]
    assert run(["SCAN", "0", "MATCH", "tt:*"]) == [["0", ["tt:100%", "tt:aXb", "tt:a_b"]]]  # byte order
    assert run(["DEL", "tt:a_b", "tt:a_b", "missing"]) == [1]


def test_a_failing_batch_writes_nothing():
    with pytest.raises(requests.RequestException):
        run(["SET", "x", "1"], ["HSET", "h", "f", "v"], ["NOPE"])
    assert run(["EXISTS", "x", "h"]) == [0]


def _race(n, cmd):
    out, gate = [], threading.Barrier(n)

    def go():
        gate.wait()
        out.append(run(cmd)[0])
    threads = [threading.Thread(target=go) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return sorted(out, key=str)


def test_racing_claims_have_one_winner():
    assert _race(6, ["SET", "claim", "me", "NX", "EX", "60"]).count("OK") == 1
    assert sorted(_race(6, ["SADD", "set", "m"])) == [0, 0, 0, 0, 0, 1]
    run(["SADD", "pending", "match1"])
    assert sorted(_race(6, ["SREM", "pending", "match1"])) == [0, 0, 0, 0, 0, 1]
    _race(6, ["HINCRBY", "h", "n", "1"])
    _race(6, ["LPUSH", "l", "v"])
    assert run(["HGET", "h", "n"], ["LLEN", "l"]) == ["6", 6]


def test_batches_touching_the_same_keys_in_another_order_do_not_block_each_other():
    """Two matches saved at the same moment, with the same players on other sides."""
    kv_pg.execute([["SET", "gone", "x", "PX", "1"], ["HSET", "p1", "n", "0"], ["HSET", "p2", "n", "0"]])
    errors, gate = [], threading.Barrier(4)

    def save(keys):
        gate.wait()
        try:
            for _ in range(25):
                kv_pg.execute([cmd for k in keys for cmd in (["LPUSH", f"hist:{k}", "m"], ["HINCRBY", k, "n", "1"])])
                kv_pg.execute([["GET", "gone"], ["LRANGE", "hist:p1", "0", "-1"]])
        except kv_pg.KVError as e:
            errors.append(str(e))
    threads = [threading.Thread(target=save, args=(keys,)) for keys in (["p1", "p2"], ["p2", "p1"]) * 2]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert kv_pg.execute([["HGET", "p1", "n"], ["HGET", "p2", "n"], ["LLEN", "hist:p1"]]) == ["100", "100", 100]



def test_dropped_connections_are_retried_only_for_reads(monkeypatch):
    import psycopg
    calls = []

    class Down:
        def connection(self):
            calls.append(1)
            raise psycopg.OperationalError("server closed the connection")
    with monkeypatch.context() as m:                     # undone before the schema is dropped
        m.setattr(kv_pg, "_get_pool", lambda: Down())
        with pytest.raises(requests.RequestException):
            run(["GET", "a"])
        assert len(calls) == 2
        calls.clear()
        with pytest.raises(requests.RequestException):
            run(["INCR", "a"])
        assert len(calls) == 1


# --- the one-time copy from Upstash -------------------------------------------

def test_upstash_copy_is_exact_and_runs_once(monkeypatch, capsys):
    import importlib.util
    from tests.fake_kv import FakeRedis
    spec = importlib.util.spec_from_file_location("migrate", "scripts/migrate_upstash_to_postgres.py")
    migrate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migrate)

    up = FakeRedis(diff=False)                  # stands in for Upstash
    up.data.update({
        "tt:p:U1": {"rating": "1512", "name": "Asha"},
        "tt:wk:2026-50": {"U1": "3"},
        "tt:players": {"U1", "U2"},
        "tt:history:U1": ["m3", "m2", "m1"],
        "tt:claim:abc": "1",
        "tt:seq": "41",
        "prwatch:a/b#1": {"U9": ""},            # pr-raiser's: never copied
    })
    up.ttl["tt:claim:abc"] = 3600
    monkeypatch.setattr(kv, "_upstash_post", up.post)

    assert migrate.main(["--dry-run"]) == 0
    assert run(["EXISTS", "tt:p:U1"]) == [0]
    assert migrate.main([]) == 0
    assert "every key read back identical" in capsys.readouterr().out
    assert run(["HGETALL", "tt:p:U1"], ["SMEMBERS", "tt:players"], ["LRANGE", "tt:history:U1", "0", "-1"],
               ["GET", "tt:seq"], ["EXISTS", "prwatch:a/b#1"]) == \
        [["name", "Asha", "rating", "1512"], ["U1", "U2"], ["m3", "m2", "m1"], "41", 0]
    assert 3590 <= run(["TTL", "tt:claim:abc"])[0] <= 3600 and run(["TTL", "tt:seq"]) == [-1]
    assert migrate.main([]) == 1                # Postgres has data now: never overwritten
