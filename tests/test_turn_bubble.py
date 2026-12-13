"""telegram-rich 1.4 turn bubble: one bubble per Hermes turn (draft in root DM, edit-bubble elsewhere)."""

import asyncio
import sys
import types
import unittest
import unittest.mock
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT.parent))

from telegram_rich_replies import turn_bubble as tb, media as plugin


class SendResult:
    def __init__(self, success, message_id=None, error=None, retryable=False, retry_after=None, raw_response=None):
        self.success, self.message_id, self.error = success, message_id, error
        self.retryable, self.retry_after, self.raw_response = retryable, retry_after, raw_response


@pytest.fixture(autouse=True)
def isolated_wire(monkeypatch):
    base = sys.modules["gateway.platforms.base"]
    monkeypatch.setattr(base, "SendResult", SendResult, raising=False)

DM, GROUP = "1001", "-100500"
TOPIC = {"thread_id": "77"}


class Wire:
    """Fake Bot API surface below the plugin: records every call, scripted failures."""

    def __init__(self, config, draft_ok=True):
        self.config = config
        self.calls = []
        self.draft_ok = draft_ok
        self.edit_results = []
        self._next = 100

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self._next += 1
        self.calls.append(("send", chat_id, content, (metadata or {}).get("thread_id")))
        return SendResult(True, str(self._next))

    async def edit_message(self, chat_id, message_id, content, *, finalize=False, metadata=None):
        self.calls.append(("edit", chat_id, message_id, content))
        return self.edit_results.pop(0) if self.edit_results else SendResult(True, message_id)

    async def send_draft(self, chat_id, draft_id, content, metadata=None):
        if self.config.extra.get("rich_drafts") and await self._try_send_rich_draft(chat_id, draft_id, content, metadata):
            return SendResult(True, None)
        self.calls.append(("draft", chat_id, draft_id, content))
        return SendResult(self.draft_ok, None, None if self.draft_ok else "draft_rejected")

    async def _try_send_rich_draft(self, chat_id, draft_id, content, metadata):
        self.calls.append(("rdraft", chat_id, draft_id, content))
        return self.draft_ok

    async def delete_message(self, chat_id, message_id):
        self.calls.append(("delete", chat_id, message_id, None))
        return True

    def supports_draft_streaming(self, chat_type=None, metadata=None):
        return chat_type in ("private", "dm")

    async def send_animation(self, chat_id, url, **kw): return SendResult(True, "a")
    async def send_image(self, chat_id, url, **kw): return SendResult(True, "i")
    @staticmethod
    def extract_images(content): return [], content
    def format_message(self, content): return content
    async def _try_send_rich(self, chat_id, content, reply_to, metadata): return None
    def _needs_rich_rendering(self, content): return False
    def _should_attempt_rich(self, content, metadata=None): return True
    def _rich_transport_available(self): return True
    def _send_flood_cooldown_remaining(self, chat_id): return None
    def _rich_content_ok(self, content): return True


def make(draft_ok=True, enabled=True, **extra):
    cls = plugin.rich_adapter.rich_subclass(Wire, plugin.RichTelegramMixin)
    cfg = types.SimpleNamespace(extra={"turn_bubble": enabled, **extra})
    a = cls(cfg)
    a.draft_ok = draft_ok
    a.TB_EDIT_INTERVAL = a.TB_DRAFT_INTERVAL = 0.05
    return a


# Same function names as gateway/run_turn_runner.py: the plugin keys on them.
async def _send_progress_text(a, chat, text, md=None):
    return await a.send(chat_id=chat, content=text, reply_to=None, metadata=md)


async def _edit_progress_message(a, chat, mid, text, md=None):
    return await a.edit_message(chat_id=chat, message_id=mid, content=text, finalize=True, metadata=md)


async def runner_turn(a, chat, md=None, final="Готово: ответ.\n\n![схема](https://x.example/d.mp4)"):
    """What TurnRunner + stream consumer do for: 3 tools, commentary (bubble reset), 1 tool, final."""
    r = await _send_progress_text(a, chat, "💻 terminal: ls", md)
    mid = r.message_id
    await _edit_progress_message(a, chat, mid, "💻 terminal: ls\n🔍 search: hermes", md)
    await asyncio.sleep(0.06)
    await _edit_progress_message(a, chat, mid, "💻 terminal: ls\n🔍 search: hermes\n📖 read: a.py", md)
    await a.send(chat, "Нашёл причину, правлю.", metadata={**(md or {}), "_interim_send": True})
    r2 = await _send_progress_text(a, chat, "✍️ write: a.py", md)  # core reset its bubble
    await asyncio.sleep(0.06)
    await a.send(chat, final, metadata=md)
    return r, r2


def kinds(a):
    return [c[0] for c in a.calls]


