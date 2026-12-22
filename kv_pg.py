"""
The Postgres store: the Redis commands kv.py sends, run by Postgres itself.

kv.py builds Redis commands (["HSET", key, field, value], ...) and, on Upstash,
sends them over its REST API. With DATABASE_URL set it sends the same commands
here instead: kv_exec(cmds jsonb) interprets a whole batch inside the database
and answers in Upstash's shapes (strings, integers, null, flat HGETALL arrays),
so nothing above kv._post changes. One batch is one round trip and one
transaction, so a pipeline costs what a single command does, and `atomic`
batches (MULTI/EXEC) need nothing extra. Batches that write take turns on one
lock, as they do in Redis, so two that touch the same keys can't deadlock.

Data model, in schema PR_STORE_SCHEMA (default tt_ranker): one table per Redis
type (kv_string, kv_hash, kv_set, kv_list) plus kv_expiry. A key lives in one
of them. An expired key reads as absent and is purged the next time a command
touches it; an emptied hash, set or list stops existing, TTL included, as in
Redis. Commands: GET SET(EX PX NX XX KEEPTTL) MGET INCR INCRBY DEL EXISTS EXPIRE
TTL PTTL TYPE SCAN HSET HSETNX HGET HMGET HGETALL HINCRBY HDEL HLEN SADD SREM
SMEMBERS SISMEMBER SCARD LPUSH LRANGE LLEN LTRIM LREM PING.
"""
import json
import os
import threading

import requests


class KVError(requests.RequestException):
    """A Postgres store call failed. A RequestException, like every Upstash
    transport error, so callers' existing handlers cover both stores."""


READ_ONLY = frozenset({"GET", "MGET", "EXISTS", "TTL", "PTTL", "TYPE", "SCAN", "HGET", "HMGET", "HGETALL",
                       "HLEN", "SMEMBERS", "SISMEMBER", "SCARD", "LRANGE", "LLEN", "PING"})

