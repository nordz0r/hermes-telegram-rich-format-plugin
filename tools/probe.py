"""Run inside a Hermes tree; print every byte the Telegram adapter / cron delivery emits as JSON.

usage: python probe.py <hermes_tree> <out.json> [--plugin <plugin_dir>]

The same corpus runs against the patched dd tree (reference) and a clean tree + this plugin
(candidate); compare.py diffs the two JSON files byte for byte.
"""
from __future__ import annotations

import asyncio
import atexit
import hashlib
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

TOOLS = Path(__file__).resolve().parent
# Scratch profile home. $DDRF_PROBE_DIR pins it; otherwise a fresh private temp dir per run, so two runs never
# share (or delete) each other's files. Paths in the output are normalised to {HOME}.
_PINNED = os.environ.get("DDRF_PROBE_DIR")
HOME = Path(_PINNED or tempfile.mkdtemp(prefix="ddrf-probe-")) / "home"
if not _PINNED:
    atexit.register(shutil.rmtree, HOME.parent, ignore_errors=True)


def setup_home() -> None:
    if HOME.exists():
        shutil.rmtree(HOME)  # only our own "home" subdirectory, never the pinned parent
    (HOME / "cache" / "scratch").mkdir(parents=True)
    for f in (TOOLS / "media").iterdir():
        shutil.copy(f, HOME / "cache" / "scratch" / f.name)
    (HOME / 'config.yaml').write_text('plugins:\n  enabled: [telegram-rich-replies]\n  entries:\n'
                                      '    telegram-rich-replies:\n      settings: {rich_all: false, publish_media: true}\n',
                                      encoding='utf-8')
    os.environ["HERMES_HOME"] = str(HOME)


def load_plugin(plugin_dir: Path):
    spec = importlib.util.spec_from_file_location(
        "hermes_plugins.telegram_rich_replies", plugin_dir / "__init__.py", submodule_search_locations=[str(plugin_dir)])
    sys.modules.setdefault("hermes_plugins", type(sys)("hermes_plugins"))
    sys.modules["hermes_plugins"].__path__ = []
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    mod.register(SimpleNamespace(get_config=lambda k, d=None: d))
    return mod