class DraftPathTest(unittest.IsolatedAsyncioTestCase):
    async def test_root_dm_progress_is_draft_final_is_one_message(self):
        a = make()
        r, r2 = await runner_turn(a, DM)
        self.assertEqual(r.message_id, r2.message_id)            # bubble reset folded in
        self.assertTrue(str(r.message_id).startswith("tb-draft:"))
        sends = [c for c in a.calls if c[0] == "send"]
        self.assertEqual(len(sends), 1)                           # only the final persisted
        self.assertIn("d.mp4", sends[0][2])                        # MP4 kept inline in the rich final
        drafts = [c for c in a.calls if c[0] == "draft"]
        self.assertGreaterEqual(len(drafts), 2)
        self.assertEqual(len({c[2] for c in drafts}), 1)           # same draft_id -> animated
        self.assertIn("✍️ write: a.py", drafts[-1][3])
        self.assertIn("💬 Нашёл причину", drafts[-1][3])
        self.assertNotIn("edit", kinds(a))

    async def test_draft_rejected_latches_and_falls_back_to_edit_bubble(self):
        a = make(draft_ok=False)
        await runner_turn(a, DM)
        self.assertEqual(kinds(a).count("draft"), 1)               # tried once
        self.assertIn(("1001", None), a._tb_no_draft)
        a.calls.clear()
        await runner_turn(a, DM)                                    # next turn: no draft attempt
        self.assertNotIn("draft", kinds(a))
        self.assertEqual(kinds(a).count("send"), 1)                 # final edits the existing bubble
        self.assertIn("Готово: ответ", a.calls[-1][3])

    async def test_consumer_drafts_fold_into_the_single_progress_draft(self):
        a = make()
        await _send_progress_text(a, DM, "💻 terminal: ls")
        await asyncio.sleep(0.06)
        await a.send_draft(DM, 999, "Смотрю код", None)               # stream consumer frame
        drafts = [c for c in a.calls if c[0] == "draft"]
        self.assertEqual({c[2] for c in drafts}, {drafts[0][2]})       # consumer's draft_id never on the wire
        self.assertNotIn(999, {c[2] for c in drafts})
        self.assertIn("Смотрю код", drafts[-1][3])
        self.assertIn("💻 terminal: ls", drafts[-1][3])
        await a.send(DM, "ok")

    async def test_idle_draft_is_refreshed_before_it_expires(self):
        a = make()
        old = tb.DRAFT_REFRESH_S
        tb.DRAFT_REFRESH_S = 0.05
        try:
            await _send_progress_text(a, DM, "💻 terminal: sleep 60")
            await asyncio.sleep(0.18)
        finally:
            tb.DRAFT_REFRESH_S = old
        self.assertGreaterEqual(kinds(a).count("draft"), 3)
        await a.send(DM, "ok")


class EditPathTest(unittest.IsolatedAsyncioTestCase):
    async def test_topic_one_bubble_collapsed_details_and_final_edit(self):
        a = make()
        r, r2 = await runner_turn(a, DM, md=TOPIC)
        self.assertNotIn("draft", kinds(a))                         # topics never draft
        sends = [c for c in a.calls if c[0] == "send"]
        self.assertEqual(len(sends), 1)                             # one persistent bubble
        self.assertEqual({s[3] for s in sends}, {"77"})             # message_thread_id kept
        self.assertEqual(r.message_id, r2.message_id)
        bubble = sends[0][2]
        self.assertTrue(bubble.startswith(tb.STATUS_WORKING))
        self.assertIn("<details><summary>", bubble)                 # collapsed (no open attr)
        self.assertNotIn("<details open", bubble)
        edits = [c for c in a.calls if c[0] == "edit"]
        self.assertTrue(all(e[2] == r.message_id for e in edits))
        self.assertTrue(edits[-1][3].startswith("Готово: ответ."))
        self.assertIn("d.mp4", edits[-1][3])

    async def test_group_uses_edit_bubble(self):
        a = make()
        await runner_turn(a, GROUP)
        self.assertNotIn("draft", kinds(a))
        self.assertEqual(kinds(a).count("send"), 1)
        self.assertTrue(a.calls[-1][3].startswith("Готово: ответ."))

    async def test_edits_are_throttled(self):
        a = make()
        a.TB_EDIT_INTERVAL = 10
        r = await _send_progress_text(a, GROUP, "t0")
        for i in range(1, 8):
            await _edit_progress_message(a, GROUP, r.message_id, "\n".join(f"t{j}" for j in range(i + 1)))
        self.assertEqual(kinds(a).count("edit"), 0)                 # all coalesced into a pending flush
        a.TB_EDIT_INTERVAL = 0.01
        turn = a._tb_turns[(GROUP, None)]
        turn.task.cancel()
        turn.task = None
        await a._tb_flush(turn, GROUP, force=True)
        self.assertEqual(kinds(a).count("edit"), 1)
        self.assertIn("t7", a.calls[-1][3])

    async def test_429_backs_off_and_retries_without_new_message(self):
        a = make()
        r = await _send_progress_text(a, GROUP, "t0")
        a.edit_results = [SendResult(False, None, "Flood control exceeded. Retry after 0.1", retry_after=0.1)]
        await asyncio.sleep(0.06)
        await _edit_progress_message(a, GROUP, r.message_id, "t0\nt1")
        self.assertEqual(kinds(a).count("edit"), 1)
        await asyncio.sleep(0.2)
        self.assertEqual(kinds(a).count("edit"), 2)                 # retried after retry_after
        self.assertEqual(kinds(a).count("send"), 1)                 # still one bubble
        self.assertIn("t1", a.calls[-1][3])

    async def test_permanent_edit_error_is_not_attempted_again(self):
        a = make()
        r = await _send_progress_text(a, GROUP, "t0")
        a.edit_results = [SendResult(False, None, "Bad Request: message to edit not found")]
        await asyncio.sleep(0.06)
        res = await _edit_progress_message(a, GROUP, r.message_id, "t0\nt1")
        self.assertFalse(res.success)
        self.assertEqual(kinds(a), ["send", "edit"])
        out = await a.send(GROUP, "t2")
        self.assertTrue(out.success)
        self.assertEqual(out.message_id, r.message_id)

    async def test_overflow_keeps_newest_lines_under_limit(self):
        a = make()
        r = await _send_progress_text(a, GROUP, "x")
        lines = [f"💻 terminal: {'y' * 90} #{i}" for i in range(200)]
        await asyncio.sleep(0.06)
        await _edit_progress_message(a, GROUP, r.message_id, "\n".join(lines))
        body = a.calls[-1][3]
        self.assertLess(len(body), 4096)
        self.assertIn("#199", body)
        self.assertIn("ещё", body)
        self.assertIn("(200)", body)
        d = tb.render_draft(lines)
        self.assertLess(len(d), 4096)
        self.assertIn("#199", d)

    async def test_tool_text_is_escaped_inside_details(self):
        self.assertIn("&lt;script&gt;", tb.render_bubble(["<script>x</script>"]))