_SCHEMA_SQL = r"""
CREATE TABLE IF NOT EXISTS {s}.kv_string (key text PRIMARY KEY, value text NOT NULL);
CREATE TABLE IF NOT EXISTS {s}.kv_hash (key text NOT NULL, field text NOT NULL, value text NOT NULL,
                                       PRIMARY KEY (key, field));
CREATE TABLE IF NOT EXISTS {s}.kv_set (key text NOT NULL, member text NOT NULL, PRIMARY KEY (key, member));
CREATE TABLE IF NOT EXISTS {s}.kv_list (key text NOT NULL, pos bigint NOT NULL, value text NOT NULL,
                                       PRIMARY KEY (key, pos));
CREATE TABLE IF NOT EXISTS {s}.kv_expiry (key text PRIMARY KEY, expires_at timestamptz NOT NULL);
CREATE INDEX IF NOT EXISTS kv_expiry_expires_at ON {s}.kv_expiry (expires_at);

CREATE OR REPLACE FUNCTION {s}.kv_exists(k text) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $f$
  SELECT EXISTS (SELECT 1 FROM {s}.kv_string WHERE key = k)
      OR EXISTS (SELECT 1 FROM {s}.kv_hash WHERE key = k)
      OR EXISTS (SELECT 1 FROM {s}.kv_set WHERE key = k)
      OR EXISTS (SELECT 1 FROM {s}.kv_list WHERE key = k)
$f$;

CREATE OR REPLACE FUNCTION {s}.kv_drop(k text) RETURNS boolean
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $f$
DECLARE n bigint := 0; c bigint;
BEGIN
  DELETE FROM {s}.kv_string WHERE key = k; GET DIAGNOSTICS c = ROW_COUNT; n := n + c;
  DELETE FROM {s}.kv_hash WHERE key = k;   GET DIAGNOSTICS c = ROW_COUNT; n := n + c;
  DELETE FROM {s}.kv_set WHERE key = k;    GET DIAGNOSTICS c = ROW_COUNT; n := n + c;
  DELETE FROM {s}.kv_list WHERE key = k;   GET DIAGNOSTICS c = ROW_COUNT; n := n + c;
  DELETE FROM {s}.kv_expiry WHERE key = k;
  RETURN n > 0;
END $f$;

-- One writing batch at a time, as in Redis; held until its transaction ends. It must come
-- before any other lock, or two batches could each wait for what the other holds.
CREATE OR REPLACE FUNCTION {s}.kv_write_turn() RETURNS void
LANGUAGE sql SET search_path = pg_catalog, pg_temp AS $f$
  SELECT pg_advisory_xact_lock(hashtext('{s} kv writes'))
$f$;

-- An expired key reads as absent: purge it before a command touches it.
CREATE OR REPLACE FUNCTION {s}.kv_live(k text) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  IF EXISTS (SELECT 1 FROM {s}.kv_expiry WHERE key = k AND expires_at <= now()) THEN
    PERFORM {s}.kv_write_turn();   -- a batch of reads holds nothing yet; and look again after the wait
    IF EXISTS (SELECT 1 FROM {s}.kv_expiry WHERE key = k AND expires_at <= now()) THEN
      PERFORM {s}.kv_drop(k);
    END IF;
  END IF;
END $f$;

-- After a removal: an emptied key no longer exists, so its TTL goes too.
CREATE OR REPLACE FUNCTION {s}.kv_tidy(k text) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  IF NOT {s}.kv_exists(k) THEN DELETE FROM {s}.kv_expiry WHERE key = k; END IF;
END $f$;

CREATE OR REPLACE FUNCTION {s}.kv_int(v text) RETURNS bigint
LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  RETURN v::bigint;
EXCEPTION WHEN others THEN
  RAISE EXCEPTION 'ERR value is not an integer or out of range';
END $f$;

-- Redis list indexes (negative from the end) to 0-based [s, e]; e < s means empty.
CREATE OR REPLACE FUNCTION {s}.kv_range(len bigint, s bigint, e bigint, OUT rs bigint, OUT re bigint)
LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $f$
BEGIN
  IF s < 0 THEN s := len + s; END IF;
  IF e < 0 THEN e := len + e; END IF;
  IF s < 0 THEN s := 0; END IF;
  IF e >= len THEN e := len - 1; END IF;
  rs := s; re := e;
END $f$;

CREATE OR REPLACE FUNCTION {s}.kv_one(cmd jsonb) RETURNS jsonb
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $f$
DECLARE
  name text := upper(cmd->>0);
  a text[] := ARRAY(SELECT x FROM jsonb_array_elements_text(cmd) WITH ORDINALITY t(x, o) WHERE o > 1 ORDER BY o);
  argc int := coalesce(array_length(a, 1), 0);
  k text := a[1];
  v text; n bigint := 0; c bigint; len bigint; rs bigint; re bigint; i int; isnew boolean;
  ms bigint; nx boolean := false; xx boolean := false; keepttl boolean := false; opt text; minpos bigint;
BEGIN
  IF name NOT IN ('MGET', 'DEL', 'EXISTS', 'SCAN', 'PING') AND k IS NOT NULL THEN
    PERFORM {s}.kv_live(k);
  END IF;

  CASE name
  WHEN 'PING' THEN RETURN to_jsonb('PONG'::text);

  -- strings -----------------------------------------------------------------
  WHEN 'GET' THEN
    SELECT value INTO v FROM {s}.kv_string WHERE key = k;
    RETURN to_jsonb(v);
  WHEN 'SET' THEN
    i := 3;
    WHILE i <= argc LOOP
      opt := upper(a[i]);
      IF opt = 'EX' THEN ms := {s}.kv_int(a[i + 1]) * 1000; i := i + 2;
      ELSIF opt = 'PX' THEN ms := {s}.kv_int(a[i + 1]); i := i + 2;
      ELSIF opt = 'NX' THEN nx := true; i := i + 1;
      ELSIF opt = 'XX' THEN xx := true; i := i + 1;
      ELSIF opt = 'KEEPTTL' THEN keepttl := true; i := i + 1;
      ELSE RAISE EXCEPTION 'ERR syntax error in SET option %', a[i];
      END IF;
    END LOOP;
    IF nx AND {s}.kv_exists(k) THEN RETURN NULL; END IF;
    IF xx AND NOT {s}.kv_exists(k) THEN RETURN NULL; END IF;
    DELETE FROM {s}.kv_hash WHERE key = k;   -- SET replaces a key of any type
    DELETE FROM {s}.kv_set WHERE key = k;
    DELETE FROM {s}.kv_list WHERE key = k;
    INSERT INTO {s}.kv_string AS t (key, value) VALUES (k, a[2])
      ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
    IF ms IS NOT NULL THEN
      INSERT INTO {s}.kv_expiry AS t (key, expires_at) VALUES (k, now() + ms * interval '1 millisecond')
        ON CONFLICT (key) DO UPDATE SET expires_at = EXCLUDED.expires_at;
    ELSIF NOT keepttl THEN
      DELETE FROM {s}.kv_expiry WHERE key = k;
    END IF;
    RETURN to_jsonb('OK'::text);
  WHEN 'MGET' THEN
    PERFORM {s}.kv_live(x) FROM unnest(a) x;
    RETURN (SELECT coalesce(jsonb_agg(to_jsonb(s.value) ORDER BY u.o), '[]'::jsonb)
              FROM unnest(a) WITH ORDINALITY u(key, o) LEFT JOIN {s}.kv_string s ON s.key = u.key);
  WHEN 'INCR', 'INCRBY' THEN
    n := CASE WHEN name = 'INCR' THEN 1 ELSE {s}.kv_int(a[2]) END;
    INSERT INTO {s}.kv_string AS t (key, value) VALUES (k, n::text)
      ON CONFLICT (key) DO UPDATE SET value = ({s}.kv_int(t.value) + n)::text
      RETURNING value INTO v;
    RETURN to_jsonb(v::bigint);

  -- keys --------------------------------------------------------------------
  WHEN 'DEL' THEN
    PERFORM {s}.kv_live(x) FROM unnest(a) x;
    SELECT count(*) INTO n FROM (SELECT DISTINCT x FROM unnest(a) x) d WHERE {s}.kv_drop(d.x);
    RETURN to_jsonb(n);
  WHEN 'EXISTS' THEN
    PERFORM {s}.kv_live(x) FROM unnest(a) x;
    SELECT count(*) INTO n FROM unnest(a) x WHERE {s}.kv_exists(x);
    RETURN to_jsonb(n);
  WHEN 'EXPIRE' THEN
    IF NOT {s}.kv_exists(k) THEN RETURN to_jsonb(0); END IF;
    n := {s}.kv_int(a[2]);
    IF n <= 0 THEN PERFORM {s}.kv_drop(k); RETURN to_jsonb(1); END IF;
    INSERT INTO {s}.kv_expiry AS t (key, expires_at) VALUES (k, now() + n * interval '1 second')
      ON CONFLICT (key) DO UPDATE SET expires_at = EXCLUDED.expires_at;
    RETURN to_jsonb(1);
  WHEN 'TTL', 'PTTL' THEN
    IF NOT {s}.kv_exists(k) THEN RETURN to_jsonb(-2); END IF;
    SELECT ceil(extract(epoch FROM expires_at - now()) * CASE WHEN name = 'TTL' THEN 1 ELSE 1000 END)::bigint
      INTO n FROM {s}.kv_expiry WHERE key = k;
    RETURN to_jsonb(coalesce(n, -1));
  WHEN 'TYPE' THEN
    RETURN to_jsonb(CASE
      WHEN EXISTS (SELECT 1 FROM {s}.kv_string WHERE key = k) THEN 'string'
      WHEN EXISTS (SELECT 1 FROM {s}.kv_hash WHERE key = k) THEN 'hash'
      WHEN EXISTS (SELECT 1 FROM {s}.kv_set WHERE key = k) THEN 'set'
      WHEN EXISTS (SELECT 1 FROM {s}.kv_list WHERE key = k) THEN 'list'
      ELSE 'none' END);
  WHEN 'SCAN' THEN   -- one page holds every match: the cursor always comes back "0"
    v := '*';
    i := 2;
    WHILE i <= argc LOOP
      IF upper(a[i]) = 'MATCH' THEN v := a[i + 1]; END IF;
      i := i + 2;
    END LOOP;
    v := replace(replace(replace(replace(replace(v, '\', '\\'), '%', '\%'), '_', '\_'), '*', '%'), '?', '_');
    RETURN jsonb_build_array('0', (
      SELECT coalesce(jsonb_agg(key ORDER BY key COLLATE "C"), '[]'::jsonb) FROM (
        SELECT key FROM {s}.kv_string UNION SELECT key FROM {s}.kv_hash
        UNION SELECT key FROM {s}.kv_set UNION SELECT key FROM {s}.kv_list) all_keys
      WHERE key LIKE v
        AND NOT EXISTS (SELECT 1 FROM {s}.kv_expiry e WHERE e.key = all_keys.key AND e.expires_at <= now())));

  -- hashes ------------------------------------------------------------------
  WHEN 'HSET' THEN
    IF argc < 3 OR argc % 2 = 0 THEN RAISE EXCEPTION 'ERR wrong number of arguments for HSET'; END IF;
    i := 2;
    WHILE i < argc LOOP
      INSERT INTO {s}.kv_hash AS t (key, field, value) VALUES (k, a[i], a[i + 1])
        ON CONFLICT (key, field) DO UPDATE SET value = EXCLUDED.value
        RETURNING (xmax = 0) INTO isnew;
      IF isnew THEN n := n + 1; END IF;
      i := i + 2;
    END LOOP;
    RETURN to_jsonb(n);
  WHEN 'HSETNX' THEN
    INSERT INTO {s}.kv_hash (key, field, value) VALUES (k, a[2], a[3]) ON CONFLICT DO NOTHING;
    GET DIAGNOSTICS c = ROW_COUNT;
    RETURN to_jsonb(c);
  WHEN 'HGET' THEN
    SELECT value INTO v FROM {s}.kv_hash WHERE key = k AND field = a[2];
    RETURN to_jsonb(v);
  WHEN 'HMGET' THEN
    RETURN (SELECT coalesce(jsonb_agg(to_jsonb(h.value) ORDER BY u.o), '[]'::jsonb)
              FROM unnest(a[2:]) WITH ORDINALITY u(field, o)
              LEFT JOIN {s}.kv_hash h ON h.key = k AND h.field = u.field);
  WHEN 'HGETALL' THEN
    RETURN (SELECT coalesce(jsonb_agg(x ORDER BY field COLLATE "C", ord), '[]'::jsonb)
              FROM {s}.kv_hash h, LATERAL (VALUES (1, h.field), (2, h.value)) p(ord, x)
              WHERE h.key = k);
  WHEN 'HINCRBY' THEN
    n := {s}.kv_int(a[3]);
    INSERT INTO {s}.kv_hash AS t (key, field, value) VALUES (k, a[2], n::text)
      ON CONFLICT (key, field) DO UPDATE SET value = ({s}.kv_int(t.value) + n)::text
      RETURNING value INTO v;
    RETURN to_jsonb(v::bigint);
  WHEN 'HDEL' THEN
    DELETE FROM {s}.kv_hash WHERE key = k AND field = ANY (a[2:]);
    GET DIAGNOSTICS c = ROW_COUNT;
    PERFORM {s}.kv_tidy(k);
    RETURN to_jsonb(c);
  WHEN 'HLEN' THEN
    RETURN to_jsonb((SELECT count(*) FROM {s}.kv_hash WHERE key = k));

  -- sets --------------------------------------------------------------------
  WHEN 'SADD' THEN
    INSERT INTO {s}.kv_set (key, member) SELECT k, m FROM unnest(a[2:]) m ON CONFLICT DO NOTHING;
    GET DIAGNOSTICS c = ROW_COUNT;
    RETURN to_jsonb(c);
  WHEN 'SREM' THEN
    DELETE FROM {s}.kv_set WHERE key = k AND member = ANY (a[2:]);
    GET DIAGNOSTICS c = ROW_COUNT;
    PERFORM {s}.kv_tidy(k);
    RETURN to_jsonb(c);
  WHEN 'SMEMBERS' THEN
    RETURN (SELECT coalesce(jsonb_agg(member ORDER BY member COLLATE "C"), '[]'::jsonb) FROM {s}.kv_set WHERE key = k);
  WHEN 'SISMEMBER' THEN
    RETURN to_jsonb(CASE WHEN EXISTS (SELECT 1 FROM {s}.kv_set WHERE key = k AND member = a[2]) THEN 1 ELSE 0 END);
  WHEN 'SCARD' THEN
    RETURN to_jsonb((SELECT count(*) FROM {s}.kv_set WHERE key = k));

  -- lists (head = lowest pos) -------------------------------------------------
  WHEN 'LPUSH' THEN
    SELECT coalesce(min(pos), 0) INTO minpos FROM {s}.kv_list WHERE key = k;
    FOR i IN 2..argc LOOP
      minpos := minpos - 1;
      INSERT INTO {s}.kv_list (key, pos, value) VALUES (k, minpos, a[i]);
    END LOOP;
    RETURN to_jsonb((SELECT count(*) FROM {s}.kv_list WHERE key = k));
  WHEN 'LRANGE' THEN
    SELECT count(*) INTO len FROM {s}.kv_list WHERE key = k;
    SELECT * INTO rs, re FROM {s}.kv_range(len, {s}.kv_int(a[2]), {s}.kv_int(a[3]));
    RETURN (SELECT coalesce(jsonb_agg(value ORDER BY pos), '[]'::jsonb) FROM (
              SELECT value, pos, row_number() OVER (ORDER BY pos) - 1 AS idx
              FROM {s}.kv_list WHERE key = k) l
            WHERE idx BETWEEN rs AND re);
  WHEN 'LLEN' THEN
    RETURN to_jsonb((SELECT count(*) FROM {s}.kv_list WHERE key = k));
  WHEN 'LTRIM' THEN
    SELECT count(*) INTO len FROM {s}.kv_list WHERE key = k;
    SELECT * INTO rs, re FROM {s}.kv_range(len, {s}.kv_int(a[2]), {s}.kv_int(a[3]));
    DELETE FROM {s}.kv_list WHERE key = k AND pos IN (
      SELECT pos FROM (SELECT pos, row_number() OVER (ORDER BY pos) - 1 AS idx
                       FROM {s}.kv_list WHERE key = k) l
      WHERE idx < rs OR idx > re);
    PERFORM {s}.kv_tidy(k);
    RETURN to_jsonb('OK'::text);
  WHEN 'LREM' THEN
    n := {s}.kv_int(a[2]);
    IF n >= 0 THEN
      DELETE FROM {s}.kv_list WHERE key = k AND pos IN (
        SELECT pos FROM {s}.kv_list WHERE key = k AND value = a[3] ORDER BY pos
        LIMIT CASE WHEN n = 0 THEN NULL ELSE n END);
    ELSE
      DELETE FROM {s}.kv_list WHERE key = k AND pos IN (
        SELECT pos FROM {s}.kv_list WHERE key = k AND value = a[3] ORDER BY pos DESC LIMIT -n);
    END IF;
    GET DIAGNOSTICS c = ROW_COUNT;
    PERFORM {s}.kv_tidy(k);
    RETURN to_jsonb(c);
  ELSE
    RAISE EXCEPTION 'ERR unknown command %', name;
  END CASE;
END $f$;

-- A batch of commands, in order, in one transaction; results in order.
CREATE OR REPLACE FUNCTION {s}.kv_exec(cmds jsonb) RETURNS jsonb
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $f$
DECLARE out jsonb := '[]'::jsonb; c jsonb;
BEGIN
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(cmds) x WHERE upper(x->>0) NOT IN ({reads})) THEN
    PERFORM {s}.kv_write_turn();
  END IF;
  FOR c IN SELECT x FROM jsonb_array_elements(cmds) WITH ORDINALITY t(x, o) ORDER BY o LOOP
    out := out || jsonb_build_array({s}.kv_one(c));
  END LOOP;
  RETURN out;
END $f$;
"""

