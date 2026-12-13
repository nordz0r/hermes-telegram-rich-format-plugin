"""telegram-rich turn bubble: one Telegram "bubble" per Hermes turn (flag extra.turn_bubble, default off).

Andrey's scheme (14.10):
  1. Progress of the turn (status, tool lines, interim commentary, the streamed text) is ONE draft
     (sendRichMessageDraft / sendMessageDraft via the stock ``send_draft``) in root private chats.
  2. The final reply is persisted as one rich message (sendRichMessage, PR Lens MP4 inline) by the
     normal telegram-rich path. A draft disappears by itself when the bot sends a message.
  3. Where drafts are unavailable (groups, topics, API refusal - latched per chat/topic): one real rich
     message "⏳ Работаю…" with tool lines in a collapsed <details>, edited in place via editMessageText;
     the final replaces it by default (an edit never notifies).

How the turn is recognised without touching the core (Hermes v0.22.0):
  * TurnRunner progress: caller frames _send_progress_text / _edit_progress_message;
  * interim commentary: metadata["_interim_send"];
  * stream consumer (streaming.enabled=true): previews carry metadata["expect_edits"], its drafts come
    through send_draft, and every finalize - a segment preamble at a tool boundary OR the turn final -
    is a send with metadata["notify"] (or a finalize edit of its preview). A preamble and the final look
    the same to an adapter, so such a send is held as the *candidate final*: any later activity of the
    turn proves it was a preamble (folded into the bubble as 💬); otherwise after ``turn_final_grace``
    seconds it is delivered as the final message;
  * the core's bubble reset (_reset_progress_bubble / on_new_message) is folded into the same bubble.
After the turn is sealed its ids stay known: the core's late _flush_progress_edit and edits/deletes of
synthetic ids are swallowed rather than overwriting the final. Each turn serializes its wire updates.
Unknown delivery outcomes never cause an automatic fresh message at this layer.

Header style (extra.turn_header = true, 1.5): no separate "⏳ Работаю…" bubble. The turn is ONE message
whose grey top line shows the current action (tool / skill / "Пишу ответ…") and whose body streams the
text below it. Root DM: a rich draft with <tg-thinking>✨ action</tg-thinking> on top (InputRichBlockThinking,
draft-only, https://core.telegram.org/bots/api#inputrichblockthinking), the final persisted by one
sendRichMessage. Elsewhere (no drafts): one rich message edited in place with an italic "✨ action" line on
top (tg-thinking cannot be sent/edited into a real message); the final is an edit of the SAME message
(no second message; extra.turn_final_notify = "resend" sends it fresh and deletes the bubble when a push
is wanted). The turn log can be kept collapsed under the final (extra.turn_header_keep_log, default true).
Late core progress is recognised by its stack (_drain_progress_on_cancel), not by a time window.

Ideas (not code) from vdistortion/tg-rich-messages (MIT): HTML-escape every user/tool string placed
inside rich HTML, the <tg-thinking> draft placeholder, rich limits (32768 chars, 500 blocks).
"""
from __future__ import annotations

import asyncio
import html
import itertools
import logging
import re
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger(__name__)

PROGRESS_SEND_FRAMES = frozenset({"_send_progress_text"})
PROGRESS_EDIT_FRAMES = frozenset({"_edit_progress_message"})
STATUS_WORKING = "⏳ Работаю…"
STATUS_DONE = "✅ Готово"
TOOLS_SUMMARY = "Ход выполнения"
DRAFT_REFRESH_S = 20.0          # drafts live ~30 s: refresh an idle draft before it vanishes
TURN_TTL_S = 1800.0             # forget a turn whose final never came
FINAL_GRACE_S = 2.0             # candidate final -> final when nothing else happens in the turn
BUDGET = 3800                   # stay under 4096 (plain-draft limit, edit limit) with markup headroom
LIVE_TAIL = 600                 # streamed text shown in the bubble while it is being written
KNOWN_IDS_MAX = 512
_ids = itertools.count(int(time.time()) % 1_000_000 * 1000 + 1)


def caller_kind(max_depth: int = 8) -> Optional[str]:
    """'send' / 'edit' when called (through our MRO layers) from the runner's progress helpers."""
    f = sys._getframe(2)
    for _ in range(max_depth):
        if f is None:
            return None
        name = f.f_code.co_name
        if name in PROGRESS_SEND_FRAMES:
            return "send"
        if name in PROGRESS_EDIT_FRAMES:
            return "edit"
        f = f.f_back
    return None


CONSUMER_FINAL_FRAMES = frozenset({"_finalize_turn", "_send_fallback_final", "_send_with_flood_retry"})
LATE_FRAMES = frozenset({"_drain_progress_on_cancel", "_flush_progress_edit"})
ACTION_IDLE = "Думаю…"
ACTION_WRITING = "Пишу ответ…"
CURSORS = ("▉", "▌", "█")


def consumer_finalize_kind(max_depth: int = 16) -> Optional[str]:
    """Classify a stream-consumer finalize from its call stack (gateway/stream_consumer*.py, v0.22.0):
    'head' (sealed head of a long final), 'final', 'preamble' (segment at a tool boundary) or None."""
    f = sys._getframe(2)
    flag = None
    for _ in range(max_depth):
        if f is None:
            break
        name = f.f_code.co_name
        if name == "_seal_overflow_heads":
            return "head"
        if name == "_send_or_edit" and flag is None:
            flag = f.f_locals.get("is_turn_final")
        elif name in CONSUMER_FINAL_FRAMES and flag is None:
            flag = True
        f = f.f_back
    if flag is None:
        return None
    return "final" if flag else "preamble"


