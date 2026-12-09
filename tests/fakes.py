"""A stand-in with the stock TelegramAdapter shape the plugin wraps (v0.23.2 / v1.0.0)."""
import json
import pathlib
from types import SimpleNamespace

GOLDEN = json.loads((pathlib.Path(__file__).parent / "fixtures" / "golden.json").read_text(encoding="utf-8"))
_STOCK_RICH = {}
for _case in GOLDEN["cases"].values():
    _STOCK_RICH[_case["content"]] = _case["rich_stock"]


class FailingSetattr(type):
    """Metaclass whose classes refuse ``setattr`` for the names in ``refuse`` (simulates a hostile core)."""
    refuse: tuple = ()
    refuse_del: tuple = ()

    def __setattr__(cls, name, value):
        if name in type(cls).refuse:
            raise RuntimeError(f"setattr {name} refused")
        super().__setattr__(name, value)

    def __delattr__(cls, name):
        if name in type(cls).refuse_del:
            raise RuntimeError(f"delattr {name} refused")
        super().__delattr__(name)


def make_adapter_class(*, core_patched=False, core_missing=(), drop=(), extra_param=False, refuse=(), refuse_del=()):
    """Fresh class per test (install() mutates it). ``drop`` removes stock methods.

    ``core_patched`` builds the class with the whole dd core hunk; ``core_missing`` removes parts of it
    (``init``, ``rich``, ``send``, ``edit``, ``draft``, ``def_pr_lens``, ``def_paperbanana``).
    ``extra_param`` adds a keyword parameter to ``_send_text_locked`` and ``send_draft`` (a newer core).
    ``refuse`` / ``refuse_del`` make setattr / delattr of these names raise.

    The class is generated from source: the plugin tells patched from stock by the names inside the
    method bodies (``co_names``), so a branch inside one body would not do.
    """
    def part(name):
        return core_patched and name not in core_missing

    kw = ", *, thread_hint=None" if extra_param else ""
    hint = "            if thread_hint is not None:\n                self.calls.append(('thread_hint', thread_hint))\n" if extra_param else ""
    hint_draft = hint.replace("            if", "        if").replace("                self", "            self") if extra_param else ""
    send_prep = (
        "            content = await self._prepare_pr_lens(content, publish=True)\n"
        "            content = await self._prepare_paperbanana(content, publish=True)\n") if part("send") else ""
    edit_prep = (
        "            content = await self._prepare_pr_lens(content, publish=finalize)\n"
        "            content = await self._prepare_paperbanana(content, publish=finalize)\n") if part("edit") else ""
    draft_prep = (
        "        content = await self._prepare_pr_lens(content, publish=False)\n"
        "        content = await self._prepare_paperbanana(content, publish=False)\n") if part("draft") else ""
    init_attr = "        self._pr_lens_home = home\n" if part("init") else ""
    rich = ("        if 'PRLENS' in content or 'PAPERBANANA' in content:\n            return True\n") if part("rich") else ""
    src = (
        "class TelegramAdapter(metaclass=meta):\n"
        "    MAX_MESSAGE_LENGTH = 4096\n"
        "    def __init__(self, home, extra=None):\n"
        "        self._update_receipt_dir = home\n"
        "        self.config = SimpleNamespace(extra=extra or {})\n"
        "        self._bot = object()\n"
        "        self.name = 'Telegram'\n"
        "        self.calls = []\n"
        "        self.slot_busy = False\n"
        "        self.cooldown = None\n" + init_attr +
        "    def _needs_rich_rendering(self, content):\n" + rich +
        "        return STOCK_RICH.get(content, False)\n"
        f"    async def _send_text_locked(self, chat_id, content, reply_to, metadata{kw}):\n"
        "        if self.cooldown is not None:\n"
        "            self.calls.append(('refused', content))\n"
        "            return 'refused'\n"
        "        if True:\n" + send_prep +
        "            self.calls.append(('send', content))\n" + hint +
        "        return 'sent'\n"
        "    async def edit_message(self, chat_id, message_id, content, *, finalize=False, metadata=None):\n"
        "        if not finalize and len(content) <= self.MAX_MESSAGE_LENGTH and self.slot_busy:\n"
        "            self.calls.append(('skipped', content))\n"
        "            return 'skipped'\n"
        "        if True:\n" + edit_prep +
        "            self.calls.append(('edit', content, finalize))\n"
        "        return 'edited'\n"
        f"    async def send_draft(self, chat_id, draft_id, content, metadata=None{kw}):\n" + draft_prep +
        "        self.calls.append(('draft', content))\n" + hint_draft +
        "        return 'drafted'\n"
        "    def _chat_outbound_slot_remaining(self, chat_id):\n"
        "        return 1.0 if self.slot_busy else 0.0\n"
        "    def _send_flood_cooldown_remaining(self, chat_id):\n"
        "        return self.cooldown\n")
    if part("def_pr_lens"):
        src += ("    async def _prepare_pr_lens(self, content, *, publish=True):\n"
                "        return '\\n'.join(l for l in content.split('\\n') if not l.lstrip().startswith('PRLENS:'))\n")
    if part("def_paperbanana"):
        src += ("    async def _prepare_paperbanana(self, content, *, publish=True):\n"
                "        return content\n")
    meta = (type("Meta", (FailingSetattr,), {"refuse": tuple(refuse), "refuse_del": tuple(refuse_del)})
            if refuse or refuse_del else type)
    ns = {"meta": meta, "SimpleNamespace": SimpleNamespace, "STOCK_RICH": _STOCK_RICH}
    exec(src, ns)  # noqa: S102 - test-only source generated above
    cls = ns["TelegramAdapter"]
    for name in drop:
        type.__delattr__(cls, name)
    return cls