async def _drain_progress_on_cancel(a, chat, text, md=None):  # TurnRunner end-of-turn drain
    return await _send_progress_text(a, chat, text, md)


async def _progress_send_or_edit(a, chat, text, md=None):  # TurnRunner normal tick
    return await _send_progress_text(a, chat, text, md)


# Same frame names as gateway/stream_consumer*.py (v0.22.0): the plugin reads is_turn_final from them.
async def _send_or_edit(a, chat, text, md, *, is_turn_final, mid=None, finalize=True):
    if mid is not None:
        return await a.edit_message(chat, mid, text, finalize=finalize, metadata=md)
    meta = {**(md or {}), "notify": True} if finalize else {**(md or {}), "expect_edits": True}
    return await a.send(chat, text, metadata=meta)


async def _seal_overflow_heads(a, chat, text, md, mid):
    return await _send_or_edit(a, chat, text, md, is_turn_final=False, mid=mid)


class StreamingTest(unittest.IsolatedAsyncioTestCase):
    """streaming.enabled=true: consumer previews/segments never close the turn; only the final does."""

    async def edit_turn(self, chat, md):
        a = make()
        await _send_progress_text(a, chat, "💻 terminal: ls", md)
        prev = await _send_or_edit(a, chat, "Смотрю код", md, is_turn_final=False, finalize=False)
        self.assertTrue(prev.message_id.startswith("tb-live:"))          # no real preview message
        await asyncio.sleep(0.06)
        await _send_or_edit(a, chat, "Смотрю код, ", md, is_turn_final=False, mid=prev.message_id,
                            finalize=False)
        await _send_or_edit(a, chat, "Смотрю код, нашёл.", md, is_turn_final=False, mid=prev.message_id)
        await _send_progress_text(a, chat, "✍️ write: a.py", md)        # core reset after on_new_message
        await asyncio.sleep(0.06)
        prev2 = await _send_or_edit(a, chat, "Итог", md, is_turn_final=False, finalize=False)
        fin = await _send_or_edit(a, chat, "Итог: готово ![s](https://x.example/d.mp4)", md,
                                  is_turn_final=True, mid=prev2.message_id)
        return a, fin

    async def test_topic_and_group_keep_the_same_message_id(self):
        for chat, md in ((DM, TOPIC), (GROUP, None)):
            a, fin = await self.edit_turn(chat, md)
            sends = [c for c in a.calls if c[0] == "send"]
            self.assertEqual(len(sends), 1, (chat, kinds(a)))
            self.assertTrue(sends[0][2].startswith(tb.STATUS_WORKING))
            self.assertEqual(fin.message_id, "101")
            edits = [c for c in a.calls if c[0] == "edit"]
            self.assertTrue(edits[-1][3].startswith("Итог: готово"))
            self.assertIn("d.mp4", edits[-1][3])
            self.assertIn("💬 Смотрю код, нашёл.", edits[-2][3])  # preamble folded into the preview

    async def test_root_dm_drafts_plus_one_final(self):
        a = make()
        await _send_progress_text(a, DM, "💻 terminal: ls")
        await a.send_draft(DM, 5, "Смотрю код", None)
        await _send_or_edit(a, DM, "Смотрю код, нашёл.", None, is_turn_final=False)   # draft-mode preamble
        await _send_progress_text(a, DM, "✍️ write: a.py")
        await a.send_draft(DM, 6, "Итог", None)
        await _send_or_edit(a, DM, "Итог: готово ![s](https://x.example/d.mp4)", None, is_turn_final=True)
        sends = [c for c in a.calls if c[0] == "send"]
        self.assertEqual(len(sends), 1)
        self.assertIn("d.mp4", sends[0][2])
        self.assertNotIn("edit", kinds(a))
        self.assertEqual(len({c[2] for c in a.calls if c[0] == "draft"}), 1)

    async def test_long_final_head_is_persisted_and_tail_passes(self):
        a = make()
        await _send_progress_text(a, GROUP, "t0")
        prev = await _send_or_edit(a, GROUP, "A" * 50, None, is_turn_final=False, finalize=False)
        head = await _seal_overflow_heads(a, GROUP, "HEAD", None, prev.message_id)
        self.assertFalse(str(head.message_id).startswith("tb-"))
        tail = await _send_or_edit(a, GROUP, "TAIL", None, is_turn_final=False, finalize=False)
        self.assertFalse(str(tail.message_id).startswith("tb-"))         # recently closed: stock path
        self.assertEqual([c[2] for c in a.calls if c[0] == "send"][1:], ["TAIL"])
        self.assertEqual([c[3] for c in a.calls if c[0] == "edit"][-1], "HEAD")

    async def test_late_core_flush_does_not_overwrite_done(self):
        a = make()
        r = await _send_progress_text(a, GROUP, "t0")
        await a.send(GROUP, "final")
        n = len(a.calls)
        res = await _edit_progress_message(a, GROUP, r.message_id, "t0\nt1")   # _drain_progress_on_cancel
        self.assertTrue(res.success)
        late = await _drain_progress_on_cancel(a, GROUP, "t2")                  # late bubble send
        self.assertTrue(late.success)
        self.assertEqual(len(a.calls), n)
        d = make()
        rd = await _send_progress_text(d, DM, "t0")
        await d.send(DM, "final")
        m = len(d.calls)
        self.assertTrue((await _edit_progress_message(d, DM, rd.message_id, "x")).success)  # tb-draft:N
        self.assertEqual(len(d.calls), m)

    async def test_no_working_after_done_race(self):
        a = make()
        r = await _send_progress_text(a, GROUP, "t0")
        await _edit_progress_message(a, GROUP, r.message_id, "t0\nt1")          # pending deferred flush
        await asyncio.gather(a.send(GROUP, "final"),
                             _edit_progress_message(a, GROUP, r.message_id, "t0\nt1\nt2"))
        await asyncio.sleep(0.2)
        edits = [c[3] for c in a.calls if c[0] == "edit"]
        self.assertTrue(edits[-1].startswith("final"), edits)

    async def test_failed_bubble_send_keeps_mode_and_retries(self):
        a = make(draft_ok=False)
        real_send = Wire.send
        fails = [True]

        async def flaky(self, chat_id, content, reply_to=None, metadata=None):
            if fails and fails.pop():
                return SendResult(False, None, "boom")
            return await real_send(self, chat_id, content, reply_to, metadata)
        with unittest.mock.patch.object(Wire, "send", flaky):
            res = await _send_progress_text(a, DM, "t0")                 # draft refused, bubble send fails
            self.assertFalse(res.success)                                # no automatic duplicate attempt
            self.assertEqual(a._tb_turns, {})
            r2 = await _send_progress_text(a, DM, "t1")                  # next: a real bubble, no int('None')
            self.assertTrue(r2.success)
            self.assertFalse(str(r2.message_id).startswith("tb-draft"))
            turn = a._tb_turns[(DM, None)]
            self.assertEqual(turn.mode, "edit")
            self.assertEqual(turn.message_id, r2.message_id)

    async def test_unknown_stack_notify_is_held_then_delivered(self):
        a = make(turn_final_grace=0.05)
        await _send_progress_text(a, GROUP, "t0")
        await a.send(GROUP, "preview", metadata={"expect_edits": True})
        await a.send(GROUP, "final?", metadata={"notify": True})
        self.assertEqual(kinds(a).count("send"), 1)
        await asyncio.sleep(0.15)
        self.assertTrue([c[3] for c in a.calls if c[0] == "edit"][-1].startswith("final?"))


