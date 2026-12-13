"""`/new` asks the rate, Shooter and Max Tai before the seat picker."""
import random

import table
from tests.support import CYD, HOST, PLAYER, board_for, keyboard_for, tap


def test_new_asks_three_questions_then_offers_the_seats():
    r = table.Room(rng=random.Random(7))

    asked = r.message(HOST, "/new")
    t = r.table_of(HOST)
    assert [e.text for e in asked if isinstance(e, table.Line)] == [table.ASK_RATE]

    shooter = r.message(HOST, "0.2")
    assert board_for(shooter, HOST.user_id).text == table.ASK_SHOOTER
    assert keyboard_for(shooter, HOST.user_id) == ["Yes", "No"]

    maxtai = tap(r, t, HOST, "i", "shooter0")
    assert keyboard_for(maxtai, HOST.user_id) == ["%d Tai" % n for n in range(1, 9)]

    seats = tap(r, t, HOST, "i", "maxtai7")
    assert keyboard_for(seats, HOST.user_id) == PLAYER
    assert "Rate $0.20 · Shooter off · Max tai 7" in board_for(seats, HOST.user_id).text
    assert t.code in board_for(seats, HOST.user_id).text


def test_setup_cannot_be_skipped():
    r = table.Room(rng=random.Random(7))
    r.message(CYD, "/new")

    r.message(CYD, "abc")                              # not a rate: refused, asked again
    for other in ("0", "/board", "/settings"):
        r.message(CYD, other)
    r.message(CYD, "0.5")
    t = r.table_of(CYD)
    again = r.message(CYD, "hello")

    assert t.rate == 0.5 and t.setup == "shooter"
    assert keyboard_for(again, CYD.user_id) == ["Yes", "No"]
    tap(r, t, CYD, "i", "maxtai5")                     # not the open question
    assert t.setup == "shooter"
