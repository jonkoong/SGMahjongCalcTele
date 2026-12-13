"""The transport must survive a bad network and a restart."""

import time

import pytest
import requests
from telebot import apihelper
from telebot.apihelper import ApiTelegramException

import mjbot
import table
from tests.fakes import FakeBot
from tests.support import GUEST, HOST, seated_four, seated_table, tap_end_exit


def refused(method, description):
    """The way telebot itself raises when Telegram says no."""
    return ApiTelegramException(method, {}, {"error_code": 400, "description": description})


class ExplodingBot(FakeBot):
    """Telegram refuses the first call it gets, the way it does to a stale tap."""

    def __init__(self):
        FakeBot.__init__(self)
        self.blown = 0

    def answer_callback_query(self, callback_query_id, text=None, **kwargs):
        self.blown += 1
        raise refused("answerCallbackQuery", "query is too old")

    def edit_message_text(self, text=None, chat_id=None, message_id=None, reply_markup=None):
        self.blown += 1
        raise refused("editMessageText", "message is not modified")

    def send_message(self, chat_id, text, reply_markup=None):
        self.blown += 1
        raise refused("sendMessage", "Bad Request: chat not found")


# A dead callback id must not take the poller down with it.
def test_a_refusal_that_telegram_wont_accept_is_ignored():
    r, t = seated_table()
    bot = ExplodingBot()
    delivery = mjbot.Delivery(bot)
    effects = r.tap(GUEST, table.token("s", t.code, t.version, 0))
    delivery.run(effects, callback_id="stale-id")        # must not raise
    assert bot.blown == 1


# The same defect one layer earlier: a payload this bot never wrote reached `parse_token`, raised
# on `int("x")`, and escaped into the poll loop, discarding every update queued behind it. Telegram
# redelivers whatever an old keyboard carried, so an unreadable payload gets the refusal an unknown
# kind already gets.
@pytest.mark.parametrize("data", ["a.CODE.x.y", "junk", "w.NBT5.3", ""])
def test_a_payload_the_bot_never_writes_refuses_like_any_other_tap(data):
    r, t = seated_table()

    effects = r.tap(HOST, data)

    assert any(isinstance(e, table.Toast) for e in effects), "a refusal, not a crash"
    assert effects[0].text == "Error, please try again.", \
        "the one popup that keeps words: nothing in this payload names a session, "\
        "so there is no screen to draw"
    assert t.log == [] and t.pending is None, "and nothing moved"


# One unreachable DM must not stop the other three getting the Board.
def test_one_unreachable_chat_does_not_stop_the_rest_of_the_fanout():
    r, t = seated_table()

    class OneBadChat(FakeBot):
        def edit_message_text(self, text=None, chat_id=None, message_id=None, reply_markup=None):
            if chat_id == HOST.user_id:
                raise refused("editMessageText", "Bad Request: bot was kicked")
            return FakeBot.edit_message_text(self, text=text, chat_id=chat_id,
                                             message_id=message_id,
                                             reply_markup=reply_markup)

    bot = OneBadChat()
    delivery = mjbot.Delivery(bot)
    delivery.run(r.message(HOST, "/board"))                    # both Boards go out fresh
    held = delivery.boards[HOST.user_id].message_id
    r.tap(HOST, table.token("w", t.code, t.version, 0))         # now both need an edit
    effects = r.tap(HOST, table.token("a", t.code, t.version, "t2"))
    delivery.run(effects)                                      # must not raise
    assert [chat for chat, _, _, _ in bot.edited] == [GUEST.user_id]
    assert delivery.boards[HOST.user_id].message_id == held    # untouched, retried next refresh


# A stalled request must give up in seconds, not half a minute.
def test_a_stalled_api_call_gives_up_within_ten_seconds():
    from telebot import apihelper
    assert apihelper.READ_TIMEOUT <= 10
    assert apihelper.CONNECT_TIMEOUT <= 10


# Taps queued before a *cold start* describe Tables that went with the old process. A poll
# restarted inside this process is the other case: those Tables are alive and the taps name them.
def test_updates_queued_before_a_restart_are_skipped():
    options = mjbot.polling_kwargs()
    assert options["skip_pending"] is True
    assert options["non_stop"] is True
    assert mjbot.polling_kwargs(first=False)["skip_pending"] is False


# Telebot sleeps `interval` after every poll, so a tap landing in that sleep waited it out.
def test_polling_does_not_sleep_between_polls():
    assert mjbot.polling_kwargs()["interval"] == 0


# --- resend only what provably never arrived --------------------------------------------------
SEND ="https://api.telegram.org/botX/sendMessage"
GETU = "https://api.telegram.org/botX/getUpdates"