_pool = None
_lock = threading.Lock()
_ready = set()                 # schemas installed by this process


def schema():
    return os.environ.get("TT_DB_SCHEMA") or "tt_ranker"


def _quoted(name):
    from psycopg import sql
    return sql.Identifier(name).as_string(None)


def _get_pool():
    global _pool
    if _pool is None:
        with _lock:
            if _pool is None:
                from psycopg_pool import ConnectionPool
                # Idle connections close after a minute so Neon can scale to zero;
                # its pooler is PgBouncer in transaction mode: no prepared statements.
                _pool = ConnectionPool(
                    os.environ["DATABASE_URL"], min_size=0, max_size=4, max_idle=60, timeout=15,
                    open=True, name="tt-ranker-kv",
                    kwargs={"autocommit": True, "prepare_threshold": None, "connect_timeout": 10,
                            "application_name": "tt-ranker"})
    return _pool


def install(conn, name=None):
    """Create the tables and (re)define the functions, once per process and
    schema. Two processes starting together take turns on an advisory lock."""
    name = name or schema()
    if name in _ready:
        return
    with _lock:
        if name in _ready:
            return
        from psycopg import sql
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('tt-ranker kv_pg install'))")
            if not conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (name,)).fetchone():
                conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
            conn.execute(_SCHEMA_SQL.replace("{s}", _quoted(name)).replace(
                "{reads}", ", ".join(f"'{c}'" for c in sorted(READ_ONLY))))
        _ready.add(name)


