"""Warnings, and the ranking penalty three live ones earn.

The rule the rest of this file protects: **the penalty is applied at sort time
and never written into anybody's rating.** The pool has been zero-sum since
every match began sharing a stake, `rerate.write()` rebuilds every player record
from the match history, and `undo_match` restores a whole snapshot — so a rating
docked outside the match stream would be invented points, and would then be
silently erased by the next recompute or undo. The tests below pin all three.
"""
from datetime import timedelta
from unittest.mock import MagicMock

import pytest

import bot
import elo
import rerate
import shame
import store
import warn
from tests.fake_kv import FakeRedis

A, B, C, D = "U0AAA1", "U0BBB1", "U0CCC1", "U0DDD1"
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


def warn_times(uid, n, now=None, by=ADMIN, why="because"):
    for _ in range(n):
        warn.add(uid, by=by, why=why, now=now)


# --- what a warning costs --------------------------------------------------

def test_the_first_two_cost_nothing(fake):
    """A word in your ear, not a sanction."""
    assert warn.penalty(0) == 0
    assert warn.penalty(1) == 0
    assert warn.penalty(2) == 0


def test_the_third_is_where_it_starts(fake):
    assert warn.penalty(3) == 3 * warn.PENALTY_EACH
    assert warn.penalty(4) == 4 * warn.PENALTY_EACH


def test_a_penalty_is_a_sort_adjustment_not_a_rating_change(fake):
    player = {"rating": 1100}
    assert warn.rank_rating(player, 75) == 1025
    assert player["rating"] == 1100, "the stored rating must not move"


# --- the rating itself is never touched ------------------------------------

def test_warning_somebody_does_not_move_their_rating(fake):
    store.ensure_players([A])
    before = store.get_player(A)["rating"]
    warn_times(A, 3)
    assert store.get_player(A)["rating"] == before


def test_warning_somebody_does_not_move_the_pool(fake):
    store.ensure_players([A, B])
    pool = sum(p["rating"] for p in store.all_players().values())
    warn_times(A, 4)
    assert sum(p["rating"] for p in store.all_players().values()) == pool


def test_a_recompute_leaves_warnings_standing(fake):
    """rerate.write() rebuilds every player record from the match history. A
    penalty kept in that record would be erased by it, silently."""
    store.ensure_players([A, B])
    record = store.create_pending([A], [B], [(21, 10), (21, 12)], logged_by=A)
    store.claim_pending(record["id"])
    store.apply_match(record, confirmed_by=B)
    warn_times(A, 3)

    blobs, _ = rerate.load_history()
    state, rewritten, weekly = rerate.replay(blobs)
    rerate.write(state, rewritten, weekly)
    assert warn.counts()[A] == 3


def test_undoing_a_match_leaves_warnings_standing(fake):
    """undo_match HSETs a whole snapshot of the player record back."""
    store.ensure_players([A, B])
    record = store.create_pending([A], [B], [(21, 10), (21, 12)], logged_by=A)
    store.claim_pending(record["id"])
    blob = store.apply_match(record, confirmed_by=B)
    warn_times(A, 3)
    store.undo_match(blob)
    assert warn.counts()[A] == 3


# --- expiry ----------------------------------------------------------------

def test_a_warning_lapses_on_its_own(fake):
    now = store.now_ist()
    warn_times(A, 3, now=now - timedelta(days=warn.EXPIRE_DAYS + 1))
    assert warn.counts(now=now) == {}, "nobody should still be carrying these"


def test_only_the_lapsed_ones_drop_off(fake):
    now = store.now_ist()
    warn_times(A, 2, now=now - timedelta(days=warn.EXPIRE_DAYS + 1))
    warn_times(A, 1, now=now)
    assert warn.counts(now=now)[A] == 1
    assert len(warn.given(A)) == 3, "the record keeps all three"


def test_a_penalty_lifts_itself_with_no_admin_action(fake):
    now = store.now_ist()
    warn_times(A, 3, now=now)
    assert warn.penalties(now=now)[A] == 75
    later = now + timedelta(days=warn.EXPIRE_DAYS + 1)
    assert warn.penalties(now=later) == {}


def test_a_warning_we_cannot_date_is_treated_as_live(fake):
    """A record we can't read the date of is not one to quietly drop."""
    assert warn.is_live({"why": "no timestamp"})


# --- the audit trail -------------------------------------------------------

def test_a_warning_remembers_who_and_what_for(fake):
    warn.add(A, by=ADMIN, why="arguing every scoreline")
    [recorded] = warn.given(A)
    assert recorded["by"] == ADMIN
    assert recorded["why"] == "arguing every scoreline"
    assert recorded["at"]


def test_warnings_accumulate_rather_than_replace(fake):
    warn.add(A, by=ADMIN, why="first")
    warn.add(A, by=ADMIN, why="second")
    assert [w["why"] for w in warn.given(A)] == ["first", "second"]


