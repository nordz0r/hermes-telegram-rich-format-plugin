"""A stand-in with the stock TelegramAdapter shape the plugin wraps (v0.23.2 / v1.0.0)."""
import json
import pathlib
from types import SimpleNamespace

GOLDEN = json.loads((pathlib.Path(__file__).parent / "fixtures" / "golden.json").read_text(encoding="utf-8"))
_STOCK_RICH = {}
for _case in GOLDEN["cases"].values():
    _STOCK_RICH[_case["content"]] = _case["rich_stock"]


def make_adapter_class(*, core_patched=False, drop=()):
    """Fresh class per test (install() mutates it). ``drop`` removes stock methods."""

    class TelegramAdapter:
        MAX_MESSAGE_LENGTH = 4096

        def __init__(self, home, extra=None):
            self._update_receipt_dir = home
            self.config = SimpleNamespace(extra=extra or {})
            self._bot = object()
            self.name = "Telegram"
            self.calls = []
            self.slot_busy = False
            self.cooldown = None

        def _needs_rich_rendering(self, content):
            return _STOCK_RICH.get(content, False)

        async def _send_text_locked(self, chat_id, content, reply_to, metadata):
            if self.cooldown is not None:
                self.calls.append(("refused", content))
                return "refused"
            self.calls.append(("send", content))
            return "sent"

        async def edit_message(self, chat_id, message_id, content, *, finalize=False, metadata=None):
            if not finalize and len(content) <= self.MAX_MESSAGE_LENGTH and self.slot_busy:
                self.calls.append(("skipped", content))
                return "skipped"
            self.calls.append(("edit", content, finalize))
            return "edited"

        async def send_draft(self, chat_id, draft_id, content, metadata=None):
            self.calls.append(("draft", content))
            return "drafted"

        def _chat_outbound_slot_remaining(self, chat_id):
            return 1.0 if self.slot_busy else 0.0

        def _send_flood_cooldown_remaining(self, chat_id):
            return self.cooldown

    if core_patched:
        async def _prepare_pr_lens(self, content, *, publish=True):
            return content
        TelegramAdapter._prepare_pr_lens = _prepare_pr_lens
    for name in drop:
        delattr(TelegramAdapter, name)
    return TelegramAdapter