def late_progress(max_depth: int = 10) -> bool:
    """True for the runner's end-of-turn drain (it belongs to the turn that just finished)."""
    f = sys._getframe(2)
    for _ in range(max_depth):
        if f is None:
            return False
        if f.f_code.co_name in LATE_FRAMES:
            return True
        f = f.f_back
    return False


def strip_cursor(text: Any) -> str:
    t = str(text or "").rstrip()
    while t.endswith(CURSORS):
        t = t[:-1].rstrip()
    return t


def turn_key(chat_id: Any, metadata: Optional[dict]) -> tuple:
    md = metadata or {}
    thread = md.get("thread_id") or md.get("message_thread_id") or md.get("direct_messages_topic_id")
    return (str(chat_id), str(thread) if thread not in (None, "") else None)


def is_root_private(chat_id: Any, metadata: Optional[dict]) -> bool:
    """Drafts: private chats only (Bot API), and DM topics often reject them -> root DM only."""
    try:
        return int(str(chat_id)) > 0 and turn_key(chat_id, metadata)[1] is None
    except ValueError:
        return False


def _compact(text: Any, limit: int = 300) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= limit else t[: limit - 1] + "…"


_CALL_START_RE = re.compile(r"^\s*(?:\(×\d+\)\s*)?[^\x00-\x7F\w\s\"'`(\[{<]")  # emoji-led line
_FENCE_LINE_RE = re.compile(r"^\s*[\"']?```[\w+-]*[\"']?\s*$")
_MD_ENTITIES = {"`": "&#96;", "*": "&#42;", "_": "&#95;", "|": "&#124;", "~": "&#126;", "[": "&#91;",
                "]": "&#93;", "$": "&#36;", "\\": "&#92;", "#": "&#35;", "=": "&#61;"}
LOG_CMD_MAX = 160
HEADLINE_MAX = 80


def group_tool_calls(content: Any) -> list:
    """Runner bubble text -> one string per tool call. A call starts with its emoji ("💻 terminal: …");
    lines of a multi-line argument (heredoc, fenced code) are continuation lines of that call."""
    calls: list = []
    for ln in str(content or "").split("\n"):
        if not ln.strip():
            continue
        if calls and not _CALL_START_RE.match(ln):
            calls[-1] += "\n" + ln
        else:
            calls.append(ln)
    return calls


def _clean_call(call: str) -> tuple:
    """(label, command lines) without code fences or wrapping quotes."""
    first, _, rest = str(call).partition("\n")
    label, sep, arg = first.partition(": ")
    if not sep:
        label, arg = first, ""
    lines = [arg] + rest.split("\n") if rest else [arg]
    lines = [ln for ln in lines if not _FENCE_LINE_RE.match(ln)]
    lines = [ln.replace("```", "").strip() for ln in lines]
    lines = [ln for ln in lines if ln]
    if lines:
        lines[0] = lines[0].lstrip("\"'")
        lines[-1] = lines[-1].rstrip("\"'")
    return label.strip(), [ln for ln in lines if ln]


def md_text(text: str) -> str:
    """Escape for rich markdown/HTML: &<> plus markdown-significant chars as numeric entities."""
    out = html.escape(str(text), quote=False)
    return "".join(_MD_ENTITIES.get(ch, ch) for ch in out)


def tool_headline(call: str) -> str:
    """Header: first line of the call, no markdown debris ("💻 terminal: cat <<EOF > x.md…")."""
    label, lines = _clean_call(call)
    if not lines:
        return _compact(label, HEADLINE_MAX)
    more = len(lines) > 1
    head = _compact(f"{label}: {lines[0]}", HEADLINE_MAX)
    return head + ("…" if more and not head.endswith("…") else "")


def tool_plain(call: str) -> str:
    label, lines = _clean_call(call)
    return _compact(f"{label}: {' ⏎ '.join(lines)}" if lines else label, 300)


def log_entry(call: str) -> str:
    """One journal line per call: label + the command as escaped inline <code>; cut BEFORE wrapping."""
    label, lines = _clean_call(call)
    cmd = " ⏎ ".join(lines)
    if len(cmd) > LOG_CMD_MAX:
        cmd = cmd[: LOG_CMD_MAX - 1].rstrip() + "…"
    return f"{md_text(label)}: <code>{md_text(cmd)}</code>" if cmd else md_text(label)


