"""cron.delivery_handler: ports the dd core tests (tests/cron/test_local_delivery_handler.py)."""
import re
import sys
import types

import pytest

from conftest import ENABLED, write_config


def make_delivery_module(*, core_patched=False, rename_locals=False, moved_loop=False):
    """A ``cron.scheduler_delivery`` stand-in with the stock per-target loop shape."""
    mod = types.ModuleType("cron.scheduler_delivery")
    mod.fell_through = []

    def _note_target_error(job, msg, errors):
        errors.append(msg)

    def _prepare_target_delivery(job, target, *, adapters=None, loop=None, config=None, notify_delivery=False,
                                 mirror_enabled=False, mirror_text="", delivery_errors):
        mod.fell_through.append(target["chat_id"])
        return None

    if moved_loop:
        def _deliver_targets(mod, job, adapters, loop):
            delivery_errors = []
            for target in mod.targets:
                mod._prepare_target_delivery(job, target, adapters=adapters, loop=loop, config=None,
                                             notify_delivery=False, mirror_enabled=False, mirror_text="",
                                             delivery_errors=delivery_errors)
            return delivery_errors

        def _deliver_result(job, content, adapters=None, loop=None, *, for_failure=False):
            user_cfg = mod.load_config()
            return "; ".join(_deliver_targets(mod, job, adapters, loop)) or None
        mod._deliver_targets = _deliver_targets
    elif rename_locals:
        def _deliver_result(job, text, adapters=None, loop=None, *, for_failure=False):
            cfg = mod.load_config()
            delivery_errors = []
            for target in mod.targets:
                t = mod._prepare_target_delivery(job, target, adapters=adapters, loop=loop, config=None,
                                                 notify_delivery=False, mirror_enabled=False, mirror_text="",
                                                 delivery_errors=delivery_errors)
            return "; ".join(delivery_errors) or None
    elif core_patched:
        def _deliver_result(job, content, adapters=None, loop=None, *, for_failure=False):
            user_cfg = mod.load_config()
            handler_path = (user_cfg or {}).get("cron", {}).get("delivery_handler")
            return handler_path
    else:
        def _deliver_result(job, content, adapters=None, loop=None, *, for_failure=False):
            try:
                user_cfg = mod.load_config()  # the core suppresses load_config errors
            except Exception:
                user_cfg = None
            delivery_errors = []
            reached = 0
            for target in mod.targets:
                t = mod._prepare_target_delivery(job, target, adapters=adapters, loop=loop, config=None,
                                                 notify_delivery=False, mirror_enabled=False,
                                                 mirror_text=mod.mirror_text, delivery_errors=delivery_errors)
                if t is None:
                    continue
            mod.reached_last = reached
            return "; ".join(delivery_errors) if delivery_errors else None

    mod._note_target_error = _note_target_error
    mod._prepare_target_delivery = _prepare_target_delivery
    mod._deliver_result = _deliver_result
    mod._sched = types.SimpleNamespace(load_config=lambda: mod.load_config(), _deliver_result=_deliver_result)
    mod._redact_cron_payload = lambda text, label: text.replace('SECRET', '[redacted]')
    mod.targets = [{"platform": "telegram", "chat_id": "123"}]
    mod.mirror_text = "MIRROR"
    mod.reached_last = None
    return mod


@pytest.fixture
def delivery(monkeypatch, home):
    def build(**kw):
        mod = make_delivery_module(**kw)
        pkg = types.ModuleType("cron")
        pkg.__path__ = []
        pkg.scheduler_delivery = mod
        monkeypatch.setitem(sys.modules, "cron", pkg)
        monkeypatch.setitem(sys.modules, "cron.scheduler_delivery", mod)
        from telegram_rich_replies import cron_patch
        cron_patch.STATUS.clear()
        return mod, cron_patch.install()
    return build


HANDLER = (
    "def deliver(job, target, content, profile_home, *, for_failure=False):\n"
    "    assert str(profile_home) == job['expected_home']\n"
    "    assert for_failure == job['expected_failure']\n"
    "    return True, 'Rich queued' if job['expected_failure'] else None\n")