def hmake(draft_ok=True, **extra):
    return make(draft_ok=draft_ok, enabled=False, turn_header=True, **{"rich_drafts": True, **extra})


class HeaderStyleTest(unittest.IsolatedAsyncioTestCase):
    """turn_header: grey ✨ action line on top of the same message, body below, no ⏳/✅ bubble."""

    async def turn(self, a, chat, md=None, stream=False):
        await _send_progress_text(a, chat, "📚 skill: pr-lens", md)
        r = a._tb_turns[tb.turn_key(chat, md)]
        mid = r.message_id or f"tb-draft:{r.draft_id}"
        await asyncio.sleep(0.06)
        await _edit_progress_message(a, chat, mid, "📚 skill: pr-lens\n💻 terminal: ls", md)
        await asyncio.sleep(0.06)
        if stream:
            if tb.is_root_private(chat, md):
                await a.send_draft(chat, 5, "Смотрю код ▉", md)
            else:
                prev = await _send_or_edit(a, chat, "Смотрю код ▉", md, is_turn_final=False, finalize=False)
                self.assertTrue(prev.message_id.startswith("tb-live:"))
            await _send_or_edit(a, chat, "Смотрю код, нашёл.", md, is_turn_final=False)  # preamble
        else:
            await a.send(chat, "Нашёл причину, правлю.", metadata={**(md or {}), "_interim_send": True})
        await _send_progress_text(a, chat, "✍️ write: a.py", md)
        await _edit_progress_message(a, chat, mid, "✍️ write: a.py\n💻 terminal: pytest", md)
        final = "Итог: готово.\n\n![схема](https://x.example/d.mp4)"
        if stream:
            return await _send_or_edit(a, chat, final, md, is_turn_final=True)
        return await a.send(chat, final, metadata=md)

    async def test_root_dm_thinking_draft_then_one_message(self):
        for stream in (False, True):
            a = hmake()
            await self.turn(a, DM, stream=stream)
            rd = [c[3] for c in a.calls if c[0] == "rdraft"]
            self.assertTrue(rd and rd[0].startswith("<tg-thinking>✨ 📚 skill: pr-lens</tg-thinking>"))
            self.assertTrue(any("✨ 💻 terminal" in d for d in rd))
            sends = [c for c in a.calls if c[0] == "send"]
            self.assertEqual(len(sends), 1, kinds(a))
            final = sends[0][2]
            self.assertTrue(final.startswith("Итог: готово."))
            self.assertIn("d.mp4", final)
            self.assertNotIn("tg-thinking", final)
            self.assertNotIn(tb.STATUS_WORKING, final)
            self.assertIn("<details><summary>Ход выполнения (4)</summary>", final)
            for line in ("📚 skill: <code>pr-lens</code>", "💻 terminal: <code>ls</code>",
                         "✍️ write: <code>a.py</code>", "💻 terminal: <code>pytest</code>"):
                self.assertIn(line, final)                               # nothing lost to throttling
            self.assertFalse(any("▉" in d for d in rd))

    async def test_topic_and_group_one_message_final_in_place(self):
        for chat, md in ((DM, TOPIC), (GROUP, None)):
            for stream in (False, True):
                a = hmake()
                fin = await self.turn(a, chat, md, stream=stream)
                sends = [c for c in a.calls if c[0] == "send"]
                self.assertEqual(len(sends), 1, (chat, stream, kinds(a)))
                self.assertTrue(sends[0][2].startswith("<i>✨ 📚 skill: pr-lens</i>"))
                self.assertNotIn("draft", kinds(a))
                last = [c for c in a.calls if c[0] == "edit"][-1]
                self.assertTrue(last[3].startswith("Итог: готово."))       # header gone, answer in place
                self.assertIn("d.mp4", last[3])
                self.assertIn("</details>", last[3])
                self.assertEqual(fin.message_id, last[2])
                self.assertFalse(any(tb.STATUS_DONE in (c[3] or "") for c in a.calls if c[0] == "edit"))

    async def test_resend_option_gives_push_and_still_one_message(self):
        a = hmake(turn_final_notify="resend")
        await self.turn(a, GROUP)
        sends = [c for c in a.calls if c[0] == "send"]
        self.assertEqual(len(sends), 2)
        self.assertEqual(a.calls[-1][0], "delete")                     # the header message is removed
        self.assertTrue(sends[-1][2].startswith("Итог"))

    async def test_preamble_and_commentary_become_body(self):
        a = hmake()
        await _send_progress_text(a, GROUP, "💻 terminal: ls")
        await asyncio.sleep(0.06)
        await _send_or_edit(a, GROUP, "Смотрю код, нашёл.", None, is_turn_final=False)
        await asyncio.sleep(0.06)
        await _send_progress_text(a, GROUP, "✍️ write: a.py")
        await asyncio.sleep(0.06)
        body = [c[3] for c in a.calls if c[0] == "edit"][-1]
        self.assertTrue(body.startswith("<i>✨ ✍️ write: a.py</i>"))
        self.assertIn("Смотрю код, нашёл.", body)

    async def test_next_turn_right_after_final_is_a_fresh_turn(self):
        a = hmake()
        await self.turn(a, GROUP, stream=True)
        n = kinds(a).count("send")
        await _drain_progress_on_cancel(a, GROUP, "💻 terminal: late")    # old turn's drain: swallowed
        self.assertEqual(kinds(a).count("send"), n)
        r = await _progress_send_or_edit(a, GROUP, "💻 terminal: ls")      # new turn 0.0 s later
        self.assertEqual(kinds(a).count("send"), n + 1)                   # first line not lost
        self.assertTrue(a.calls[-1][2].startswith("<i>✨ 💻 terminal: ls</i>"))
        prev = await _send_or_edit(a, GROUP, "Смотрю ▉", None, is_turn_final=False, finalize=False)
        self.assertTrue(prev.message_id.startswith("tb-live:"))           # not a separate MarkdownV2 bubble
        self.assertTrue(r.success)

    def test_thinking_text_is_escaped(self):
        t = tb.Turn(key=("1", None), mode="draft")
        t.absorb_runner("💻 terminal: echo <b>", True)
        self.assertIn("&lt;b&gt;", tb.render_header_draft(t))