class NetSession:
    """Records every attempt and fails the way the route to Telegram fails here."""

    def __init__(self, fails):
        self.fails = list(fails)
        self.attempts = []

    def request(self, method, url, params=None, files=None, timeout=None, proxies=None):
        self.attempts.append((method, url, timeout))
        failure = self.fails.pop(0) if self.fails else None
        if failure:
            raise failure
        return "response"


def net(monkeypatch, fails):
    session = NetSession(fails)
    monkeypatch.setattr(apihelper, "_get_req_session", lambda reset=False: session)
    return session


# Telegram may already have delivered it; a resend prints the win twice. Giving up must
# still say so, because a dropped line is a missing record.
def test_a_send_that_times_out_is_not_resent(monkeypatch):
    session = net(monkeypatch, [requests.exceptions.ReadTimeout()] * 5)
    with pytest.raises(requests.exceptions.ReadTimeout):
        mjbot._request("post", SEND, params={}, files=None, timeout=(10, 10), proxies=None)
    assert len(session.attempts) == 1


# A connect failure never reached Telegram, so trying again is safe.
def test_a_send_that_never_connected_is_resent(monkeypatch):
    session = net(monkeypatch, [requests.exceptions.ConnectTimeout()])
    mjbot._request("post", SEND, params={}, files=None, timeout=(10, 10), proxies=None)
    assert len(session.attempts) == 2


# A held getUpdates is not a stalled call; the read must outlast the hold.
def test_long_polling_reads_longer_than_it_holds(monkeypatch):
    session = net(monkeypatch, [])
    mjbot._request("get", GETU, params={}, files=None, timeout=(10, 10), proxies=None)
    assert session.attempts[0][2][1] >= mjbot.polling_kwargs()["long_polling_timeout"] + 10


# Polling is harmless to repeat, so it gets the patient retry budget.
def test_a_timed_out_poll_is_retried(monkeypatch):
    session = net(monkeypatch, [requests.exceptions.ReadTimeout()])
    mjbot._request("get", GETU, params={}, files=None, timeout=(10, 15), proxies=None)
    assert len(session.attempts) >= 2


# A dead route to one DM must not strand the others or kill the poller.
def test_a_network_error_on_one_chat_does_not_stop_the_others(monkeypatch):
    r, t = seated_table()

    class Dying(FakeBot):
        def send_message(self, chat_id, text, reply_markup=None):
            if chat_id == HOST.user_id:
                raise requests.exceptions.ReadTimeout()
            return FakeBot.send_message(self, chat_id, text, reply_markup=reply_markup)

    bot = Dying()
    mjbot.Delivery(bot).run(r.message(HOST, "/board"))         # must not raise
    assert [chat for chat, _, _ in bot.sent] == [GUEST.user_id]


# --- a Board that did not land must not stay wrong --------------------------------------------

class FlakyEdits(FakeBot):
    """HOST's first edit dies on the route, the rest arrive."""

    def __init__(self):
        FakeBot.__init__(self)
        self.died = False

    def edit_message_text(self, text=None, chat_id=None, message_id=None, reply_markup=None):
        if chat_id == HOST.user_id and not self.died:
            self.died = True
            raise requests.exceptions.ReadTimeout()
        return FakeBot.edit_message_text(self, text=text, chat_id=chat_id,
                                         message_id=message_id, reply_markup=reply_markup)


def both_boards_out(r, delivery):
    delivery.run(r.message(HOST, "/board"))


def edited_chats(bot):
    return [chat for chat, _, _, _ in bot.edited]


# One DM must not sit on a dead keyboard because a packet went missing.
def test_a_board_that_never_landed_is_pushed_again_on_the_next_beat():
    r, t = seated_table()
    bot = FlakyEdits()
    delivery = mjbot.Delivery(bot)
    both_boards_out(r, delivery)

    delivery.run(r.tap(HOST, table.token("w", t.code, t.version, 0)))   # HOST's edit times out
    assert edited_chats(bot) == [GUEST.user_id]

    delivery.reconcile()

    assert edited_chats(bot) == [GUEST.user_id, HOST.user_id]


# Reconciling a Board that is already current is a wasted call Telegram refuses.
def test_reconcile_leaves_a_board_that_is_already_right_alone():
    r, t = seated_table()
    bot = FakeBot()
    delivery = mjbot.Delivery(bot)
    both_boards_out(r, delivery)

    delivery.reconcile()
    delivery.reconcile()

    assert bot.edited == []


