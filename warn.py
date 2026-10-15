"""Warnings, and the ranking penalty three of them earn.

An admin warns somebody for something the ladder cannot see — arguing every
scoreline, never confirming, playing up. Three live warnings and they start
ranking below where their rating puts them.

**The penalty never touches the rating.** It is applied when the board is
sorted, not when a match is rated, and that is not a style choice:

  * the pool has been zero-sum since every match began sharing one stake, and
    docking somebody 75 points would invent 75 points of deficit that no
    opponent gained;
  * `rerate.write()` rebuilds every player hash from the match history, so a
    rating written outside the match stream is erased by the next `/tt edit` or
    `scripts/recompute.py` — silently, which is the worst way to lose a rule;
  * `undo_match` restores a whole snapshot of the player record, so a warning
    held in that record would be resurrected by undoing an unrelated match.

So a warning lives in its own hash and the board reads it at sort time. The
rating shown next to somebody's name is always the rating they earned.

**Warnings expire on their own, seven days after they were given.** The count
that matters is how many are live right now, so a penalty lifts by itself and
nobody has to remember to lift it. The wall of shame keeps its own running
tally, which does not expire — that is a record of what happened, not a live
sanction.

Stored as one hash keyed by player, holding the whole list for that player, so
the board reads every warning on the ladder in a single field fetch that rides
along in the page's existing pipeline.
"""
import json
from datetime import datetime, timedelta

import kv
import store

WARN_KEY = "tt:warn"

# How long a warning stays live. Short on purpose: this is a nudge, and a nudge
# that outlives the thing it was about stops being one.
EXPIRE_DAYS = 7
# How many live warnings before the board notices.
PENALTY_AT = 3
# What each live warning costs at sort time, once PENALTY_AT is reached. Points
# of *effective* rating — enough to move somebody several places on a ladder
# this tight, not enough to bury them.
PENALTY_EACH = 25

REASON_LIMIT = 160


def _parse(raw):
    try:
        out = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return out if isinstance(out, list) else []


def given_from(stored):
    """{uid: [warning, …]} from the warnings hash already read — a dict, or
    HGETALL's flat reply. Every page that ranks needs this, so it is read in the
    same pipeline as everything else rather than costing a trip of its own."""
    if isinstance(stored, list):
        stored = kv.unflatten(stored)
    return {uid: _parse(raw) for uid, raw in (stored or {}).items() if raw}


def given(uid=None):
    """Every warning on record, or one player's. Includes expired ones."""
    if uid is None:
        return given_from(kv.hgetall(WARN_KEY))
    return _parse(kv.hget(WARN_KEY, uid))


def is_live(warning, now=None):
    """Still inside its window. A warning with an unreadable date is treated as
    live — a record we cannot date is not a record we should quietly drop."""
    stamped = warning.get("at")
    if not stamped:
        return True
    try:
        at = datetime.fromisoformat(stamped)
    except (TypeError, ValueError):
        return True
    return (now or store.now_ist()) - at < timedelta(days=EXPIRE_DAYS)


def live(warnings, now=None):
    return [w for w in (warnings or []) if is_live(w, now)]


def counts(stored=None, now=None):
    """{uid: live warnings} for everyone carrying any."""
    rows = given_from(stored) if stored is not None else given()
    out = {}
    for uid, warnings in rows.items():
        n = len(live(warnings, now))
        if n:
            out[uid] = n
    return out


def penalty(count):
    """What a live-warning count costs at sort time. Nothing below the
    threshold — the first two are a word in your ear, not a sanction."""
    count = int(count or 0)
    return PENALTY_EACH * count if count >= PENALTY_AT else 0


def penalties(stored=None, now=None):
    """{uid: points} for everyone actually carrying a penalty."""
    return {uid: penalty(n) for uid, n in counts(stored, now).items()
            if penalty(n)}


def rank_rating(player, points=0):
    """The rating the board sorts on. The rating it *shows* is untouched."""
    return int(player.get("rating", 0)) - int(points or 0)


def rank_key(uid, player, points=0, games=0):
    """The one sort key every board uses, so Slack and the web cannot drift
    about who is above whom. Ties break on games played then uid, which is what
    all three boards already did."""
    return (-rank_rating(player, points), -games, uid)


def add(uid, by, why="", now=None):
    """Record a warning. Returns (live count after, the warning).

    Kept with the ones already there rather than replacing them: the list is the
    audit trail, and "who warned me for what" is the first question anybody
    asks.
    """
    now = now or store.now_ist()
    warning = {"at": store.stamp(now), "by": by or "",
               "why": (why or "").strip()[:REASON_LIMIT]}
    warnings = given(uid) + [warning]
    kv.hset(WARN_KEY, uid, json.dumps(warnings))
    return len(live(warnings, now)), warning


def pardon(uid, now=None):
    """Drop the most recent live warning. Returns (live count after, dropped).

    The newest rather than the oldest: a pardon undoes the warning somebody has
    just argued about, and the oldest is the one about to expire anyway.
    """
    warnings = given(uid)
    for i in range(len(warnings) - 1, -1, -1):
        if is_live(warnings[i], now):
            dropped = warnings.pop(i)
            kv.hset(WARN_KEY, uid, json.dumps(warnings))
            return len(live(warnings, now)), dropped
    return 0, None


def clear(uid=None):
    """Wipe one player's warnings, or everyone's."""
    if uid is None:
        kv.delete(WARN_KEY)
    else:
        kv.hdel(WARN_KEY, uid)


def expires(warning):
    try:
        return datetime.fromisoformat(warning["at"]) + timedelta(days=EXPIRE_DAYS)
    except (TypeError, ValueError, KeyError):
        return None
