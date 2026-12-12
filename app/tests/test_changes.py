"""Live screens (app/core/changes.py, and the filter and catch-up in
app/core/sse.py they rely on). Hubs are driven directly; the route goes
through the whole app with a raw ASGI call, as test_sse.py does, and each
stream test ends with the slot it took given back."""
from __future__ import annotations

import asyncio
import unittest

from app.core import changes, encryption, security, sse
from app.models import login_tokens, sessions, to_iso, utc_now
from app.models.sign_in import SignInRules
from app.tests.route_support import RoutesTestCase, asgi_request

PATH = "/api/changes"
OPENING = b"retry: 5000\n\nevent: changed\ndata: 1\n\n"


class TopicTest(unittest.TestCase):
    def test_what_a_topic_may_be(self) -> None:
        for good in ("jobs", "files", "a", "a1", "snake_case", "a" * 40):
            self.assertTrue(changes.valid(good), good)
        for bad in ("", "Jobs", "1jobs", "_jobs", "a-b", "a b", "a" * 41, "jobs\\n", "jö", "a,b"):
            self.assertFalse(changes.valid(bad), repr(bad))

    def test_parse_reads_a_list_without_repeats(self) -> None:
        self.assertEqual(changes.parse("jobs"), ["jobs"])
        self.assertEqual(changes.parse("jobs,files"), ["jobs", "files"])
        self.assertEqual(changes.parse(" jobs , files,jobs"), ["jobs", "files"])

    def test_parse_refuses_what_it_cannot_read(self) -> None:
        for bad in ("", ",", "jobs,", ",jobs", "jobs,,files", "jobs,Files", "jobs files", "jobs;files"):
            self.assertIsNone(changes.parse(bad), repr(bad))

    def test_parse_refuses_more_than_the_most(self) -> None:
        most = ",".join(f"t{index}" for index in range(changes.MAX_TOPICS))
        self.assertEqual(len(changes.parse(most) or []), changes.MAX_TOPICS)
        self.assertIsNone(changes.parse(most + ",one_more"))
        self.assertEqual(changes.parse(most + ",t0"), most.split(","), "a repeat is not another topic")


class NotifierTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_nudge_goes_to_its_scope_and_the_topics_asked_for(self) -> None:
        notifier = changes.Notifier(4)
        _, watcher = notifier.join("a", ["jobs"])
        _, other_topic = notifier.join("a", ["files"])
        _, other_scope = notifier.join("b", ["jobs"])
        notifier.tell("a", "jobs")
        self.assertEqual(watcher.queue.get_nowait(), sse.event("change", "jobs"))
        self.assertTrue(other_topic.queue.empty())
        self.assertTrue(other_scope.queue.empty())

    async def test_everyone_means_every_scope_but_still_only_who_asked(self) -> None:
        notifier = changes.Notifier(4)
        _, first = notifier.join("a", ["jobs"])
        _, second = notifier.join("b", ["jobs", "files"])
        _, neither = notifier.join("b", ["files"])
        notifier.tell_everyone("jobs")
        self.assertEqual(first.queue.get_nowait(), sse.event("change", "jobs"))
        self.assertEqual(second.queue.get_nowait(), sse.event("change", "jobs"))
        self.assertTrue(neither.queue.empty())

    async def test_what_is_not_a_topic_is_not_sent(self) -> None:
        notifier = changes.Notifier(4)
        _, watcher = notifier.join("a", ["jobs"])
        notifier.tell("a", "Not A Topic")
        notifier.tell_everyone("jobs\nevent: admin")
        self.assertTrue(watcher.queue.empty())

    async def test_telling_a_scope_nobody_is_in_is_harmless(self) -> None:
        notifier = changes.Notifier(4)
        notifier.tell("nobody", "jobs")
        notifier.tell_everyone("jobs")

    async def test_the_cap_is_per_scope(self) -> None:
        notifier = changes.Notifier(1)
        self.assertIsNotNone(notifier.join("a", ["jobs"])[1])
        self.assertIsNone(notifier.join("a", ["jobs"])[1])
        self.assertIsNotNone(notifier.join("b", ["jobs"])[1])

    async def test_a_thread_can_tell_everyone(self) -> None:
        notifier = changes.Notifier(4)
        notifier.loop = asyncio.get_running_loop()
        _, watcher = notifier.join("a", ["jobs"])
        await asyncio.to_thread(notifier.tell_everyone_from_thread, "jobs")
        self.assertEqual(await asyncio.wait_for(watcher.queue.get(), 2), sse.event("change", "jobs"))

    async def test_a_thread_with_no_loop_or_a_closed_one_tells_nobody_and_does_not_fail(self) -> None:
        notifier = changes.Notifier(4)
        notifier.tell_everyone_from_thread("jobs")
        notifier.loop = asyncio.new_event_loop()
        notifier.loop.close()
        notifier.tell_everyone_from_thread("jobs")

    async def test_close_ends_every_stream_and_refuses_new_ones(self) -> None:
        notifier = changes.Notifier(4)
        _, watcher = notifier.join("a", ["jobs"])
        notifier.close()
        self.assertIsNone(watcher.queue.get_nowait())
        self.assertIsNone(notifier.join("a", ["jobs"])[1])
        self.assertIsNone(notifier.join("new", ["jobs"])[1])
        notifier.tell("a", "jobs")
        notifier.close()


class FilterTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_filter_keeps_out_what_a_client_did_not_ask_for(self) -> None:
        hub = sse.Hub()
        client = hub.join(lambda name, data: data == "jobs")
        hub.publish(sse.event("change", "files"), "change", "files")
        hub.publish(sse.event("change", "jobs"), "change", "jobs")
        self.assertEqual(client.queue.qsize(), 1)
        self.assertEqual(client.queue.get_nowait(), sse.event("change", "jobs"))
        self.assertFalse(client.missed, "what was filtered out was not dropped")

    async def test_a_client_with_no_filter_hears_everything(self) -> None:
        hub = sse.Hub()
        client = hub.join()
        hub.publish(sse.event("change", "files"), "change", "files")
        hub.publish(sse.CHANGED)
        self.assertEqual(client.queue.qsize(), 2)

    async def test_publish_all_reaches_every_hub(self) -> None:
        hubs = sse.Hubs()
        first, second = hubs.for_key("a").join(), hubs.for_key("b").join()
        hubs.publish_all(sse.CHANGED)
        self.assertEqual(first.queue.get_nowait(), sse.CHANGED)
        self.assertEqual(second.queue.get_nowait(), sse.CHANGED)

    async def test_a_dropped_event_is_noted(self) -> None:
        hub = sse.Hub()
        client = hub.join()
        for index in range(sse.CLIENT_QUEUE_SIZE):
            hub.publish(str(index).encode())
        self.assertFalse(client.missed)
        hub.publish(b"one too many")
        self.assertTrue(client.missed)

    async def test_the_stream_says_changed_once_after_a_drop(self) -> None:
        hub = sse.Hub()
        client = hub.join()
        for index in range(sse.CLIENT_QUEUE_SIZE + 1):
            hub.publish(str(index).encode())

        async def allowed() -> bool:
            return True

        events = sse.EventStream(hub, client, allowed)._events()
        try:
            seen = [await asyncio.wait_for(events.__anext__(), 2) for _ in range(sse.CLIENT_QUEUE_SIZE)]
            self.assertEqual(seen, [str(index).encode() for index in range(sse.CLIENT_QUEUE_SIZE)])
            self.assertEqual(await asyncio.wait_for(events.__anext__(), 2), sse.CHANGED)
            self.assertFalse(client.missed)
            hub.publish(b"after")
            self.assertEqual(await asyncio.wait_for(events.__anext__(), 2), b"after")
            hub.publish(b"again")
            self.assertEqual(await asyncio.wait_for(events.__anext__(), 2), b"again")
            self.assertTrue(client.queue.empty(), "no second changed without another drop")
        finally:
            await events.aclose()


class StillSignedInTest(RoutesTestCase):
    """The stream's recheck: a session that is still good, for anyone."""

    def credential(self, user_id: int, store: object = None) -> str:
        store = store or self.store
        login = login_tokens.issue_login_token(store, user_id, 3600)
        return login_tokens.redeem_login_token(store, login, SignInRules(3600)).session_credential

    def test_anyone_with_a_session(self) -> None:
        for user_id in (self.owner.id, self.admin.id, self.user.id):
            self.assertTrue(security.still_signed_in(self.manager, self.credential(user_id)))
        self.assertTrue(security.still_signed_in(self.manager, self.credential(self.control_owner.id, self.control)))

    def test_a_session_that_ended(self) -> None:
        credential = self.credential(self.user.id)
        sessions.destroy_session(self.store, credential)
        self.assertFalse(security.still_signed_in(self.manager, credential))

    def test_an_account_that_was_disabled(self) -> None:
        credential = self.credential(self.user.id)
        self.store.update_value("users", self.user.id, lambda record: record.update(disabled_at=to_iso(utc_now())))
        self.assertFalse(security.still_signed_in(self.manager, credential))

    def test_nonsense(self) -> None:
        for credential in ("", "nope", "a.b.c.d"):
            self.assertFalse(security.still_signed_in(self.manager, credential), repr(credential))

    def test_it_does_not_count_as_activity(self) -> None:
        credential = self.credential(self.user.id)
        security.still_signed_in(self.manager, credential)
        self.assertNotIn("last_seen_at", self.store.get("sessions", sessions.split_any_scope(credential)[0]))