# Nobody has to tap for the beat to do its job.
def test_the_beat_fixes_a_dropped_board_with_no_further_taps():
    r, t = seated_table()
    bot = FlakyEdits()
    delivery = mjbot.Delivery(bot)
    both_boards_out(r, delivery)
    delivery.run(r.tap(HOST, table.token("w", t.code, t.version, 0)))
    assert edited_chats(bot) == [GUEST.user_id]

    mjbot.start_reconciler(delivery, interval=0.02)

    for _ in range(200):
        if HOST.user_id in edited_chats(bot):
            break
        time.sleep(0.01)
    assert HOST.user_id in edited_chats(bot)


# --- a dead route must not make every player wait on it ---------------------------------------
class FrozenClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class RouteDown(FakeBot):
    """Edits die while the route is down; `up` flips it back."""

    def __init__(self, up=True, script=None):
        FakeBot.__init__(self)
        self.up = up
        self.script = script
        self.drop = None                 # a chat whose edits die while the others arrive
        self.attempted = 0

    def edit_message_text(self, text=None, chat_id=None, message_id=None, reply_markup=None):
        self.attempted += 1
        dying = (not self.script.pop(0)) if self.script else not self.up
        if dying or chat_id == self.drop:
            raise requests.exceptions.ReadTimeout()
        return FakeBot.edit_message_text(self, text=text, chat_id=chat_id,
                                         message_id=message_id, reply_markup=reply_markup)


def board_needs_an_edit(r, delivery):
    """Fresh Boards first, then a tap that can only be delivered by editing them."""
    delivery.run(r.message(HOST, "/board"))
    delivery.run(r.tap(HOST, table.token("w", r.table_of(HOST).code,
                                         r.table_of(HOST).version, 0)))


# One stalled call freezing the table made the bot look crashed. A stall is one batch; two in a row
# are an outage.
def test_two_lost_batches_hold_the_route_instead_of_stalling_every_tap():
    r, t = seated_table()
    clock, bot = FrozenClock(), RouteDown(up=False)
    delivery = mjbot.Delivery(bot, clock=clock)

    board_needs_an_edit(r, delivery)

    assert bot.attempted == 2                                   # both seats tried, side by side
    delivery.reconcile()                                        # the beat's try is the second stall in a row
    attempted = bot.attempted
    assert attempted > 2
    delivery.reconcile()
    assert bot.attempted == attempted                           # held: not even an attempt


# One stall is one event however many calls were in flight: a blip killing a win's four Boards is a
# single failure, or any hiccup would hold the whole table.
def test_one_batch_of_lost_boards_is_one_failure_not_many():
    r, t = seated_four()
    clock, bot = FrozenClock(), RouteDown(up=True)
    delivery = mjbot.Delivery(bot, clock=clock)
    delivery.run(r.message(HOST, "/board"))
    bot.up = False

    delivery.run(r.tap(HOST, table.token("w", t.code, t.version, 0)))

    assert bot.attempted == 4                                    # all four tried, side by side
    assert not delivery._held()                                  # and one stall is not yet "down"
    assert delivery.failures == 1


# Holding is temporary; when the route is back the dirty Boards go out.
def test_the_beat_delivers_what_the_outage_swallowed():
    r, t = seated_table()
    clock, bot = FrozenClock(), RouteDown(up=False)
    delivery = mjbot.Delivery(bot, clock=clock)
    board_needs_an_edit(r, delivery)

    clock.advance(mjbot.BREAKER_COOLDOWN + 1)
    bot.up = True
    delivery.reconcile()

    assert sorted(edited_chats(bot)) == sorted([HOST.user_id, GUEST.user_id])


# A line never sent is safe to send late; one that timed out is not. The parked queue is exercised
# by a refusal.
def test_a_line_written_during_an_outage_arrives_afterwards():
    r, t = seated_table()
    clock, bot = FrozenClock(), RouteDown(up=False)
    delivery = mjbot.Delivery(bot, clock=clock)
    board_needs_an_edit(r, delivery)
    delivery.reconcile()                                        # the beat fails too: the breaker is open now
    sent_before = len(bot.sent)

    delivery.run(r.message(GUEST, "/end"))                  # the draft Al left open refuses Bo at the ask
    assert len(bot.sent) == sent_before                          # nothing was even attempted

    clock.advance(mjbot.BREAKER_COOLDOWN + 1)
    bot.up = True
    delivery.reconcile()

    assert [text for _, text, _ in bot.sent[sent_before:]] == \
        ["Game cannot end when someone is entering a win — Al is entering a win."]


# Two isolated hiccups are not an outage; only failures in a row count.
def test_a_delivery_that_gets_through_clears_the_streak():
    r, t = seated_table()
    clock, bot = FrozenClock(), RouteDown(script=[False, True])
    delivery = mjbot.Delivery(bot, clock=clock)

    board_needs_an_edit(r, delivery)                            # dies once, then lands
    bot.script = [False, True]
    delivery.run(r.tap(HOST, table.token("a", t.code, t.version, "t2")))

    assert bot.attempted == 4                                   # 2 + 2: nothing was held back


