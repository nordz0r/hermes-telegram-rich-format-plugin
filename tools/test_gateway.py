"""Offline integration: run with the Hermes venv and one argument, the Hermes source tree."""
import asyncio, importlib, importlib.util, json, os, sys, tempfile
from pathlib import Path
from types import SimpleNamespace

code = Path(sys.argv[1]).resolve(strict=True)
plugin = Path(__file__).resolve().parents[1]
workspace = tempfile.TemporaryDirectory()
home = Path(workspace.name) / 'home'
home.mkdir()
os.environ.update(HERMES_HOME=str(home), HOME=workspace.name, HERMES_MANAGED_DIR=str(home / 'managed'),
                  HERMES_DISABLE_LAZY_INSTALLS='1')
sys.path.insert(0, str(code))
from hermes_agent.compat import install
install()

def offline(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "subprocess.Popen", "os.system"}:
        raise RuntimeError("network and child processes are forbidden in Rich check")
sys.addaudithook(offline)


def require(condition, problem):
    if not condition:
        raise AssertionError(problem)


async def wire_check(adapter):
    from telegram.error import BadRequest, RetryAfter, TimedOut
    from gateway.platforms.base import SendResult
    calls, faults = [], []

    class Bot:
        async def do_api_request(self, method, *, api_kwargs):
            calls.append((method, api_kwargs))
            if faults:
                raise faults.pop(0)
            if method == "sendRichMessageDraft":
                return True
            return {"message_id": 31}

        async def send_message(self, **payload):
            calls.append(("sendMessage", payload))
            return SimpleNamespace(message_id=32)

        async def send_message_draft(self, **payload):
            calls.append(("sendMessageDraft", payload))
            return True

        async def send_chat_action(self, **payload):
            raise AssertionError("unexpected wire operation")

    async def noop(*args, **kwargs):
        pass

    adapter._bot = Bot()
    adapter._record_sent_text = noop
    adapter._retrigger_typing = noop
    adapter._hold_chat_outbound_slot = lambda *a: None
    adapter._chat_outbound_slot_remaining = lambda *a: 0
    adapter._rich_drafts_enabled = True
    text = "| A | B |\n|---|---|\n| ✅ | 1 |\n\n- [x] ok\n\n![](https://example.test/a.mp4)"
    draft = await adapter.send_draft("123", 15, "Preview", metadata={})
    require(isinstance(draft, SendResult) and draft.success and draft.message_id is None, "draft result")
    require(calls[-1][0] == "sendRichMessageDraft" and calls[-1][1]["draft_id"] == 15, "draft payload")
    sent = await adapter.send("-100123", text, reply_to="8", metadata={"thread_id": "77"})
    require(isinstance(sent, SendResult) and sent.success and sent.message_id == "31", "send result")
    method, payload = calls[-1]
    require(method == "sendRichMessage" and payload["message_thread_id"] == 77
            and payload["reply_parameters"]["message_id"] == 8 and "| ✅ |" in payload["rich_message"]["markdown"],
            "rich payload or routing")
    edited = await adapter.edit_message("-100123", sent.message_id, "Final", finalize=True, metadata={"thread_id": "77"})
    require(isinstance(edited, SendResult) and edited.success and edited.message_id == "31", "edit result")
    method, payload = calls[-1]
    require(method == "editMessageText" and payload["message_id"] == 31 and "message_thread_id" not in payload,
            "edit payload or routing")
    require(len(calls) == 3, "draft/send/edit call count")
    await adapter.send("123", "")
    require(len(calls) == 3, "empty content wrote to wire")
    faults.append(TimedOut())
    uncertain = await adapter.send("123", "Timeout")
    require(not uncertain.success and not uncertain.retryable and uncertain.raw_response.get("delivery_uncertain")
            and calls[-1][0] == "sendRichMessage" and len(calls) == 4, "ambiguous delivery was retried")
    faults.append(RetryAfter(42))
    flood = await adapter.send("123", "Flood")
    delay = flood.retry_after
    delay = delay.total_seconds() if hasattr(delay, "total_seconds") else delay
    require(not flood.success and delay == 42 and len(calls) == 5, "flood control contract")
    faults.append(BadRequest("invalid rich block"))
    plain = await adapter.send("123", "Plain fallback")
    require(plain.success and plain.message_id == "32" and not adapter._rich_send_disabled
            and [method for method, _ in calls[-2:]] == ["sendRichMessage", "sendMessage"], "400 fallback")

    class MissingEndpoint(Exception):
        error_code = 404

    faults.append(MissingEndpoint("method not found"))
    plain = await adapter.send("123", "Old API")
    require(plain.success and adapter._rich_send_disabled
            and [method for method, _ in calls[-2:]] == ["sendRichMessage", "sendMessage"], "404 fallback")
    return [method for method, _ in calls]
out = {"ok": False, "problems": [], "phase": "stock imports"}
try:
    from gateway.config import PlatformConfig
    from gateway.platform_registry import PlatformEntry, PlatformRegistry

    out["phase"] = "plugin import"
    spec = importlib.util.spec_from_file_location("_operator_rich_plugin", plugin / "__init__.py",
                                                   submodule_search_locations=[str(plugin)])
    rich = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = rich
    spec.loader.exec_module(rich)
    registry = PlatformRegistry()
    attempts = []
    def register_platform(**kwargs):
        # Passive probe only; checking must never lazy-install missing dependencies.
        kwargs["ensure_deps_fn"] = None
        registry.register(PlatformEntry(**kwargs))
    def load_stock():
        attempts.append(1)
        stock = importlib.import_module("plugins.platforms.telegram.adapter")
        stock.register(SimpleNamespace(register_platform=register_platform))

    out["phase"] = "deferred stock registration"
    registry.register_deferred("telegram", load_stock)
    rich.register(None)
    bridge = PlatformRegistry.create_adapter
    require(not attempts, "Rich register triggered deferred stock loader")
    rich.register(None)
    require(bridge is PlatformRegistry.create_adapter and not attempts, "Rich registered twice")
    cfg = PlatformConfig(enabled=True, extra={"rich_messages": True, "rich_drafts": True})
    from plugins.platforms.telegram.adapter import TelegramAdapter
    config = home / 'config.yaml'
    config.write_text('plugins:\n  enabled: [telegram-rich-replies]\n  entries:\n'
                      '    telegram-rich-replies:\n      settings: {turn_bubble: true, turn_header: true}\n')
    adapter = registry.create_adapter('telegram', cfg)
    require(isinstance(adapter, TelegramAdapter) and len(attempts) == 1, 'factory ownership')
    receipt = json.loads((home / 'state/telegram-rich-replies.json').read_text())
    require(receipt['pid'] == os.getpid() and receipt['flags']['rich_all'], 'missing runtime receipt')
    require(not receipt['flags']['pr_lens_publish'], 'publication enabled without consent')
    require(receipt['flags']['turn_bubble'] and receipt['flags']['turn_header'], 'turn hook not installed')
    require(adapter._tb_enabled() and adapter._tb_header(), 'turn policy inactive')
    config.write_text('plugins:\n  enabled: [telegram-rich-replies]\n')
    require(not adapter._tb_enabled(), 'stale turn settings')
    out['methods'] = asyncio.run(wire_check(adapter))
    config.write_text('plugins:\n  enabled: []\n')
    rich.profile.clear_cache()
    require(type(registry.create_adapter('telegram', cfg)) is TelegramAdapter, 'inactive profile changed')
    print(json.dumps({'status': 'ok', 'methods': out['methods'], 'cron': rich.status()['cron']}))
finally:
    workspace.cleanup()