@dataclass
class Turn:
    key: tuple
    mode: str                               # "draft" | "edit"
    metadata: Optional[dict] = None
    draft_id: int = 0
    message_id: Optional[str] = None        # edit mode: the real bubble (set only after a successful send)
    log: list = field(default_factory=list)        # ordered [kind, text]: "tool" lines and "note" texts
    cur_idx: list = field(default_factory=list)    # log indices of the runner's current bubble lines
    writing: bool = False                           # last event was streamed text (header: "Пишу ответ…")
    finalizing: bool = False                        # head of a long final delivered; tail still to come
    synced: bool = False                            # runner's current bubble already mapped (cur_idx)
    tool_seq: int = 0                               # bumps on every new/changed tool call
    shown_seq: int = 0                              # tool_seq last rendered in the header
    final_mid: Optional[str] = None                 # header style: message that holds the final (+log)
    final_text: str = ""
    final_result: Any = None
    inflight_content: Optional[str] = None
    opening_failure: Any = None
    publication_final: bool = False
    last_edit_text: Optional[str] = None
    late_task: Optional[asyncio.Task] = None
    live: str = ""                          # stream consumer text being written right now
    pending: Optional[dict] = None          # candidate final (send args) held for FINAL_GRACE_S
    pending_full: str = ""
    last_flush: float = 0.0
    backoff_until: float = 0.0
    dirty: bool = False
    started: float = field(default_factory=time.monotonic)
    task: Optional[asyncio.Task] = None
    task_is_refresh: bool = False
    grace_task: Optional[asyncio.Task] = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False
    closed_at: float = 0.0
    saw_consumer: bool = False
    note_ids: dict = field(default_factory=dict)   # synthetic "tb-note:N" / unknown-caller id -> log index

    def lines(self) -> list:
        return [tool_plain(t) if k == "tool" else f"💬 {t}" for k, t in self.log]

    def tools(self) -> list:
        return [t for k, t in self.log if k == "tool"]

    def notes(self) -> list:
        return [t for k, t in self.log if k == "note"]

    def action(self) -> str:
        """Header text. A tool step that was never shown wins over "Пишу ответ…" for one flush, so the
        last tool before the final always reaches the header (throttling merges, never skips it)."""
        tools = self.tools()
        if tools and (not self.writing or self.tool_seq != self.shown_seq):
            return tool_headline(tools[-1])
        return ACTION_WRITING if self.writing else ACTION_IDLE

    def mark_shown(self) -> None:
        self.shown_seq = self.tool_seq

    def absorb_runner(self, content: Any, new_bubble: bool) -> None:
        """Runner bubbles are append-only (the last line may become "(×N)"): merge, never lose or duplicate."""
        if new_bubble:
            self.cur_idx = []
        for i, call in enumerate(group_tool_calls(content)):  # one entry per tool CALL, not per line
            if i < len(self.cur_idx):
                if self.log[self.cur_idx[i]][1] != call:
                    self.log[self.cur_idx[i]][1] = call
                    self.tool_seq += 1
            else:
                self.cur_idx.append(len(self.log))
                self.log.append(["tool", call])
                self.tool_seq += 1
        self.writing = False

    def add_note(self, text: Any) -> Optional[int]:
        """Append a note; returns its log index (None when the text is empty)."""
        t = strip_cursor(text).strip()
        if not t:
            return None
        self.log.append(["note", t])
        return len(self.log) - 1

    def upsert_note(self, owner: str, text: Any) -> bool:
        """A synthetic id's owner (e.g. the long-running heartbeat) edits ITS note in place instead of
        appending a new one each time. Returns True when the rendered log changed."""
        t = strip_cursor(text).strip()
        idx = self.note_ids.get(owner)
        if idx is not None and idx < len(self.log) and self.log[idx][0] == "note":
            if not t or self.log[idx][1] == t:
                return False
            self.log[idx][1] = t
            return True
        idx = self.add_note(t)
        if idx is None:
            return False
        self.note_ids[owner] = idx
        return True


def _fit(lines: list, budget: int) -> list:
    """Keep the newest lines inside the budget; say how many older ones were dropped."""
    out, size = [], 0
    for ln in reversed(lines):
        size += len(ln) + 1
        if size > budget and out:
            break
        out.append(ln[: budget] if not out else ln)
    out.reverse()
    dropped = len(lines) - len(out)
    return ([f"… ещё {dropped} строк выше"] if dropped else []) + out


def _live_tail(live: str) -> str:
    live = (live or "").strip()
    return ("…" + live[-LIVE_TAIL:]) if len(live) > LIVE_TAIL else live


def render_draft(lines: list, status: str = STATUS_WORKING, live: str = "") -> str:
    tail = _live_tail(live)
    body = "\n".join(_fit(lines, BUDGET - len(status) - len(tail) - 8))
    parts = [status] + ([body] if body else []) + ([f"✍️ {tail}"] if tail else [])
    return "\n\n".join(parts)


def render_bubble(lines: list, status: str = STATUS_WORKING, is_open: bool = False, live: str = "") -> str:
    """Rich markdown (+inline HTML): status line and a collapsed <details> with the tool lines."""
    tail = html.escape(_live_tail(live), quote=False)
    esc = [html.escape(str(ln), quote=False) for ln in lines]
    fitted = _fit(esc, BUDGET - 120 - len(tail))
    out = status
    if fitted:
        attr = " open" if is_open else ""
        out += (f"\n\n<details{attr}><summary>{TOOLS_SUMMARY} ({len(lines)})</summary>\n"
                f"<p>{'<br>'.join(fitted)}</p>\n</details>")
    if tail:
        out += f"\n\n✍️ {tail}"
    return out


def render_header_draft(turn: "Turn") -> str:
    """Rich draft: grey ✨ thinking line (current action) on top, streamed body below."""
    body = "\n\n".join(turn.notes() + ([strip_cursor(turn.live)] if strip_cursor(turn.live) else []))
    body = body.replace("```", "")[-(BUDGET - 300):]
    head = f"<tg-thinking>✨ {md_text(_compact(turn.action(), 200))}</tg-thinking>"
    return f"{head}\n\n{body}" if body else head


def render_header_plain(turn: "Turn") -> str:
    """Plain draft / no-thinking fallback text."""
    body = "\n\n".join(turn.notes() + ([strip_cursor(turn.live)] if strip_cursor(turn.live) else []))
    body = body.replace("```", "")[-(BUDGET - 300):]
    return f"✨ {_compact(turn.action(), 200).replace('```', '')}" + (f"\n\n{body}" if body else "")