# `/end` zeroes the balances its settlement was computed from, so a settlement write that dies is
# the only copy of the night's money lost: `/history` reads a zeroed Board and `/end` says the
# night is empty. An edit that died mid-call is safe to retry because it names the message it
# writes; the at-most-once rule is about duplicate sends.
def test_a_settlement_whose_edit_died_is_said_on_the_beat():
    r, t = seated_table()
    clock, bot = FrozenClock(), RouteDown(up=True)
    delivery = mjbot.Delivery(bot, clock=clock)
    delivery.run(r.message(HOST, "/board"))
    for kind, meaning in (("w", 0), ("a", "t3"), ("p", 1)):     # Al wins 3 Tai off Bo
        delivery.run(r.tap(HOST, table.token(kind, t.code, t.version, meaning)))

    def settled():
        return sorted(c for c, _, text, _ in bot.edited if " · settled" in text)

    bot.drop = HOST.user_id                                     # Al's edit dies mid-call
    delivery.run(r.tap(HOST, table.token("k", t.code, t.version, "reset")))
    bot.drop = None

    assert settled() == [GUEST.user_id], "Al's settlement is the one that died"
    assert len(delivery.owed) == 1, "parked for the beat, not discarded"

    delivery.reconcile()

    assert settled() == sorted([HOST.user_id, GUEST.user_id]), "the beat said it after all"
    assert delivery.owed == []


# A Table closed while the route is down must not keep showing its score: the notice replaces what
# the chat was owed, leaving the beat nothing stale to push.
def test_a_table_closed_during_an_outage_stops_showing_up_once_the_route_returns():
    r, t = seated_table()
    clock, bot = FrozenClock(), RouteDown(up=False)
    delivery = mjbot.Delivery(bot, clock=clock)
    board_needs_an_edit(r, delivery)                            # the breaker is open now
    delivery.run(r.tap(HOST, table.token("x", t.code, t.version, "c")))     # that tap left a draft, and a
    #                                                            Draft now refuses a close, so cancel it
    delivery.run(tap_end_exit(r, t, HOST, table.CLOSE_SESSION))
    delivery.reconcile()                                        # still down: nothing attempted
    assert bot.edited == []

    clock.advance(mjbot.BREAKER_COOLDOWN + 1)
    bot.up = True
    delivery.reconcile()

    texts = [text for _, _, text, _ in bot.edited]
    assert len(texts) == 2 and all("Closed" in text for text in texts)


# The retry is bounded: a parked write Telegram will never take (a deleted message, a chat that
# blocked the bot) would otherwise sit at the head of the queue and strand everything behind it.
def test_a_parked_write_telegram_wont_take_is_given_up_on():
    r, t = seated_table()
    clock, bot = FrozenClock(), RouteDown(up=True)
    delivery = mjbot.Delivery(bot, clock=clock)
    delivery.run(r.message(HOST, "/board"))
    for kind, meaning in (("w", 0), ("a", "t3"), ("p", 1)):
        delivery.run(r.tap(HOST, table.token(kind, t.code, t.version, meaning)))
    bot.up = False                                              # the route dies on edits
    delivery.run(r.tap(HOST, table.token("k", t.code, t.version, "reset")))
    assert delivery.owed, "both settlements are parked, having never landed"

    for _ in range(2):                                          # a bad minute is not a give-up
        clock.advance(mjbot.BREAKER_COOLDOWN + 1)
        delivery.reconcile()
    assert delivery.owed, "still trying"

    for _ in range(10):                                         # a message that is gone is gone
        clock.advance(mjbot.BREAKER_COOLDOWN + 1)
        delivery.reconcile()

    assert delivery.owed == [], "the queue moves on rather than hold tonight's writes behind it"


class TokenQuotingBot(FakeBot):
    """The way `requests` reports a dead connection: the URL, token and all."""

    def send_message(self, chat_id, text, reply_markup=None):
        raise requests.exceptions.ConnectionError(
            "HTTPSConnectionPool(host='api.telegram.org', port=443): Max retries exceeded "
            "with url: /bot%s/sendMessage" % mjbot.config.token)


def test_a_dropped_write_logs_the_failure_without_the_token(capsys, monkeypatch):
    monkeypatch.setattr(mjbot.config, "token", "123456:AA-a-live-token")
    delivery = mjbot.Delivery(TokenQuotingBot())

    delivery.run([table.Line(1, "One")])

    logged = capsys.readouterr().out
    assert "dropped" in logged                            # the line is still there to read
    assert "AA-a-live-token" not in logged
    assert "<token>" in logged