@pytest.mark.parametrize("fail", [False, True])
def test_handler_owns_target_without_legacy_fallback(delivery, home, tmp_path, fail):
    mod, status = delivery()
    assert status == "installed"
    handler = tmp_path / "handler.py"
    handler.write_text(HANDLER)
    mod.load_config = lambda: {"cron": {"delivery_handler": str(handler)}}
    job = {"id": "t", "expected_home": str(home), "expected_failure": fail}
    assert mod._deliver_result(job, "content", for_failure=fail) == ("Rich queued" if fail else None)
    assert mod.fell_through == []


def test_broken_policy_fails_closed(delivery, tmp_path):
    mod, _ = delivery()
    mod.load_config = lambda: {"cron": {"delivery_handler": str(tmp_path / "missing.py")}}
    assert "handler failed" in mod._deliver_result({"id": "t"}, "content")
    assert mod.fell_through == []


def test_unhandled_target_takes_the_stock_path(delivery, tmp_path):
    mod, _ = delivery()
    handler = tmp_path / "h.py"
    handler.write_text("def deliver(job, target, content, home, *, for_failure=False):\n    return False, None\n")
    mod.load_config = lambda: {"cron": {"delivery_handler": str(handler)}}
    assert mod._deliver_result({"id": "t"}, "content") is None
    assert mod.fell_through == ["123"]


def test_no_handler_configured_is_stock(delivery):
    mod, _ = delivery()
    mod.load_config = lambda: {"cron": {}}
    assert mod._deliver_result({"id": "t"}, "content") is None
    assert mod.fell_through == ["123"]


def test_profile_without_the_plugin_is_stock(delivery, home, tmp_path):
    mod, _ = delivery()
    handler = tmp_path / "handler.py"
    handler.write_text(HANDLER)
    mod.load_config = lambda: {"cron": {"delivery_handler": str(handler)}}
    write_config(home, "plugins:\n  enabled: []\n")
    assert mod._deliver_result({"id": "t"}, "content") is None
    assert mod.fell_through == ["123"]


def test_core_still_patched_means_idle(delivery):
    mod, status = delivery(core_patched=True)
    assert status == "core-patch"
    assert not hasattr(mod._prepare_target_delivery, "__wrapped__")


def test_changed_call_signature_degrades_to_stock(delivery, tmp_path, caplog):
    mod, status = delivery(rename_locals=True)
    assert status.startswith('error:')
    handler = tmp_path / "handler.py"
    handler.write_text(HANDLER)
    mod.load_config = lambda: {"cron": {"delivery_handler": str(handler)}}
    assert mod._deliver_result({"id": "t"}, "content") is None
    assert mod.fell_through == ["123"]
    assert 'cron install failed' in caplog.text


def test_nested_delivery_restores_outer_context_and_redacts(delivery, monkeypatch, tmp_path, media_policy):
    from telegram_rich_replies import cron_patch
    mod, _ = delivery()
    mod.targets.append({'platform': 'telegram', 'chat_id': '456'})
    _handler_cfg(mod, tmp_path, HANDLER)  # the payload is only built when a handler is configured
    calls = []

    def record(job, target, content, cfg, failure, *args):
        calls.append((job['id'], content, failure))
        if job['id'] == 'outer' and target['chat_id'] == '123':
            mod._deliver_result({'id': 'inner'}, 'nested', for_failure=True)
        return True

    monkeypatch.setattr(cron_patch, 'run_handler', record)
    mod._sched._deliver_result({'id': 'outer'}, 'SECRET')
    assert calls == [('outer', '[redacted]', False), ('inner', 'nested', True),
                     ('inner', 'nested', True), ('outer', '[redacted]', False)]
    assert not mod.fell_through


def test_install_is_idempotent(delivery):
    mod, _ = delivery()
    from telegram_rich_replies import cron_patch
    wrapped = mod._prepare_target_delivery
    assert cron_patch.install() == "installed"
    assert mod._prepare_target_delivery is wrapped


