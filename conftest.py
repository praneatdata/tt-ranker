"""Test bootstrap: set dummy env vars before app modules import.

bot.build_app() reads SLACK_BOT_TOKEN at call time and api/index imports it at
module load, so these must exist before collection imports anything. DATABASE_URL
is set because kv.kv_available() reads the environment directly — the fake in
tests/fake_kv.py replaces the database, not the configuration check.

setdefault means a real .env (loaded by bot via python-dotenv, override=False)
never clobbers these, and tests stay hermetic — nothing reaches the network.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("SLACK_BOT_TOKEN", "xoxb-test-token")
os.environ.setdefault("SLACK_SIGNING_SECRET", "test-signing-secret")
# Tests talk to tests/fake_kv.py, never to a real Postgres from a developer's .env
# (tests/test_kv_pg.py opts in through TEST_DATABASE_URL).
os.environ["DATABASE_URL"] = "postgresql://nobody@db.invalid/none"
os.environ.pop("TT_DB_SCHEMA", None)