HEREDOC = '💻 terminal: "cat <<EOF > x.md\n```bash\nip route\n```"'


def _headers(a):
    import re as _re
    out = []
    for c in a.calls:
        if c[0] in ("rdraft", "send", "edit") and c[3] if c[0] != "send" else c[2]:
            text = c[3] if c[0] != "send" else c[2]
            m = _re.search(r"<tg-thinking>(.*?)</tg-thinking>", text or "") or _re.search(r"<i>(✨.*?)</i>", text or "")
            if m:
                out.append(m.group(1))
    return out


class Fix151HeaderTest(unittest.IsolatedAsyncioTestCase):
    """1.5.1 B: header from a multi-line tool call; notes separated by a blank line; no raw fences."""

    async def test_multiline_terminal_header_and_notes(self):
        for chat, md in ((DM, None), (DM, TOPIC), (GROUP, None)):
            a = hmake()
            await a.send(
                chat, "Проверяю две гипотезы: (1) MTU, (2) QUIC.",
                metadata={**(md or {}), "_interim_send": True})
            await asyncio.sleep(0.06)
            await a.send(
                chat, "Правила чистые. Смотрю туннель FI.",
                metadata={**(md or {}), "_interim_send": True})
            await asyncio.sleep(0.06)
            await _send_progress_text(a, chat, HEREDOC, md)
            await asyncio.sleep(0.06)
            heads = _headers(a)
            self.assertEqual(
                heads[-1], "✨ 💻 terminal: cat &lt;&lt;EOF &gt; x.md…", (chat, md, heads))
            self.assertFalse(any("```" in h for h in heads))
            last = [c for c in a.calls if c[0] in ("rdraft", "send", "edit")][-1]
            text = last[3] if last[0] != "send" else last[2]
            self.assertIn(
                "(1) MTU, (2) QUIC.\n\nПравила чистые.", text)  # blank line between notes
            self.assertNotIn("```", text)

    def test_tool_call_grouping_and_headline(self):
        self.assertEqual(tb.group_tool_calls(HEREDOC + "\n📖 read_file: config.json"),
                         [HEREDOC, "📖 read_file: config.json"])
        self.assertEqual(tb.tool_headline(HEREDOC), "💻 terminal: cat <<EOF > x.md…")
        self.assertEqual(tb.tool_headline("💻 terminal: ls"), "💻 terminal: ls")