def render_header_message(turn: "Turn") -> str:
    """Real message (edit path): italic ✨ action line on top (tg-thinking is draft-only)."""
    body = "\n\n".join(turn.notes() + ([strip_cursor(turn.live)] if strip_cursor(turn.live) else []))
    body = md_text(body.replace("```", "")[-(BUDGET - 300):])
    head = f"<i>✨ {md_text(_compact(turn.action(), 200))}</i>"
    return f"{head}\n\n{body}" if body else head


def render_log(turn: "Turn") -> str:
    tools = turn.tools()
    if not tools:
        return ""
    fitted = _fit([log_entry(t) for t in tools], 2500)
    items = "\n".join(f"- {e}" for e in fitted)
    # Rich Markdown details form (Bot API doc): blank line after <summary> and before </details>
    return f"<details><summary>{TOOLS_SUMMARY} ({len(tools)})</summary>\n\n{items}\n\n</details>"


class TurnBubbleMixin:
    """Sits in front of the rich/media mixin; reads feature settings through _tr_extra()."""

    TB_EDIT_INTERVAL = 1.5   # Telegram: ~1 edit/s per chat is safe; the runner also waits 1.5 s
    TB_DRAFT_INTERVAL = 0.6  # drafts are animated and cheap, still keep them modest

    # ---- config / state ----
    def _tb_enabled(self) -> bool:
        extra = self._tr_extra()
        return extra.get("turn_bubble", False) is True or extra.get("turn_header", False) is True

    def _tb_header(self) -> bool:
        return self._tr_extra().get("turn_header", False) is True

    def _tb_render_message(self, turn: "Turn") -> str:
        return render_header_message(turn) if self._tb_header() else render_bubble(turn.lines(), live=turn.live)

    def _tb_grace(self) -> float:
        try:
            return float(self._tr_extra().get("turn_final_grace", FINAL_GRACE_S))
        except (TypeError, ValueError):
            return FINAL_GRACE_S

    def _tb_state(self) -> dict:
        st = self.__dict__.get("_tb_turns")
        if st is None:
            st = self.__dict__["_tb_turns"] = {}
            self.__dict__["_tb_no_draft"] = set()
            self.__dict__["_tb_by_id"] = OrderedDict()
        return st

    def _tb_ids(self) -> OrderedDict:
        self._tb_state()
        return self.__dict__["_tb_by_id"]

    def _tb_register(self, mid: str, turn: Turn) -> str:
        ids = self._tb_ids()
        ids[str(mid)] = turn
        while len(ids) > KNOWN_IDS_MAX:
            ids.popitem(last=False)
        return str(mid)

    def _tb_draft_possible(self, chat_id, metadata) -> bool:
        self._tb_state()
        key = turn_key(chat_id, metadata)
        if key in self.__dict__["_tb_no_draft"] or not is_root_private(chat_id, metadata):
            return False
        try:
            return bool(super().supports_draft_streaming("private", metadata))
        except Exception:
            return False

    def _tb_latch_no_draft(self, key, why: str) -> None:
        self._tb_state()
        if key not in self.__dict__["_tb_no_draft"]:
            logger.info("telegram-rich[turn]: drafts off for %s (%s) -> edit bubble", key, why)
        self.__dict__["_tb_no_draft"].add(key)

    def _tb_gc(self) -> None:
        now = time.monotonic()
        for t in list(self._tb_state().values()):
            if now - t.started > TURN_TTL_S:
                self._tb_close(t)

    def _tb_close(self, turn: Turn, *, delivering=False) -> None:
        """Mark closed (ids stay known so late core edits are swallowed) and stop timers."""
        turn.closed = True
        turn.closed_at = time.monotonic()
        if turn.finalizing:
            self.__dict__.setdefault("_tb_final_turns", {})[turn.key] = turn
        else:
            self.__dict__.setdefault("_tb_final_turns", {}).pop(turn.key, None)
        if not delivering and self._tb_state().get(turn.key) is turn:
            self._tb_state().pop(turn.key, None)
        for task in (turn.task, turn.grace_task):
            if task and not task.done() and task is not _current_task():
                task.cancel()

    def _tb_finalizing(self, chat_id, metadata) -> Optional["Turn"]:
        t = self.__dict__.get("_tb_final_turns", {}).get(turn_key(chat_id, metadata))
        return t if t is not None and t.finalizing else None

    def _tb_turn(self, chat_id, metadata, create: bool = True) -> Optional[Turn]:
        self._tb_gc()
        key = turn_key(chat_id, metadata)
        turn = self._tb_state().get(key)
        if turn is None and create:
            mode = "draft" if self._tb_draft_possible(chat_id, metadata) else "edit"
            routing = {k: v for k, v in (metadata or {}).items()
                       if k not in ("expect_edits", "notify", "_interim_send")} or None
            turn = Turn(key=key, mode=mode, metadata=routing, draft_id=next(_ids))
            self._tb_state()[key] = turn
            self._tb_register(f"tb-draft:{turn.draft_id}", turn)
            self.__dict__.setdefault("_tb_final_turns", {}).pop(key, None)
        return turn

    # ---- wire calls ----
    async def _tb_wire_draft(self, turn: Turn, chat_id) -> bool:
        try:
            # The stock draft chooses the wire method and owns rate-limiting and legacy fallback.
            if self._tb_header():
                res = await self._tr_header_draft(chat_id, turn.draft_id, render_header_plain(turn),
                                                  render_header_draft(turn), turn.metadata)
            else:
                res = await super().send_draft(chat_id, turn.draft_id, render_draft(turn.lines(), live=turn.live),
                                               turn.metadata)
        except Exception as exc:  # noqa: BLE001
            res = None
            logger.info("telegram-rich[turn]: draft error %s", type(exc).__name__)
        return bool(getattr(res, "success", False))

    async def _tb_wire_edit(self, turn: Turn, chat_id, text: str):
        if not turn.message_id:  # no real bubble yet (failed first send): send it now
            await self._tb_open_bubble(turn, chat_id, text)
            return _ok(turn.message_id)
        return await super().edit_message(chat_id, str(turn.message_id), text, finalize=True, metadata=turn.metadata)

    async def _tb_open_bubble(self, turn: Turn, chat_id, text: Optional[str] = None) -> None:
        """Real bubble message; mode/message_id change only after Telegram accepted it."""
        try:
            res = await super().send(chat_id, text or self._tb_render_message(turn), metadata=turn.metadata)
        except asyncio.CancelledError:
            turn.opening_failure = self._tr_unknown_result()
            raise
        except Exception:
            res = self._tr_unknown_result()
        mid = getattr(res, "message_id", None)
        if not getattr(res, "success", False) or mid in (None, "", "None"):
            if self._tr_uncertain(res) or getattr(res, "success", False):
                turn.opening_failure = self._tr_unknown_result()
            raise _WireFailure(turn.opening_failure or res)
        turn.message_id = self._tb_register(str(mid), turn)
        turn.mode = "edit"
        turn.last_flush = time.monotonic()

    async def _tb_flush(self, turn: Turn, chat_id, *, force: bool = False) -> None:
        async with turn.lock:
            if turn.closed:
                return
            if turn.opening_failure is not None:
                raise _WireFailure(turn.opening_failure)
            now = time.monotonic()
            interval = self.TB_DRAFT_INTERVAL if turn.mode == "draft" else self.TB_EDIT_INTERVAL
            if not force and (now < turn.backoff_until or now - turn.last_flush < interval):
                self._tb_schedule(turn, chat_id, max(turn.backoff_until, turn.last_flush + interval) - now)
                return
            turn.dirty = False
            turn.last_flush = now
            seq = turn.tool_seq
            if turn.mode == "draft":
                if await self._tb_wire_draft(turn, chat_id):
                    turn.shown_seq = seq
                    self._tb_schedule(turn, chat_id, DRAFT_REFRESH_S, refresh=True)
                    return
                self._tb_latch_no_draft(turn.key, "draft rejected")
                await self._tb_open_bubble(turn, chat_id)
                turn.shown_seq = seq
                return
            if not turn.message_id:
                await self._tb_open_bubble(turn, chat_id)
                turn.shown_seq = seq
                return
            text = self._tb_render_message(turn)
            if text == turn.last_edit_text:
                turn.shown_seq = seq
                return
            res = await self._tb_wire_edit(turn, chat_id, text)
            if getattr(res, "success", False):
                turn.last_edit_text = text
                turn.shown_seq = seq
                return
            if self._tr_uncertain(res):
                raise _WireFailure(res)
            retry_after = getattr(res, "retry_after", None)
            err = (getattr(res, "error", "") or "").lower()
            if retry_after or getattr(res, "retryable", False) or "flood" in err or "retry after" in err:
                turn.backoff_until = time.monotonic() + float(retry_after or 3.0)
                turn.dirty = True
                self._tb_schedule(turn, chat_id, turn.backoff_until - time.monotonic())
                return
            if "not modified" in err:
                return
            raise _WireFailure(res)

    def _tb_schedule(self, turn: Turn, chat_id, delay: float, refresh: bool = False) -> None:
        if turn.closed:
            return
        if turn.task and not turn.task.done():
            if refresh or not turn.task_is_refresh:
                if not refresh:
                    turn.dirty = True
                return
            turn.task.cancel()  # a real update supersedes the idle-refresh timer
        if not refresh:
            turn.dirty = True
        turn.task_is_refresh = refresh

        async def _later():
            try:
                await asyncio.sleep(max(0.0, delay))
                turn.task = None
                if not turn.closed and (turn.dirty or refresh):
                    await self._tb_flush(turn, chat_id, force=True)
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001
                logger.warning("telegram-rich[turn]: deferred flush failed (%s)", type(exc).__name__)
        try:
            turn.task = asyncio.get_running_loop().create_task(_later())
        except RuntimeError:
            turn.task = None

    def _tb_result(self, turn: Turn):
        return _ok(turn.message_id if turn.mode == "edit" and turn.message_id else f"tb-draft:{turn.draft_id}")

    # ---- candidate final (stream consumer finalize: preamble or turn final) ----
    def _tb_activity(self, turn: Turn) -> None:
        """Something else happened in the turn: a held candidate final was a segment preamble."""
        if turn.pending is not None:
            turn.pending_full = self._tr_redact(str(turn.pending["content"] or ""))
            text = _compact(turn.pending_full)
            turn.pending = None
            if turn.grace_task and not turn.grace_task.done():
                turn.grace_task.cancel()
            turn.grace_task = None
            if text:
                turn.add_note(turn.pending_full if self._tb_header() else text)

    async def _tb_consumer_finalize(self, turn: Turn, chat_id, content, reply_to, metadata, kwargs, kind):
        """Consumer finalize: preamble -> fold into the bubble; final/head -> seal + real message;
        unknown stack -> hold as candidate final for turn_final_grace seconds."""
        if kind == "preamble":
            self._tb_activity(turn)
            turn.live = ""
            clean = self._tr_redact(content)
            turn.add_note(clean if self._tb_header() else _compact(clean))
            await self._tb_flush(turn, chat_id)
            return self._tb_result(turn) if turn.mode == "edit" else _ok(None)
        if kind in ("final", "head"):
            self._tb_activity(turn)
            turn.finalizing = kind == "head"
            return await self._tb_finish(turn, chat_id, content, reply_to, metadata, kwargs)
        return self._tb_hold_final(turn, chat_id, content, reply_to, metadata, kwargs)

    def _tb_hold_final(self, turn: Turn, chat_id, content, reply_to, metadata, kwargs) -> Any:
        self._tb_activity(turn)  # an older candidate is now known to be a preamble
        turn.live = ""
        turn.pending = {"content": content, "reply_to": reply_to, "metadata": metadata, "kwargs": kwargs}
        pending = turn.pending
        mid = self._tb_register(f"tb-final:{next(_ids)}", turn)

        async def _deliver():
            try:
                await asyncio.sleep(self._tb_grace())
                if turn.pending is pending and not turn.closed:
                    await self._tb_finish(turn, chat_id, pending["content"], pending["reply_to"],
                                          pending["metadata"], pending["kwargs"])
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001
                logger.warning("telegram-rich[turn]: final delivery failed (%s)", type(exc).__name__)
        turn.grace_task = asyncio.get_running_loop().create_task(_deliver())
        return _ok(mid)

    async def _tb_finish(self, turn: Turn, chat_id, content, reply_to, metadata, kwargs):
        async with turn.lock:
            if turn.closed:
                return turn.final_result or self._tr_unknown_result()
            turn.pending = None
            turn.inflight_content = content
            self._tb_close(turn, delivering=True)
            try:
                turn.final_result = turn.opening_failure or await self._tb_deliver_final(
                    turn, chat_id, content, reply_to, metadata, kwargs)
                return turn.final_result
            finally:
                turn.inflight_content = None
                if self._tb_state().get(turn.key) is turn:
                    self._tb_state().pop(turn.key)

    async def _tb_deliver_final(self, turn, chat_id, content, reply_to, metadata, kwargs):
        md = dict(metadata or {})
        md.pop("expect_edits", None)
        final = self._tb_final_text(turn, content)
        self.__dict__.setdefault("_tb_last_closed", {})[turn.key] = turn
        turn.final_text = self._tr_redact(str(content or ""))
        turn.publication_final = turn.final_text != str(content or "")
        resend = self._tr_extra().get("turn_final_notify", "edit") == "resend"
        if turn.mode == "edit" and turn.message_id and not resend:
            res = await super().edit_message(chat_id, str(turn.message_id), final, finalize=True,
                                             metadata=md or turn.metadata)
        else:
            res = await super().send(chat_id, final, reply_to=reply_to, metadata=md or None, **kwargs)
            if turn.mode == "edit" and turn.message_id and getattr(res, "success", False):
                try:
                    await super().delete_message(chat_id, str(turn.message_id))
                except Exception as exc:
                    logger.info("telegram-rich[turn]: bubble delete failed (%s)", type(exc).__name__)
        if getattr(res, "success", False) and getattr(res, "message_id", None):
            turn.final_mid = self._tb_register(str(res.message_id), turn)
        return res

    def _tb_final_text(self, turn: Turn, content) -> str:
        """Keep the journal collapsed below the one final answer in both bubble styles."""
        text = str(content or "")
        if (self._tr_extra().get("turn_header_keep_log", True) is False or turn.finalizing
                or "PRLENS_GRAPH:" in text.upper()):
            return text
        log = render_log(turn)
        return f"{text}\n\n{log}" if log and text.strip() else text

    def _tb_late(self, turn: Turn, chat_id, content, new_bubble: bool) -> None:
        """End-of-turn drain of a FINISHED turn: never reopen it, but keep its tool lines (header style
        re-edits the final's collapsed log once, debounced) instead of losing the last ones."""
        if not (self._tb_header() and turn.final_mid and not turn.finalizing):
            return
        before = list(turn.tools())
        turn.absorb_runner(self._tr_redact(content), new_bubble=new_bubble)
        if turn.tools() == before or self._tr_extra().get("turn_header_keep_log", True) is False:
            return
        if turn.publication_final:
            return
        if turn.late_task and not turn.late_task.done():
            return

        async def _reedit():
            try:
                await asyncio.sleep(0.15)
                await super(TurnBubbleMixin, self).edit_message(
                    chat_id, turn.final_mid, self._tb_final_text(turn, turn.final_text), finalize=True,
                    metadata=turn.metadata)
            except Exception as exc:  # noqa: BLE001
                logger.info("telegram-rich[turn]: late log edit failed (%s)", type(exc).__name__)
        turn.late_task = asyncio.get_running_loop().create_task(_reedit())

    def _tb_absorb_before_reset(self, chat_id, metadata, lines) -> None:
        """Called (sync) by the patched TurnRunner._reset_progress_bubble: keep tool lines the runner
        buffered but had not delivered yet (the core drops them on a bubble reset)."""
        if not self._tb_enabled() or not lines:
            return
        turn = self._tb_state().get(turn_key(chat_id, metadata))
        if turn is None or turn.closed:
            return
        before = len(turn.log)
        turn.absorb_runner(self._tr_redact("\n".join(str(x) for x in lines)), new_bubble=False)
        if len(turn.log) != before:
            self._tb_schedule(turn, chat_id, 0.0)
        turn.cur_idx, turn.synced = [], False   # the runner opens a new bubble next

    def _tb_runner_lines(self, chat_id, metadata, lines) -> None:
        """Called (sync) by the patched TurnRunner._progress_absorb with the runner's CURRENT bubble
        lines. The core throttles by sleeping and `continue` - the last tool line of a quiet period is
        only edited in at the next queue item or at the end-of-turn drain (after the final). Taking the
        lines at absorb time keeps the header on the real current step."""
        if not self._tb_enabled() or not lines:
            return
        turn = self._tb_state().get(turn_key(chat_id, metadata))
        if turn is None or turn.closed or not turn.synced:
            return
        before = turn.tool_seq
        turn.absorb_runner(self._tr_redact("\n".join(str(x) for x in lines)), new_bubble=False)
        if turn.tool_seq != before:
            self._tb_schedule(turn, chat_id, 0.0)

    # ---- intercepted entry points ----
    def prefers_fresh_final_streaming(self, content, metadata=None):
        if self._tb_enabled():
            return False  # keep edit-in-place; the turn may own a synthetic preview id
        return super().prefers_fresh_final_streaming(content, metadata=metadata)

    async def _tb_progress_send(self, chat_id, content, metadata):
        existed = turn_key(chat_id, metadata) in self._tb_state()
        turn = self._tb_turn(chat_id, metadata)
        self._tb_activity(turn)
        before = turn.tool_seq
        turn.absorb_runner(self._tr_redact(content), new_bubble=True)
        turn.synced = True
        # header style: every new tool call must reach the grey line; force past the throttle
        force = (not existed) or (self._tb_header() and turn.tool_seq != before)
        await self._tb_flush(turn, chat_id, force=force)
        return self._tb_result(turn)

    async def send(self, chat_id, content, reply_to=None, metadata=None, **kwargs):
        if not self._tb_enabled():
            return await super().send(chat_id, content, reply_to=reply_to, metadata=metadata, **kwargs)
        md = metadata or {}
        key = turn_key(chat_id, metadata)
        turn = self._tb_state().get(key)
        if turn is not None and turn.closed:
            if caller_kind() == "send" or md.get("_interim_send") or md.get("expect_edits"):
                return self._tb_result(turn)
            # Both callers observed the same turn before its final transport operation completed.
            # A different payload (e.g. the tail of a multipart reply) keeps its own delivery.
            same = turn.inflight_content == content
            async with turn.lock:
                if same:
                    return turn.final_result or self._tr_unknown_result()
        if key not in self._tb_state():
            if caller_kind() == "send" and late_progress():
                done = self.__dict__.get("_tb_last_closed", {}).get(key)
                if done is not None:
                    self._tb_late(done, chat_id, content, new_bubble=True)
                return _ok(f"tb-late:{next(_ids)}")  # end-of-turn drain of a finished turn: never reopen
            fin = self._tb_finalizing(chat_id, metadata)
            if fin is not None and not caller_kind():  # tail of a long final: plain delivery
                if md.get("notify") and consumer_finalize_kind() == "final":
                    fin.finalizing = False
                return await super().send(chat_id, content, reply_to=reply_to, metadata=metadata, **kwargs)
        try:
            if caller_kind() == "send":
                return await self._tb_progress_send(chat_id, content, metadata)
            turn = self._tb_state().get(key)
            if md.get("_interim_send"):
                if not str(content or "").strip():
                    return _ok(None)
                turn = self._tb_turn(chat_id, metadata)
                self._tb_activity(turn)
                clean = self._tr_redact(content)
                # Own id per interim note: a caller that later edits it (the long-running heartbeat)
                # updates this line, never the whole bubble and never the wire with a synthetic id.
                owner = self._tb_register(f"tb-note:{next(_ids)}", turn)
                turn.upsert_note(owner, clean if self._tb_header() else _compact(clean))
                turn.live = ""
                await self._tb_flush(turn, chat_id)
                return _ok(owner)
            if md.get("expect_edits"):  # stream consumer preview: shown inside the bubble
                turn = self._tb_turn(chat_id, metadata)
                turn.saw_consumer = True
                self._tb_activity(turn)
                turn.live = strip_cursor(self._tr_redact(content))
                turn.writing = True
                await self._tb_flush(turn, chat_id)
                return _ok(self._tb_register(f"tb-live:{next(_ids)}", turn))
            if turn is not None and md.get("notify"):
                kind = consumer_finalize_kind()
                if kind is not None or turn.saw_consumer:
                    return await self._tb_consumer_finalize(turn, chat_id, content, reply_to, metadata,
                                                            kwargs, kind)
        except _WireFailure as exc:
            broken = self._tb_state().get(key)
            if broken is not None and broken.opening_failure is None:
                self._tb_close(broken)
            return exc.result
        turn = self._tb_state().get(key)
        if turn is not None:
            return await self._tb_finish(turn, chat_id, content, reply_to, metadata, kwargs)
        return await super().send(chat_id, content, reply_to=reply_to, metadata=metadata, **kwargs)

    async def edit_message(self, chat_id, message_id, content, *, finalize=False, metadata=None, **kwargs):
        turn = self._tb_ids().get(str(message_id)) if self._tb_enabled() else None
        mid = str(message_id)
        if turn is None:
            if mid.startswith("tb-"):
                # Synthetic ids never existed on Telegram; the stock adapter would int() them.
                return _fail(f"unknown synthetic message id {mid}")
            return await super().edit_message(chat_id, message_id, content, finalize=finalize,
                                              metadata=metadata, **kwargs)
        if turn.closed:
            if finalize and turn.inflight_content == content and not caller_kind():
                async with turn.lock:
                    return turn.final_result or self._tr_unknown_result()
            if mid.startswith("tb-") or caller_kind() == "edit":
                if caller_kind() == "edit":
                    self._tb_late(turn, chat_id, content, new_bubble=False)
                return _ok(mid)  # late core flush / consumer edit after the seal: keep the final
            return await super().edit_message(chat_id, message_id, content, finalize=finalize,
                                              metadata=metadata, **kwargs)
        try:
            if mid.startswith("tb-final:"):
                if turn.pending is not None:
                    turn.pending["content"] = content
                return _ok(mid)
            if mid.startswith("tb-live:"):
                turn.saw_consumer = True
                if finalize:  # segment preamble, head of a long final, or the final
                    res = await self._tb_consumer_finalize(turn, chat_id, content, None,
                                                           metadata or turn.metadata, {},
                                                           consumer_finalize_kind())
                    return res if not getattr(res, "success", False) else _ok(getattr(res, "message_id", None) or mid)
                self._tb_activity(turn)
                turn.live = strip_cursor(self._tr_redact(content))
                turn.writing = True
                await self._tb_flush(turn, chat_id)
                return _ok(mid)
            if caller_kind() == "edit":
                self._tb_activity(turn)
                before = turn.tool_seq
                turn.absorb_runner(self._tr_redact(content), new_bubble=False)
                force = self._tb_header() and turn.tool_seq != before
                await self._tb_flush(turn, chat_id, force=force)
                return self._tb_result(turn)
            if mid.startswith("tb-"):
                # Any other caller editing a synthetic id (e.g. the long-running heartbeat in
                # gateway/run_turn.py): its text is one note of the turn, updated in place. Not agent
                # activity: a held candidate final must stay the final (no _tb_activity here).
                clean = self._tr_redact(content)
                if turn.upsert_note(mid, clean if self._tb_header() else _compact(clean)):
                    await self._tb_flush(turn, chat_id)
                return _ok(mid)
        except _WireFailure as exc:
            return exc.result
        return await super().edit_message(chat_id, message_id, content, finalize=finalize,
                                          metadata=metadata, **kwargs)

    async def send_draft(self, chat_id, draft_id, content, metadata=None, *args, **kwargs):
        """Stream consumer draft frames are folded into the turn's single draft (one draft surface)."""
        if not self._tb_enabled():
            return await super().send_draft(chat_id, draft_id, content, metadata, *args, **kwargs)
        if turn_key(chat_id, metadata) not in self._tb_state() and self._tb_finalizing(chat_id, metadata):
            return _ok(None)  # the final is being delivered; a late frame would only flash a stale draft
        try:
            turn = self._tb_turn(chat_id, metadata)
            turn.saw_consumer = True
            self._tb_activity(turn)
            turn.live = strip_cursor(content)
            turn.writing = True
            await self._tb_flush(turn, chat_id)
            return _ok(None)
        except _WireFailure as exc:
            return exc.result
        except Exception as exc:
            logger.warning("telegram-rich[turn]: draft outcome unknown (%s)", type(exc).__name__)
            return self._tr_unknown_result()

    async def delete_message(self, chat_id, message_id, *args, **kwargs):
        """Fresh-final preview cleanup: synthetic ids never existed on Telegram."""
        if str(message_id).startswith("tb-") and str(message_id) in self._tb_ids():
            return True
        return await super().delete_message(chat_id, message_id, *args, **kwargs)