def test_a_pardon_drops_the_newest_live_one(fake):
    warn.add(A, by=ADMIN, why="old")
    warn.add(A, by=ADMIN, why="the one being argued about")
    left, dropped = warn.pardon(A)
    assert dropped["why"] == "the one being argued about"
    assert left == 1


def test_pardoning_a_clean_player_does_nothing(fake):
    assert warn.pardon(A) == (0, None)


# --- the boards all agree --------------------------------------------------

def ladder_of(**ratings):
    players = {}
    for uid, rating in ratings.items():
        p = store.new_player()
        p.update(rating=rating, games_won=10, games_lost=2, matches=6)
        players[uid] = p
    return players


def test_two_warnings_change_nobody_s_place(fake):
    players = ladder_of(**{A: 1100, B: 1050})
    warn_times(A, 2)
    ranked = bot.ranked_players(players, placement=1, penalties=warn.penalties())
    assert [uid for uid, _ in ranked] == [A, B]


def test_the_third_warning_moves_them_down(fake):
    players = ladder_of(**{A: 1100, B: 1050})
    warn_times(A, 3)                      # 1100 - 75 = 1025, below B
    ranked = bot.ranked_players(players, placement=1, penalties=warn.penalties())
    assert [uid for uid, _ in ranked] == [B, A]


def test_every_board_puts_them_in_the_same_place(fake):
    """Slack and the web must not disagree about who is above whom."""
    from web.pages import ladder as page_ladder
    from web.pages import players as page_players
    # 1100 - 75 = 1025, which lands below both of them. Picked so the penalty
    # actually changes the order rather than nudging it.
    players = ladder_of(**{A: 1100, B: 1050, C: 1040})
    warn_times(A, 3)
    penalties = warn.penalties()

    slack = [uid for uid, _ in bot.ranked_players(players, placement=1,
                                                  penalties=penalties)]
    rank, _ = bot._rank_of(A, players, penalties=penalties)
    web = page_ladder.render(players, {}, [], {}, {}, 1, penalties=penalties)
    grid = page_players.render(players, {}, placement_games=1, penalties=penalties)

    assert slack == [B, C, A]
    assert rank == 3, "/tt me must agree with /tt board"
    assert web.index(C) < web.index(A), "the web ladder ranks them the same"
    assert grid.index(C) < grid.index(A), "and so does the players grid"


def test_the_rating_on_the_board_is_still_the_real_one(fake):
    players = ladder_of(**{A: 1100, B: 1050})
    warn_times(A, 3)
    text = bot.board_text(players, placement=1, penalties=warn.penalties())
    assert "1100" in text, "the rating shown is the rating earned"
    assert "1025" not in text, "the penalised figure is never displayed"


def test_the_board_says_why_they_are_down_there(fake):
    """A 1100 under a 1050 with nothing to explain it reads as a bug."""
    players = ladder_of(**{A: 1100, B: 1050})
    warn_times(A, 3)
    text = bot.board_text(players, placement=1, penalties=warn.penalties())
    assert "ranked −75" in text


def test_the_web_rung_says_it_too(fake):
    from web.pages import ladder as page_ladder
    players = ladder_of(**{A: 1100, B: 1050})
    warn_times(A, 3)
    html = page_ladder.render(players, {}, [], {}, {}, 1,
                              penalties=warn.penalties())
    assert "ranked −" in html and "streak warned" in html


def test_a_warning_is_not_reported_as_a_bad_week(fake):
    """rank_movement rebuilds last week's order. Leave the penalty out of that
    and a warning given today renders as places lost to bad form."""
    from web import derive
    players = ladder_of(**{A: 1100, B: 1050})
    warn_times(A, 3)
    penalties = warn.penalties()
    ranked = bot.ranked_players(players, placement=1, penalties=penalties)
    moves = derive.rank_movement(ranked, {A: 5, B: 5}, penalties)
    assert moves.get(A, 0) == 0, "the drop is the sanction, not the week"


# --- the shame counter -----------------------------------------------------

def test_a_warning_puts_you_on_the_wall(fake):
    bot.handle_warn(command(f"warn <@{B}> arguing every scoreline"),
                    MagicMock(), MagicMock())
    assert shame.for_player(B) == {"warned": 1}


def test_the_wall_tally_does_not_expire_with_the_penalty(fake):
    """The wall is a record of what happened; the penalty is a live sanction.
    They are different things and lapse differently."""
    now = store.now_ist()
    warn_times(B, 1, now=now - timedelta(days=warn.EXPIRE_DAYS + 1))
    shame.record(B, "warned")
    assert warn.counts(now=now) == {}
    assert shame.for_player(B) == {"warned": 1}


# --- the commands ----------------------------------------------------------

def test_only_an_admin_can_warn(fake):
    respond = MagicMock()
    bot.handle_warn(command(f"warn <@{B}> whatever", user=C), respond, MagicMock())
    assert "Only an admin" in said(respond)
    assert warn.counts() == {}