class Fix151LogTest(unittest.TestCase):
    """1.5.1 B + Andrey: one journal entry per call, command as escaped <code>, cut BEFORE wrapping."""

    def turn(self, *calls):
        t = tb.Turn(key=("1", None), mode="edit")
        t.absorb_runner("\n".join(calls), True)
        return t

    def test_one_entry_per_call_no_fences(self):
        log = tb.render_log(self.turn(HEREDOC, "📖 read_file: config.json", "💻 terminal: grep -E '```' x"))
        self.assertIn("Ход выполнения (3)", log)
        self.assertEqual(log.count("\n- "), 3)
        self.assertNotIn("```", log)
        self.assertIn("- 💻 terminal: <code>cat &lt;&lt;EOF &gt; x.md ⏎ ip route</code>", log)
        self.assertIn("<code>grep -E &#39;", log.replace("'", "&#39;"))
        self.assertTrue(log.startswith("<details><summary>") and "</summary>\n\n- " in log)
        self.assertTrue(log.endswith("\n\n</details>"))

    def test_long_command_cut_before_wrapping(self):
        long = "💻 terminal: " + "echo " + "x" * 500 + " | tee `out` *bold* _it_"
        entry = [ln for ln in tb.render_log(self.turn(long)).split("\n") if ln.startswith("- ")][0]
        self.assertTrue(entry.endswith("…</code>"), entry[-40:])            # wrapper intact after the cut
        self.assertEqual(entry.count("<code>"), 1)
        self.assertEqual(entry.count("</code>"), 1)
        self.assertNotIn("`", entry)
        self.assertLessEqual(len(entry), 260)

    def test_markdown_chars_are_entities(self):
        entry = tb.log_entry("💻 terminal: a*b_c|d `e` [f] $g")
        for raw in ("*", "_c", "|", "`", "[", "$"):
            self.assertNotIn(raw, entry.split("<code>")[1])


class Fix151ThrottleHeaderTest(unittest.IsolatedAsyncioTestCase):
    """1.5.1 C: the last tool before the final reaches the DRAFT header even if text starts at once."""

    async def test_last_tool_shown_before_writing(self):
        for chat, md in ((DM, None), (DM, TOPIC)):
            a = hmake()
            r = await _send_progress_text(a, chat, "✍️ write: a.py", md)
            mid = r.message_id
            await asyncio.sleep(0.03)                               # inside the throttle window
            await _edit_progress_message(a, chat, mid, "✍️ write: a.py\n💻 terminal: pytest", md)
            await asyncio.sleep(0.05)                               # force-flush of pytest must land
            if tb.is_root_private(chat, md):
                await a.send_draft(chat, 5, "Итог ▉", md)            # text starts right away
            else:
                await _send_or_edit(a, chat, "Итог ▉", md, is_turn_final=False, finalize=False)
            await asyncio.sleep(0.7)
            heads = _headers(a)
            self.assertIn("✨ 💻 terminal: pytest", heads, (chat, heads))
            self.assertLess(heads.index("✨ 💻 terminal: pytest"), heads.index("✨ Пишу ответ…"), heads)


class Fix151RunnerHookTest(unittest.IsolatedAsyncioTestCase):
    """1.5.1 C root: the core sleeps through its throttle and edits the last line only at the drain;
    the patched _progress_absorb hands lines to the adapter at absorb time."""

    async def test_runner_lines_hook_updates_header_without_runner_edit(self):
        a = hmake()
        await _send_progress_text(a, DM, "✍️ write: a.py")
        await asyncio.sleep(0.05)
        a._tb_runner_lines(DM, None, ["✍️ write: a.py", "💻 terminal: pytest"])   # no runner edit
        await asyncio.sleep(a.TB_DRAFT_INTERVAL + 0.2)
        self.assertEqual(_headers(a)[-1], "✨ 💻 terminal: pytest")
        await _edit_progress_message(a, DM, "x", "✍️ write: a.py\n💻 terminal: pytest")   # late, same
        turn = a._tb_turns[tb.turn_key(DM, None)]
        self.assertEqual(len(turn.tools()), 2)                                  # no duplicate

    async def test_hook_after_reset_maps_new_bubble(self):
        a = hmake()
        await _send_progress_text(a, GROUP, "💻 terminal: ls")
        a._tb_absorb_before_reset(GROUP, None, ["💻 terminal: ls", "📚 skill: x"])
        a._tb_runner_lines(GROUP, None, ["✍️ write: a.py"])    # before the runner's new send: ignored
        await _send_progress_text(a, GROUP, "✍️ write: a.py")
        a._tb_runner_lines(GROUP, None, ["✍️ write: a.py", "💻 terminal: pytest"])
        turn = a._tb_turns[tb.turn_key(GROUP, None)]
        self.assertEqual([tb.tool_plain(t) for t in turn.tools()],
                         ["💻 terminal: ls", "📚 skill: x", "✍️ write: a.py", "💻 terminal: pytest"])