class _WireFailure(Exception):
    def __init__(self, result):
        self.result = result


def _current_task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _ok(message_id):
    from gateway.platforms.base import SendResult  # core type; exists in every supported core
    return SendResult(success=True, message_id=message_id)


def _fail(error: str):
    from gateway.platforms.base import SendResult
    return SendResult(success=False, error=error)


def patch_turn_runner() -> bool:
    """Runtime wrap (no file edit) of TurnRunner._reset_progress_bubble: before the core drops the
    current bubble's buffered lines, hand them to a turn-bubble adapter. Idempotent, fail-open."""
    try:
        from gateway.run_turn_runner import TurnRunner
    except Exception:
        return False
    orig = getattr(TurnRunner, "_reset_progress_bubble", None)
    if orig is None or getattr(orig, "_telegram_rich", False):
        return orig is not None

    def _reset_progress_bubble(self, st):
        try:
            absorb = getattr(st.adapter, "_tb_absorb_before_reset", None)
            if absorb is not None and st.progress_lines:
                absorb(self._ctx.source.chat_id, self._ctx._progress_metadata, list(st.progress_lines))
        except Exception as exc:  # noqa: BLE001
            logger.debug("telegram-rich[turn]: absorb before reset skipped (%s)", type(exc).__name__)
        return orig(self, st)
    _reset_progress_bubble._telegram_rich = True  # type: ignore[attr-defined]
    _reset_progress_bubble.__wrapped__ = orig  # type: ignore[attr-defined]
    TurnRunner._reset_progress_bubble = _reset_progress_bubble

    absorb = getattr(TurnRunner, "_progress_absorb", None)
    if absorb is not None and not getattr(absorb, "_telegram_rich", False):
        def _progress_absorb(self, st, raw):
            res = absorb(self, st, raw)
            try:
                hook = getattr(st.adapter, "_tb_runner_lines", None)
                if hook is not None and st.progress_lines:
                    hook(self._ctx.source.chat_id, self._ctx._progress_metadata, list(st.progress_lines))
            except Exception as exc:  # noqa: BLE001
                logger.debug("telegram-rich[turn]: absorb hook skipped (%s)", type(exc).__name__)
            return res
        _progress_absorb._telegram_rich = True  # type: ignore[attr-defined]
        _progress_absorb.__wrapped__ = absorb  # type: ignore[attr-defined]
        TurnRunner._progress_absorb = _progress_absorb
    return True