def test_a_warning_needs_a_reason(fake):
    respond = MagicMock()
    bot.handle_warn(command(f"warn <@{B}>"), respond, MagicMock())
    assert "what it is for" in said(respond)
    assert warn.counts() == {}


def test_warning_nobody_in_particular_is_refused(fake):
    respond = MagicMock()
    bot.handle_warn(command("warn being annoying"), respond, MagicMock())
    assert "Warn who?" in said(respond)


def test_you_cannot_warn_yourself(fake):
    respond = MagicMock()
    bot.handle_warn(command(f"warn <@{ADMIN}> testing"), respond, MagicMock())
    assert "not a disciplinary system" in said(respond)
    assert warn.counts() == {}


def test_the_warned_player_is_dmd_with_the_reason(fake):
    client = MagicMock()
    bot.handle_warn(command(f"warn <@{B}> arguing every scoreline"),
                    MagicMock(), client)
    dm = next(c for c in client.chat_postMessage.call_args_list
              if c.kwargs.get("channel") == B)
    assert "arguing every scoreline" in dm.kwargs["text"]
    assert f"1 of {warn.PENALTY_AT}" in dm.kwargs["text"]


def test_the_channel_is_told(fake, monkeypatch):
    monkeypatch.setattr(bot, "HOME_CHANNEL", "C_HOME")
    client = MagicMock()
    bot.handle_warn(command(f"warn <@{B}> arguing"), MagicMock(), client)
    note = next(c for c in client.chat_postMessage.call_args_list
                if c.kwargs.get("channel") == "C_HOME")
    assert f"<@{B}>" in note.kwargs["text"] and "arguing" in note.kwargs["text"]


def test_the_third_warning_says_the_penalty_is_live(fake, monkeypatch):
    monkeypatch.setattr(bot, "HOME_CHANNEL", "C_HOME")
    warn_times(B, 2)
    client, respond = MagicMock(), MagicMock()
    bot.handle_warn(command(f"warn <@{B}> again"), respond, client)
    assert "75 lower" in said(respond)
    note = next(c for c in client.chat_postMessage.call_args_list
                if c.kwargs.get("channel") == "C_HOME")
    assert "75 below" in note.kwargs["text"]


def test_pardon_is_admin_only(fake):
    warn_times(B, 1)
    respond = MagicMock()
    bot.handle_pardon(command(f"pardon <@{B}>", user=C), respond, MagicMock())
    assert "Only an admin" in said(respond)
    assert warn.counts()[B] == 1


def test_pardon_lifts_the_penalty(fake):
    warn_times(B, 3)
    assert warn.penalties()[B] == 75
    bot.handle_pardon(command(f"pardon <@{B}>"), MagicMock(), MagicMock())
    assert warn.penalties() == {}


def test_the_warnings_list_is_admin_only(fake):
    warn_times(B, 1)
    respond = MagicMock()
    bot.handle_warnings(command("warnings", user=C), respond)
    assert "Only an admin" in said(respond)
    assert B not in said(respond)


def test_the_warnings_list_shows_who_and_when_it_lapses(fake):
    warn.add(B, by=ADMIN, why="arguing every scoreline")
    respond = MagicMock()
    bot.handle_warnings(command("warnings"), respond)
    out = said(respond)
    assert B in out and "arguing every scoreline" in out and "lapses" in out


def test_an_empty_warnings_list_says_so(fake):
    respond = MagicMock()
    bot.handle_warnings(command("warnings"), respond)
    assert "Nobody is carrying" in said(respond)


def test_tt_me_reports_the_same_rank_as_the_board(fake):
    """Driven through the handler, not through _rank_of directly: the gap this
    catches is a call site that forgot to pass penalties, and testing the
    helper would have missed it."""
    players = ladder_of(**{A: 1100, B: 1050, C: 1040})
    import kv
    for uid, p in players.items():
        store.ensure_players([uid])
        kv.pipeline([["HSET", store.player_key(uid)] + store._flatten(p)])
    warn_times(A, 3)

    respond = MagicMock()
    bot.handle_me({"user_id": A, "text": "me", "channel_id": "C1"}, respond)
    card = said(respond)
    board = bot.board_text(store.all_players(), placement=1,
                           penalties=warn.penalties())
    assert "#3" in card, f"card should rank them third: {card}"
    assert board.index(B) < board.index(A), "and the board agrees"


def test_the_profile_page_ranks_them_the_same_way(fake):
    from web.pages import profile as page_profile
    players = ladder_of(**{A: 1100, B: 1050, C: 1040})
    warn_times(A, 3)
    penalties = warn.penalties()
    ranked = sorted(((u, p) for u, p in players.items()),
                    key=lambda i: warn.rank_key(i[0], i[1], penalties.get(i[0], 0),
                                                elo.games_played(i[1])))
    rank = next(i for i, (u, _) in enumerate(ranked, 1) if u == A)
    assert rank == 3
    html = page_profile.render(A, players[A], players, {}, [], placement_games=1,
                               rank=rank)
    assert "#03" in html or "#3" in html