class Fix151FinalTest(unittest.IsolatedAsyncioTestCase):
    """1.5.1 A: final markdown keeps paragraphs/lists, valid MP4 media, journal without raw fences."""

    FINAL = (
        'PRLENS:/tmp/a.mp4 "cap"\n\n'
        "**Заголовок**\n\n"
        "Абзац 1.\n\n"
        "- пункт 1\n"
        "- пункт 2\n\n"
        "Абзац 2."
    )

    async def _final_payload(self, chat, md, notify="resend"):
        a = hmake(turn_final_notify=notify)
        async def prep(content, publish=True):
            import re as _re
            return _re.sub(r'(?m)^PRLENS:\S+ "([^"]*)"$', r'![](https://x.example/a.mp4 "\1")', content)
        a._prepare_pr_lens = prep
        await _send_progress_text(a, chat, HEREDOC, md)
        await asyncio.sleep(0.05)
        await a.send(chat, "Проверил туннель.", metadata={**(md or {}), "_interim_send": True})
        await asyncio.sleep(0.05)
        await _send_or_edit(a, chat, self.FINAL, md, is_turn_final=True)
        await asyncio.sleep(0.1)
        sends = [c for c in a.calls if c[0] == "send"]
        self.assertTrue(sends, kinds(a))
        return sends[-1][2]

    async def test_topic_resend_streaming_keeps_paragraphs_and_media(self):
        md = await self._final_payload(DM, TOPIC, "resend")
        # paragraphs and list structure Telegram actually parses
        self.assertIn("**Заголовок**\n\nАбзац 1.\n\n- пункт 1", md)
        self.assertIn("- пункт 2\n\nАбзац 2.", md)
        # media is a standalone line (valid InputRichBlockVideo)
        self.assertRegex(md, r'(?m)^!\[\]\(https://x\.example/a\.mp4 "cap"\)$')
        # journal: one call, no fences, command as <code>
        self.assertIn("<details><summary>Ход выполнения (1)</summary>", md)
        self.assertIn(
            "- 💻 terminal: <code>cat &lt;&lt;EOF &gt; x.md ⏎ ip route</code>", md)
        self.assertNotIn("```", md)
        self.assertNotIn("\ufffc", md)

    async def test_root_dm_same_guards(self):
        md = await self._final_payload(DM, None, "edit")
        self.assertRegex(md, r'(?m)^!\[\]\(https://x\.example/a\.mp4 "cap"\)$')
        self.assertIn("\n\nАбзац 1.\n\n", md)
        self.assertNotIn("```", md)


class Fix151TidyPayloadTest(unittest.TestCase):
    def test_whitespace_only_lines_become_true_blanks(self):
        sticky = ("a:  \n  \n![](https://x.mp4)  \n  \n- a  \n- b  \n  \n"
                  "<details><summary>x</summary>  \n  \n- c  \n  \n</details>")
        out = plugin.tidy_rich_markdown(sticky)
        want = ("a:\n\n![](https://x.mp4)\n\n- a  \n- b\n\n"
                "<details><summary>x</summary>\n\n- c\n\n</details>")
        self.assertIn(want, out)
        self.assertNotIn("\n  \n", out)



class FlagAndCompatTest(unittest.IsolatedAsyncioTestCase):
    async def test_flag_off_is_stock_behaviour(self):
        a = make(enabled=False)
        await runner_turn(a, DM)
        self.assertNotIn("draft", kinds(a))
        self.assertEqual(kinds(a).count("send"), 4)                 # bubble, commentary, bubble, final
        self.assertEqual(a.calls[-1][0], "send")

    async def test_unrelated_edit_passes_through(self):
        a = make()
        await a.edit_message(DM, "555", "text", finalize=True)
        self.assertEqual(a.calls, [("edit", DM, "555", "text")])

    async def test_malformed_placeholder_is_redacted_in_final_edit(self):
        a = make(prlens_placeholder=True)
        await _send_progress_text(a, GROUP, "t0", TOPIC)
        result = await a.send(GROUP, "итог\nPRLENS_GRAPH: /secret/broken", metadata=TOPIC)
        self.assertEqual(result.message_id, "101")
        self.assertEqual(kinds(a), ["send", "edit"])
        self.assertTrue(a.calls[-1][3].startswith("итог"))
        self.assertNotIn("/secret", a.calls[-1][3])

    async def test_uncertain_edit_never_opens_second_message(self):
        a = hmake()
        await _send_progress_text(a, GROUP, "t0", TOPIC)
        a.edit_results = [SendResult(False, error="timeout", raw_response={"delivery_uncertain": True})]
        res = await a.send(GROUP, "конец", metadata=TOPIC)
        self.assertFalse(res.success)
        self.assertEqual(kinds(a), ["send", "edit"])

    async def test_concurrent_duplicate_final_shares_one_edit_and_result(self):
        a = make()
        await _send_progress_text(a, GROUP, "t0", TOPIC)
        editing, release, joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
        edit = Wire.edit_message

        async def hold(self, *args, **kwargs):
            editing.set()
            await release.wait()
            return await edit(self, *args, **kwargs)

        async def duplicate():
            joined.set()
            return await a.send(GROUP, "конец", metadata=TOPIC)

        with unittest.mock.patch.object(Wire, "edit_message", hold):
            first = asyncio.create_task(a.send(GROUP, "конец", metadata=TOPIC))
            await editing.wait()
            second = asyncio.create_task(duplicate())
            await joined.wait()
            release.set()
            results = await asyncio.gather(first, second)
        self.assertEqual([r.message_id for r in results], ["101", "101"])
        self.assertEqual(kinds(a), ["send", "edit"])

    async def test_plain_draft_has_no_thinking_tag_when_rich_drafts_disabled(self):
        a = hmake(rich_drafts=False)
        await _send_progress_text(a, DM, "t0")
        await a.send(DM, "готово")
        self.assertEqual(kinds(a), ["draft", "send"])
        self.assertNotIn("tg-thinking", a.calls[0][3])

    def test_turn_key_and_draft_eligibility(self):
        self.assertTrue(tb.is_root_private("123", None))
        self.assertFalse(tb.is_root_private("123", TOPIC))
        self.assertFalse(tb.is_root_private("-100", None))
        self.assertEqual(tb.turn_key("1", {"message_thread_id": 5}), ("1", "5"))