class RouteTest(RoutesTestCase, unittest.IsolatedAsyncioTestCase):
    async def open(self, topics: str = "jobs", cookie: str | None = None):
        exchange, task = asgi_request(self.app, PATH, self.user_cookie if cookie is None else cookie, query=f"topics={topics}")
        self.addAsyncCleanup(self.finish, exchange, task)
        await exchange.wait_for_body(OPENING)
        return exchange, task

    @staticmethod
    async def finish(exchange, task) -> None:
        exchange.disconnected.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)

    def hub(self) -> sse.Hub:
        return self.app.state.changes.hubs.for_key(self.iid)

    async def test_the_stream_as_the_contract_says(self) -> None:
        exchange, _ = await self.open()
        self.assertEqual(exchange.status, 200)
        self.assertEqual(exchange.headers["content-type"], "text/event-stream")
        self.assertEqual(exchange.headers["cache-control"], "no-store")
        self.assertEqual(exchange.headers["x-accel-buffering"], "no")
        self.assertEqual(len(self.hub().clients), 1)

    async def test_a_page_hears_only_its_topics_in_its_own_scope(self) -> None:
        exchange, _ = await self.open("jobs,files")
        notifier = self.app.state.changes
        notifier.tell(self.iid, "other")
        notifier.tell("somewhere_else", "jobs")
        notifier.tell(self.iid, "files")
        await exchange.wait_for_body(OPENING + sse.event("change", "files"))
        self.assertEqual(exchange.body, OPENING + sse.event("change", "files"))

    async def test_bad_topics_are_refused(self) -> None:
        for topics in ("", ",", "Jobs", "jobs,,files", ",".join(f"t{index}" for index in range(33))):
            status, body = self.call("GET", f"{PATH}?topics={topics}", cookie=self.user_cookie)
            self.assertEqual(status, 400, topics)
            self.assertEqual(body["error"], "bad_topics")
        status, _ = self.call("GET", PATH, cookie=self.user_cookie)
        self.assertEqual(status, 400, "no topics at all")
        self.assertEqual(len(self.hub().clients), 0)

    async def test_only_a_browser_session(self) -> None:
        exchange, task = asgi_request(self.app, PATH, "", query="topics=jobs")
        await asyncio.wait_for(task, 5)
        self.assertEqual(exchange.status, 401)
        status, _ = self.call("GET", f"{PATH}?topics=jobs", key=self.user_key)
        self.assertIn(status, (401, 403))
        self.assertEqual(len(self.hub().clients), 0)

    async def test_over_the_cap(self) -> None:
        self.app.state.changes.hubs.max_clients = 1
        await self.open()
        exchange, task = asgi_request(self.app, PATH, self.user_cookie, query="topics=jobs")
        await asyncio.wait_for(task, 5)
        self.assertEqual(exchange.status, 503)

    async def test_a_disconnect_frees_the_slot(self) -> None:
        exchange, task = await self.open()
        self.assertEqual(len(self.hub().clients), 1)
        exchange.disconnected.set()
        await asyncio.wait_for(task, 5)
        self.assertEqual(self.hub().clients, set())

    async def test_the_stream_ends_when_the_session_does(self) -> None:
        self.hub().tick_seconds = 0.02
        login = login_tokens.issue_login_token(self.store, self.user.id, 3600)
        credential = login_tokens.redeem_login_token(self.store, login, SignInRules(3600)).session_credential
        sealed = encryption.xchacha_encrypt_string(encryption.subkey(self.cfg.secret_key, encryption.PURPOSE_COOKIE), credential)
        exchange, task = await self.open(cookie=f"{self.cfg.session_cookie_name}={sealed}")
        sessions.destroy_session(self.store, credential)
        await asyncio.wait_for(task, 5)
        self.assertEqual(self.hub().clients, set())

    async def test_a_disabled_account_ends_the_stream(self) -> None:
        self.hub().tick_seconds = 0.02
        exchange, task = await self.open()
        self.store.update_value("users", self.user.id, lambda record: record.update(disabled_at=to_iso(utc_now())))
        await asyncio.wait_for(task, 5)
        self.assertEqual(self.hub().clients, set())