def install_telegram_mock(tree: Path) -> None:
    """Hermes' own test double for python-telegram-bot (tests/gateway/conftest.py)."""
    try:
        import telegram  # noqa: F401
        return
    except ImportError:
        pass
    spec = importlib.util.spec_from_file_location("_hermes_gw_conftest", tree / "tests" / "gateway" / "conftest.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._ensure_telegram_mock()


TR_DIR = Path(sys.argv[sys.argv.index("--telegram-rich") + 1]).resolve() if "--telegram-rich" in sys.argv else None


def load_telegram_rich(tr_dir: Path):
    """The live telegram-rich plugin (wrap mode, as on dd today)."""
    spec = importlib.util.spec_from_file_location(
        "hermes_plugins.telegram_rich", tr_dir / "__init__.py", submodule_search_locations=[str(tr_dir)])
    sys.modules.setdefault("hermes_plugins", type(sys)("hermes_plugins"))
    sys.modules["hermes_plugins"].__path__ = []
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def fake_upload(data: bytes, proxy, trust_env) -> str:
    kind = "mp4" if data[4:8] == b"ftyp" else ("png" if data.startswith(b"\x89PNG") else "gif")
    return f"https://www.jpg.wtf/{hashlib.sha256(data).hexdigest()[:12]}.{kind}"


def jsonable(value):
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return type(value).__name__


def calls(bot) -> list:
    out = []
    for name in ("do_api_request", "send_message", "send_message_draft", "edit_message_text", "delete_message",
                 "send_photo", "send_animation", "send_video"):
        m = getattr(bot, name)
        for c in m.call_args_list:
            out.append([name, jsonable(list(c.args)), jsonable(dict(c.kwargs))])
    return out


async def run(tree: Path, plugin_dir: Path | None) -> dict:
    from unittest.mock import AsyncMock, MagicMock
    install_telegram_mock(tree)
    from gateway.config import PlatformConfig
    import plugins.platforms.telegram.adapter as amod
    plugin = load_plugin(plugin_dir) if plugin_dir else None
    tr = load_telegram_rich(TR_DIR) if TR_DIR else None
    import gateway.pr_lens_publish as plp
    import gateway.paperbanana_publish as pbp
    plp._upload = fake_upload
    pbp._upload = fake_upload
    from telegram.error import BadRequest
    sys.path.insert(0, str(TOOLS))
    from corpus import CORPUS

    def make(rich_error=None):
        a = amod.TelegramAdapter(PlatformConfig(enabled=True, token="fake-token", extra={"rich_messages": True}))
        bot = MagicMock()
        bot.do_api_request = AsyncMock(return_value=SimpleNamespace(message_id=123)) if rich_error is None \
            else AsyncMock(side_effect=rich_error)
        bot.send_message = AsyncMock(return_value=MagicMock(message_id=1))
        bot.send_chat_action = AsyncMock()
        bot.send_message_draft = AsyncMock(return_value=True)
        bot.edit_message_text = AsyncMock(return_value=MagicMock(message_id=1))
        bot.delete_message = AsyncMock(return_value=True)
        for n in ("send_photo", "send_animation", "send_video"):
            setattr(bot, n, AsyncMock(return_value=MagicMock(message_id=2)))
        a._bot = bot
        if tr is not None:
            a = tr.wrap_adapter(a)
        return a

    result: dict = {"prepared_publish": {}, "prepared_preview": {}, "rich": {}, "send": {}, "send_expect_edits": {}, "send_rich_rejected": {},
                    "edit_final": {}, "edit_interim": {}, "draft": {}}
    for key, raw in CORPUS.items():
        content = raw.replace("{SCRATCH}", str(HOME / "cache" / "scratch"))
        for bucket, publish in (("prepared_publish", True), ("prepared_preview", False)):
            setup_cache()
            _p = make()
            _p._pr_lens_home = HOME  # what the dd hunk sets in __init__
            _p._pr_lens_proxy_configured = None
            if not hasattr(_p, "_prepare_pr_lens"):  # stock tree without the dd hunk or the plugin
                result[bucket][key] = None
                continue
            text = await _p._prepare_pr_lens(content, publish=publish)
            result[bucket][key] = await _p._prepare_paperbanana(text, publish=publish)
        _a = make()
        if os.environ.get("DDRF_DEBUG"):
            from hermes_plugins.telegram_rich_replies import telegram_patch as _tp, profile as _pf
            print("DBG", key, _a._update_receipt_dir, _tp.is_active(_a), _pf._read(Path(_a._update_receipt_dir)))
        result["rich"][key] = _a._needs_rich_rendering(content)
        for bucket, coro in (
            ("send", lambda a: a.send("12345", content)),
            ("send_expect_edits", lambda a: a.send("12345", content, metadata={"expect_edits": True})),
            ("edit_final", lambda a: a.edit_message("12345", "77", content, finalize=True)),
            ("edit_interim", lambda a: a.edit_message("12345", "77", content, finalize=False)),
            ("draft", lambda a: a.send_draft("12345", 1, content)),
        ):
            setup_cache()
            a = make()
            r = await coro(a)
            result[bucket][key] = {"result": [r.success, r.message_id, jsonable(r.raw_response)], "calls": calls(a._bot)}
        setup_cache()
        a = make(BadRequest("can't parse rich message"))
        r = await a.send("12345", content)
        result["send_rich_rejected"][key] = {"result": [r.success, r.message_id], "calls": calls(a._bot)}
    result["cron"] = cron_cases()
    result["plugin_status"] = plugin.status() if plugin else None
    return result


def setup_cache():
    for d in ("pr_lens", "paperbanana", "pr-lens", "pr_lens_cache"):
        shutil.rmtree(HOME / "cache" / d, ignore_errors=True)
    for p in (HOME / "cache").iterdir():
        if p.name != "scratch":
            shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink()


def cron_cases() -> dict:
    from cron import scheduler as sched
    from cron import scheduler_delivery as delivery
    import gateway.config
    handler = HOME / "handler.py"
    handler.write_text(
        "LOG = []\n"
        "def deliver(job, target, content, profile_home, *, for_failure=False):\n"
        "    import json, pathlib\n"
        "    p = pathlib.Path(profile_home) / 'handler.log'\n"
        "    with p.open('a') as f: f.write(json.dumps([job['id'], target, content, str(profile_home), for_failure]) + '\\n')\n"
        "    mode = job.get('mode')\n"
        "    if mode == 'raise': raise RuntimeError('boom')\n"
        "    if mode == 'pass': return False, None\n"
        "    if mode == 'err_second': return True, (None if target['chat_id'] == '123' else 'second target failed')\n"
        "    if mode == 'secret_err': return True, 'send failed, api_key=sk-' + 'a1B2c3D4' * 5\n"
        "    return True, ('Rich queued' if for_failure else None)\n")
    out = {}
    orig_targets, orig_prepare = delivery._resolve_delivery_targets, delivery._prepare_target_delivery
    orig_load, orig_gw = sched.load_config, gateway.config.load_gateway_config
    fell_through = []
    try:
        gateway.config.load_gateway_config = lambda: gateway.config.GatewayConfig()
        delivery._resolve_delivery_targets = lambda *a, **k: [{"platform": "telegram", "chat_id": "123"},
                                                              {"platform": "telegram", "chat_id": "456"}]
        # The innermost stock function: record fall-through, deliver nothing.
        stock = getattr(orig_prepare, "__wrapped__", orig_prepare)

        def recording(job, target, *a, **k):
            fell_through.append([job["id"], target["chat_id"]])
            return None
        if getattr(orig_prepare, "__wrapped__", None) is not None:  # plugin wrapper present: wrap its stock
            from hermes_plugins.telegram_rich_replies import cron_patch
            delivery._prepare_target_delivery = cron_patch.make_wrapper(delivery, recording)
        else:
            delivery._prepare_target_delivery = recording
        for case, cfg, job, fail in (
            ("handled", {"cron": {"delivery_handler": str(handler)}}, {"id": "j1"}, False),
            ("handled_failure", {"cron": {"delivery_handler": str(handler)}}, {"id": "j2"}, True),
            ("raises", {"cron": {"delivery_handler": str(handler)}}, {"id": "j3", "mode": "raise"}, False),
            ("not_handled", {"cron": {"delivery_handler": str(handler)}}, {"id": "j4", "mode": "pass"}, False),
            ("missing_file", {"cron": {"delivery_handler": str(HOME / "missing.py")}}, {"id": "j5"}, False),
            ("no_handler", {"cron": {}}, {"id": "j6"}, False),
            # v1.0.3 core hunk: reached counter, redaction of handler error and payload, media-policy drops
            ("error_on_second_target", {"cron": {"delivery_handler": str(handler)}}, {"id": "j7", "mode": "err_second"}, False),
            ("secret_in_handler_error", {"cron": {"delivery_handler": str(handler)}}, {"id": "j8", "mode": "secret_err"}, False),
            ("media_dropped_by_policy", {"cron": {"delivery_handler": str(handler)}}, {"id": "j9", "content": "report\nMEDIA:/nonexistent/dir/x.png"}, False),
            ("secret_in_payload", {"cron": {"delivery_handler": str(handler)}}, {"id": "j10", "content": "token sk-" + "Zy9X8w7V" * 5 + " leaked"}, False),
            # media kept by the policy, partial drop, media-only drop, failure notice, load_config failure
            ("media_kept", {"cron": {"delivery_handler": str(handler)}}, {"id": "j11", "content": "see sk-" + "Qw3Er4Ty" * 5 + "\nMEDIA:" + str(HOME / "cache" / "scratch" / "figure.png")}, False),
            ("media_partial_drop", {"cron": {"delivery_handler": str(handler)}}, {"id": "j12", "content": "partial\nMEDIA:" + str(HOME / "cache" / "scratch" / "figure.png") + "\nMEDIA:/nonexistent/y.png"}, False),
            ("media_only_dropped", {"cron": {"delivery_handler": str(handler)}}, {"id": "j13", "content": "MEDIA:/nonexistent/z.png"}, False),
            ("failure_error_on_second", {"cron": {"delivery_handler": str(handler)}}, {"id": "j14", "mode": "err_second"}, True),
            ("no_handler_with_media", {"cron": {}}, {"id": "j15", "content": "hi\nMEDIA:/nonexistent/q.png"}, False),
            ("load_config_fails", {"cron": {"delivery_handler": str(handler)}, "_raise": True}, {"id": "j16"}, False),
        ):
            fell_through.clear()
            (HOME / "handler.log").unlink(missing_ok=True)
            def _load(cfg=cfg):
                if cfg.get("_raise"):
                    raise RuntimeError("config unreadable")
                return cfg
            sched.load_config = _load
            jd = dict(job)
            res = delivery._deliver_result(jd, jd.pop("content", "cron output **bold**"), for_failure=fail)
            log = (HOME / "handler.log").read_text() if (HOME / "handler.log").exists() else ""
            out[case] = {"result": res, "handler_log": log.replace(str(HOME), "{HOME}"), "fell_through": list(fell_through),
                         "reached_none": jd.get("last_delivery_reached_none")}
    finally:
        delivery._resolve_delivery_targets, delivery._prepare_target_delivery = orig_targets, orig_prepare
        sched.load_config, gateway.config.load_gateway_config = orig_load, orig_gw
    return out


def main() -> None:
    tree = Path(sys.argv[1]).resolve()
    out = Path(sys.argv[2]).resolve()
    plugin_dir = Path(sys.argv[sys.argv.index("--plugin") + 1]).resolve() if "--plugin" in sys.argv else None
    os.chdir(tree)
    sys.path.insert(0, str(tree))
    setup_home()
    import logging
    logging.basicConfig(level=logging.WARNING)
    data = asyncio.run(run(tree, plugin_dir))
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    print("wrote", out, "plugin_status:", data["plugin_status"])


if __name__ == "__main__":
    main()