def test_install_refuses_when_deliver_result_no_longer_calls_the_hooked_function(delivery, caplog):
    with caplog.at_level("WARNING"):
        mod, status = delivery(moved_loop=True)
    assert status.startswith("incompatible: _deliver_result no longer calls")
    assert "cron handler off" in caplog.text
    assert not hasattr(mod._prepare_target_delivery, "__wrapped__")


def test_unknown_caller_is_warned_once_and_gets_stock_delivery(delivery, tmp_path, caplog):
    mod, status = delivery()
    assert status == "installed"
    handler = tmp_path / "handler.py"
    handler.write_text(HANDLER)
    mod.load_config = lambda: {"cron": {"delivery_handler": str(handler)}}

    def retry_worker():  # a caller the plugin does not know
        mod._prepare_target_delivery({"id": "t"}, {"chat_id": "9"}, delivery_errors=[])
    with caplog.at_level("WARNING"):
        retry_worker()
        retry_worker()
    assert mod.fell_through == ["9", "9"]
    assert caplog.text.count('No matching cron job context') == 1


def test_unknown_caller_is_silent_in_a_profile_without_the_plugin(delivery, home, caplog):
    mod, _ = delivery()
    write_config(home, "plugins:\n  enabled: []\n")

    def other():
        mod._prepare_target_delivery({"id": "t"}, {"chat_id": "9"}, delivery_errors=[])
    with caplog.at_level("WARNING"):
        other()
    assert caplog.text == ""


def test_decorated_deliver_result_is_still_recognised(delivery, monkeypatch):
    import functools
    mod = make_delivery_module()
    inner = mod._deliver_result
    mod._deliver_result = functools.wraps(inner)(lambda *a, **k: inner(*a, **k))
    pkg = types.ModuleType("cron")
    pkg.__path__ = []
    pkg.scheduler_delivery = mod
    monkeypatch.setitem(sys.modules, "cron", pkg)
    monkeypatch.setitem(sys.modules, "cron.scheduler_delivery", mod)
    from telegram_rich_replies import cron_patch
    assert cron_patch.install() == "installed"


HANDLER_ERR = (
    "def deliver(job, target, content, home, *, for_failure=False):\n"
    "    job['seen'] = job.get('seen', []) + [content]\n"
    "    if target['chat_id'] == '456':\n"
    "        return True, 'send failed SECRET'\n"
    "    return True, None\n")


def _handler_cfg(mod, tmp_path, body):
    handler = tmp_path / "h.py"
    handler.write_text(body)
    mod.load_config = lambda: {"cron": {"delivery_handler": str(handler)}}


@pytest.mark.skipif(sys.version_info < (3, 13), reason="frame locals write through since 3.13 (PEP 667)")
def test_handled_target_counts_as_reached_like_core_1_0_3(delivery, tmp_path):
    mod, _ = delivery()
    mod.targets.append({'platform': 'telegram', 'chat_id': '456'})
    _handler_cfg(mod, tmp_path, HANDLER_ERR)
    assert mod._deliver_result({'id': 't'}, 'content') == 'send failed [redacted]'
    assert mod.reached_last == 1  # 123 delivered, 456 failed


@pytest.mark.skipif(sys.version_info < (3, 13), reason="frame locals write through since 3.13 (PEP 667)")
def test_failed_handler_target_is_not_reached(delivery, tmp_path):
    mod, _ = delivery()
    mod.targets[:] = [{'platform': 'telegram', 'chat_id': '456'}]
    _handler_cfg(mod, tmp_path, HANDLER_ERR)
    mod._deliver_result({'id': 't'}, 'content')
    assert mod.reached_last == 0


def test_handler_error_is_redacted_like_core_1_0_3(delivery, tmp_path):
    mod, _ = delivery()
    mod.targets[:] = [{'platform': 'telegram', 'chat_id': '456'}]
    _handler_cfg(mod, tmp_path, HANDLER_ERR)
    assert mod._deliver_result({'id': 't'}, 'content') == 'send failed [redacted]'