async def _heartbeat_send(a, chat, text, md=None):
    """gateway/run_turn.py long-running heartbeat: interim send, outside the runner's progress frames."""
    return await a.send(chat, text, metadata={**(md or {}), "_interim_send": True})


async def _heartbeat_edit(a, chat, mid, text):
    """The heartbeat edits its own message in place (positional, no finalize, no metadata)."""
    return await a.edit_message(chat, mid, text)


def wire_edits_of_synthetic_ids(a):
    return [c for c in a.calls if c[0] == "edit" and str(c[2]).startswith("tb-")]


class HeartbeatEditTest(unittest.IsolatedAsyncioTestCase):
    """A synthetic id must never reach the stock edit_message (core does int(message_id))."""

    async def test_dm_heartbeat_edit_updates_its_line_in_the_draft(self):
        a = make()
        await _send_progress_text(a, DM, "💻 terminal: make test")
        hb = await _heartbeat_send(a, DM, "Работаю 3 мин")
        self.assertTrue(hb.success)
        self.assertTrue(str(hb.message_id).startswith("tb-note:"))
        await asyncio.sleep(0.06)
        res = await _heartbeat_edit(a, DM, hb.message_id, "Работаю 6 мин")
        self.assertTrue(res.success)
        await asyncio.sleep(0.06)
        self.assertEqual(wire_edits_of_synthetic_ids(a), [])
        last = [c for c in a.calls if c[0] in ("draft", "rdraft")][-1][3]
        self.assertIn("Работаю 6 мин", last)
        self.assertNotIn("Работаю 3 мин", last)                     # replaced, not appended
        self.assertIn("💻 terminal: make test", last)
        await a.send(DM, "готово")
        late = await _heartbeat_edit(a, DM, hb.message_id, "Работаю 9 мин")  # after the final
        self.assertTrue(late.success)
        self.assertEqual(wire_edits_of_synthetic_ids(a), [])

    async def test_topic_heartbeat_edit_keeps_the_bubble(self):
        a = make()
        r = await _send_progress_text(a, GROUP, "💻 terminal: make test", TOPIC)
        self.assertEqual(r.message_id, "101")
        hb = await _heartbeat_send(a, GROUP, "Работаю 3 мин", TOPIC)
        self.assertNotEqual(hb.message_id, "101")                   # heartbeat does not own the bubble
        await asyncio.sleep(0.06)
        await _heartbeat_edit(a, GROUP, hb.message_id, "Работаю 6 мин")
        await asyncio.sleep(0.06)
        self.assertEqual(wire_edits_of_synthetic_ids(a), [])
        bubble = [c for c in a.calls if c[0] == "edit" and c[2] == "101"][-1][3]
        self.assertIn("💻 terminal: make test", bubble)              # bubble not overwritten
        self.assertIn("Работаю 6 мин", bubble)
        self.assertNotIn("Работаю 3 мин", bubble)
        await a.send(GROUP, "готово", metadata=TOPIC)

    async def test_bubble_id_edit_from_unknown_caller_stays_off_the_wire(self):
        a = make()
        r = await _send_progress_text(a, DM, "💻 terminal: ls")
        self.assertTrue(str(r.message_id).startswith("tb-draft:"))
        res = await _heartbeat_edit(a, DM, r.message_id, "Работаю 3 мин")
        self.assertTrue(res.success)
        await asyncio.sleep(0.06)
        self.assertEqual(wire_edits_of_synthetic_ids(a), [])
        await a.send(DM, "готово")

    async def test_heartbeat_edit_during_final_grace_keeps_the_final(self):
        a = make(turn_final_grace=0.1)
        await _send_progress_text(a, DM, "💻 terminal: make test")
        hb = await _heartbeat_send(a, DM, "Работаю 3 мин")
        await a.send(DM, "черновик ответа", metadata={"expect_edits": True})   # stream consumer preview
        held = await a.send(DM, "Итог: всё готово.", metadata={"notify": True})  # candidate final, held
        self.assertTrue(str(held.message_id).startswith("tb-final:"))
        await _heartbeat_edit(a, DM, hb.message_id, "Работаю 6 мин")             # lands inside the grace
        await asyncio.sleep(0.25)
        sends = [c for c in a.calls if c[0] == "send"]
        self.assertEqual(len(sends), 1)
        self.assertTrue(sends[0][2].startswith("Итог: всё готово."))         # still delivered as the final
        self.assertEqual(wire_edits_of_synthetic_ids(a), [])

    async def test_unknown_synthetic_id_fails_without_wire_call(self):
        a = make()
        res = await _heartbeat_edit(a, DM, "tb-draft:42", "Работаю 3 мин")
        self.assertFalse(res.success)
        self.assertEqual(a.calls, [])
        off = make(enabled=False)
        res = await _heartbeat_edit(off, DM, "tb-draft:42", "Работаю 3 мин")
        self.assertFalse(res.success)
        self.assertEqual(off.calls, [])


if __name__ == "__main__":
    unittest.main()
