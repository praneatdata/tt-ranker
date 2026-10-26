"""Taking somebody off the ladder when they leave.

Only their membership goes. Everyone else's rating was earned against the
matches they played, so deleting those would leave a board that cannot be
explained — and `scripts/recompute.py` replays the stored history anyway, so a
deleted record would simply be rebuilt.
"""
from unittest.mock import MagicMock

import pytest

import bot
import elo
import rerate
import store
import warn
from tests.fake_kv import FakeRedis

A, B, C = "U0AAA1", "U0BBB1", "U0CCC1"
ADMIN = "U0ADM1"


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("TT_ADMINS", ADMIN)
    redis = FakeRedis()
    with redis.patched():
        yield redis


def command(text, user=ADMIN):
    return {"user_id": user, "text": text, "channel_id": "C1"}


def said(mock):
    import json
    return "\n".join(json.dumps(a, default=str, ensure_ascii=False)
                     for c in mock.call_args_list
                     for a in list(c.args) + list(c.kwargs.values()))


def play(a, b, games=((21, 10), (21, 12))):
    record = store.create_pending([a], [b], list(games), logged_by=a)
    store.claim_pending(record["id"])
    return store.apply_match(record, confirmed_by=b)


# --- what it does ----------------------------------------------------------

def test_they_come_off_the_board(fake):
    store.ensure_players([A, B])
    assert store.deregister(A) is True
    assert A not in store.all_players()
    assert B in store.all_players()


def test_deregistering_somebody_twice_is_a_no_op(fake):
    store.ensure_players([A])
    assert store.deregister(A) is True
    assert store.deregister(A) is False


def test_their_matches_stay_on_record(fake):
    """Everyone they beat keeps a rating that adds up."""
    store.ensure_players([A, B])
    blob = play(A, B)
    store.deregister(A)
    assert store.get_match(blob["id"]) is not None
    assert store.recent_matches(limit=10)


def test_the_opponent_keeps_the_rating_they_earned(fake):
    store.ensure_players([A, B])
    play(A, B)
    after = store.get_player(B)["rating"]
    store.deregister(A)
    assert store.get_player(B)["rating"] == after


def test_a_recompute_does_not_put_them_back_on_the_board(fake):
    """rerate.write() HSETs every player record the replay touched, including
    theirs — but it never adds anyone to the players set, which is what the
    board reads."""
    store.ensure_players([A, B])
    play(A, B)
    store.deregister(A)
    blobs, _ = rerate.load_history()
    rerate.write(*rerate.replay(blobs))
    assert A not in store.all_players()
    assert B in store.all_players()


def test_playing_again_puts_them_back(fake):
    """Which is the right answer to somebody coming back."""
    store.ensure_players([A, B])
    store.deregister(A)
    play(A, B)
    assert A in store.all_players()


def test_a_live_warning_goes_with_them(fake):
    """A sanction on somebody who has left means nothing."""
    store.ensure_players([A])
    warn.add(A, by=ADMIN, why="whatever")
    bot.handle_deregister(command(f"deregister <@{A}>"), MagicMock(), MagicMock())
    assert warn.counts() == {}


# --- the command -----------------------------------------------------------

def test_only_an_admin_can_deregister(fake):
    store.ensure_players([A])
    respond = MagicMock()
    bot.handle_deregister(command(f"deregister <@{A}>", user=C), respond,
                          MagicMock())
    assert "Only an admin" in said(respond)
    assert A in store.all_players()


def test_deregistering_nobody_is_refused(fake):
    respond = MagicMock()
    bot.handle_deregister(command("deregister"), respond, MagicMock())
    assert "Deregister who?" in said(respond)


def test_somebody_not_on_the_ladder_is_said_so(fake):
    respond = MagicMock()
    bot.handle_deregister(command(f"deregister <@{A}>"), respond, MagicMock())
    assert "isn't on the ladder" in said(respond)


def test_the_confirmation_says_what_they_finished_on(fake):
    store.ensure_players([A, B])
    play(A, B)
    respond = MagicMock()
    bot.handle_deregister(command(f"deregister <@{A}>"), respond, MagicMock())
    out = said(respond)
    assert "matches stay on record" in out
    assert str(store.get_player(A)["rating"]) in out