def test_reached_counter_unavailable_warns_once_and_delivery_goes_on(delivery, tmp_path, caplog):
    mod, _ = delivery(rename_locals=True)  # no 'reached' local in the caller; install refuses, call the wrapper by hand
    from telegram_rich_replies import cron_patch
    with caplog.at_level("WARNING"):
        cron_patch._count_reached(sys._getframe(0), object())
        cron_patch._count_reached(sys._getframe(0), object())
    assert caplog.text.count("cannot update the delivered-target counter") == 1


@pytest.fixture
def media_policy(monkeypatch):
    base = types.SimpleNamespace(
        extract_media=staticmethod(lambda c: (re.findall(r"MEDIA:(\S+)", c), c)),
        # /a.png is allowed, every other path is rejected by the policy
        filter_media_delivery_paths=staticmethod(lambda m: [p for p in m if p == "/a.png"]))
    for name, attrs in (("gateway", {}), ("gateway.platforms", {}),
                        ("gateway.platforms.base", {"BasePlatformAdapter": base})):
        mod = types.ModuleType(name)
        mod.__path__ = []
        for k, v in attrs.items():
            setattr(mod, k, v)
        monkeypatch.setitem(sys.modules, name, mod)


def test_media_dropped_by_policy_hands_the_handler_mirror_text(delivery, tmp_path, media_policy):
    mod, _ = delivery()
    _handler_cfg(mod, tmp_path, HANDLER_ERR)
    job = {'id': 't'}
    mod._deliver_result(job, 'text SECRET MEDIA:/a.png MEDIA:/b.png')
    assert job['seen'] == ['MIRROR']


def test_media_kept_by_policy_hands_the_handler_the_redacted_content(delivery, tmp_path, media_policy):
    mod, _ = delivery()
    _handler_cfg(mod, tmp_path, HANDLER_ERR)
    job = {'id': 't'}
    mod._deliver_result(job, 'text SECRET MEDIA:/a.png')  # media present and kept by the policy
    assert job['seen'] == ['text [redacted] MEDIA:/a.png']


def test_media_policy_unavailable_warns_and_hands_mirror_text(delivery, tmp_path, monkeypatch, caplog):
    mod, _ = delivery()
    monkeypatch.setitem(sys.modules, "gateway.platforms.base", None)  # import fails
    _handler_cfg(mod, tmp_path, HANDLER_ERR)
    job = {'id': 't'}
    with caplog.at_level("WARNING"):
        mod._deliver_result(job, 'text SECRET MEDIA:/a.png')
        mod._deliver_result({'id': 'u'}, 'text SECRET MEDIA:/a.png')
    assert job['seen'] == ['MIRROR']
    assert caplog.text.count("cannot check the media path policy") == 1


def test_no_handler_does_not_touch_the_payload(delivery, monkeypatch):
    from telegram_rich_replies import cron_patch
    mod, _ = delivery()
    mod.load_config = lambda: {"cron": {}}
    called = []
    monkeypatch.setattr(cron_patch, "_handler_payload", lambda *a: called.append(a) or "x")
    assert mod._deliver_result({"id": "t"}, "content MEDIA:/a.png") is None
    assert called == [] and mod.fell_through == ["123"]


def test_load_config_failure_is_stock_like_core(delivery, tmp_path):
    mod, _ = delivery()
    _handler_cfg(mod, tmp_path, HANDLER)

    def boom():
        raise RuntimeError("config unreadable")
    mod.load_config = boom
    assert mod._deliver_result({"id": "t"}, "content") is None
    assert mod.fell_through == ["123"]


def test_payload_failure_is_a_handler_failure_like_core(delivery, tmp_path, media_policy):
    mod, _ = delivery()
    _handler_cfg(mod, tmp_path, HANDLER)

    calls = []

    def boom(text, label):
        calls.append(label)
        if label == "local delivery handler payload":
            raise ValueError("redactor broke")
        return text
    mod._redact_cron_payload = boom
    res = mod._deliver_result({"id": "t"}, "content")
    assert res == "cron delivery handler failed (ValueError)"
    assert mod.fell_through == []