def execute(cmds, conn=None, name=None):
    """Run a batch of Redis commands; returns their results in order. A batch of
    reads only is retried once on a fresh connection (Neon scaled to zero, a
    dropped socket); a batch that writes is not, since its first attempt may
    have landed. Raises KVError."""
    import psycopg
    payload = json.dumps([[str(c) for c in cmd] for cmd in cmds])
    name = name or schema()
    query = f"SELECT {_quoted(name)}.kv_exec(%s::jsonb)"
    if conn is not None:
        install(conn, name)
        return conn.execute(query, (payload,)).fetchone()[0]
    reads_only = all(str(cmd[0]).upper() in READ_ONLY for cmd in cmds)
    for attempt in ((1, 2) if reads_only else (2,)):
        try:
            with _get_pool().connection() as c:
                install(c, name)
                return c.execute(query, (payload,)).fetchone()[0]
        except psycopg.OperationalError as e:
            if attempt == 2:
                raise KVError(f"postgres: {e}") from e
        except psycopg.Error as e:
            raise KVError(f"postgres: {e}") from e


def close():
    """Close the pool (a later call opens a new one): a script's last step, so
    its worker threads don't outlive the interpreter."""
    global _pool
    if _pool is not None:
        _pool.close()
    _pool = None


def _reset_for_tests():
    close()
    _ready.clear()
