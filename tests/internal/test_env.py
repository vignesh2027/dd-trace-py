import contextvars
import logging
import os
from pathlib import Path
import signal
import sys
import threading
import time
import types

import pytest

# Acquire the env submodule via sys.modules because
# ddtrace.internal.settings.__init__ re-exports dd_environ as `env`, which
# shadows the submodule name for normal `import ... as ...` forms.
from ddtrace.internal.settings.env import dd_environ  # noqa: I001
from tests.utils import override_env_registry


env_module = sys.modules["ddtrace.internal.settings.env"]
ENV_LOGGER = env_module.__name__


def _visible_environ() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if not (key.startswith("OTEL_") and value == "")}


@pytest.fixture(autouse=True)
def reset_warned_keys():
    env_module.is_sensitive("")  # the registry is resolved lazily; the tests below read it directly
    env_module._warned_keys.clear()
    yield
    env_module._warned_keys.clear()


def test_registered_key_no_warning(caplog):
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        env_module._validate_key("DD_AGENT_HOST")
    assert caplog.text == ""


def test_unregistered_dd_key_logs_once(caplog):
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        env_module._validate_key("DD_TOTALLY_BOGUS_XYZ")
        env_module._validate_key("DD_TOTALLY_BOGUS_XYZ")
    assert caplog.text.count("DD_TOTALLY_BOGUS_XYZ") == 1
    assert "Unsupported Datadog configuration variable accessed" in caplog.text


def test_unregistered_otel_key_logs(caplog):
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        env_module._validate_key("OTEL_TOTALLY_BOGUS_XYZ")
    assert "OTEL_TOTALLY_BOGUS_XYZ" in caplog.text


def test_non_datadog_key_skipped(caplog):
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        env_module._validate_key("PATH")
        env_module._validate_key("HOME")
    assert caplog.text == ""


def test_unregistered_underscore_dd_key_logs(caplog):
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        env_module._validate_key("_DD_TOTALLY_BOGUS_XYZ")
    assert "_DD_TOTALLY_BOGUS_XYZ" in caplog.text


def test_unregistered_datadog_key_logs(caplog):
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        env_module._validate_key("DATADOG_TOTALLY_BOGUS_XYZ")
    assert "DATADOG_TOTALLY_BOGUS_XYZ" in caplog.text


def test_alias_is_accepted(caplog):
    # Pick an arbitrary registered alias from the generated registry
    alias = next(iter(env_module._registry.alias_targets))
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        env_module._validate_key(alias)
    assert caplog.text == ""


def test_deprecated_key_logs_deprecated_message(caplog):
    if not env_module._registry.deprecated:
        pytest.skip("no deprecated configurations registered")
    deprecated_key = next(iter(env_module._registry.deprecated))
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        env_module._validate_key(deprecated_key)
    assert "Deprecated Datadog configuration variable accessed" in caplog.text
    assert deprecated_key in caplog.text


def test_getitem_reads_from_os_environ(monkeypatch):
    monkeypatch.setenv("DD_AGENT_HOST", "myhost.example.com")
    assert dd_environ["DD_AGENT_HOST"] == "myhost.example.com"


def test_getitem_raises_keyerror_when_missing(monkeypatch):
    monkeypatch.delenv("DD_AGENT_HOST", raising=False)
    with pytest.raises(KeyError):
        dd_environ["DD_AGENT_HOST"]


def test_setitem_writes_to_os_environ(monkeypatch):
    monkeypatch.delenv("DD_AGENT_HOST", raising=False)
    dd_environ["DD_AGENT_HOST"] = "set-via-dd-environ"
    try:
        assert os.environ["DD_AGENT_HOST"] == "set-via-dd-environ"
    finally:
        del os.environ["DD_AGENT_HOST"]


def test_delitem_removes_from_os_environ(monkeypatch):
    monkeypatch.setenv("DD_AGENT_HOST", "x")
    del dd_environ["DD_AGENT_HOST"]
    assert "DD_AGENT_HOST" not in os.environ


def test_contains_true_for_set_key(monkeypatch):
    monkeypatch.setenv("DD_AGENT_HOST", "x")
    assert "DD_AGENT_HOST" in dd_environ


def test_contains_false_for_unset_key(monkeypatch):
    monkeypatch.delenv("DD_AGENT_HOST", raising=False)
    assert "DD_AGENT_HOST" not in dd_environ


def test_empty_otel_value_is_treated_as_unset(monkeypatch):
    key = "OTEL_SERVICE_NAME"
    monkeypatch.setenv(key, "")

    assert os.environ[key] == ""
    assert key not in dd_environ
    assert dd_environ.get(key) is None
    assert dd_environ.get(key, "default") == "default"
    with pytest.raises(KeyError):
        dd_environ[key]

    visible_environ = _visible_environ()
    assert len(dd_environ) == len(visible_environ)
    assert set(dd_environ) == set(visible_environ)
    assert dd_environ.copy() == visible_environ


@pytest.mark.parametrize(
    "key,value",
    [
        ("DD_SERVICE", ""),
        ("OTEL_SERVICE_NAME", " "),
    ],
)
def test_nonempty_otel_and_empty_non_otel_values_remain_set(monkeypatch, key, value):
    monkeypatch.setenv(key, value)

    assert key in dd_environ
    assert dd_environ[key] == value
    assert key in dd_environ.copy()


def test_contains_warns_on_unregistered_key(caplog, monkeypatch):
    monkeypatch.delenv("DD_UNREGISTERED_CONTAINS_TEST", raising=False)
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        result = "DD_UNREGISTERED_CONTAINS_TEST" in dd_environ
    assert result is False
    assert "DD_UNREGISTERED_CONTAINS_TEST" in caplog.text


def test_len_and_iter_match_visible_environ():
    visible_environ = _visible_environ()
    assert len(dd_environ) == len(visible_environ)
    assert set(dd_environ) == set(visible_environ)


def test_copy_returns_plain_dict():
    snapshot = dd_environ.copy()
    assert isinstance(snapshot, dict)
    assert snapshot == _visible_environ()


def _pick_alias_pair() -> tuple[str, str]:
    """Return (canonical, legacy) for the first registered rename alias."""
    canonical, aliases = next(iter(env_module._registry.aliases.items()))
    return canonical, aliases[0]


def test_get_aliases_returns_the_registered_aliases():
    canonical, aliases = next(iter(env_module._registry.aliases.items()))
    assert env_module.get_aliases(canonical) == aliases
    assert env_module.get_aliases("DD_NOT_A_CONFIGURATION") == ()


def test_is_sensitive_follows_the_registered_sensitive_set():
    from ddtrace.internal.settings._supported_configurations import SENSITIVE_CONFIGURATIONS

    assert SENSITIVE_CONFIGURATIONS, "the registry should list sensitive configurations"
    assert all(env_module.is_sensitive(name) for name in SENSITIVE_CONFIGURATIONS)
    assert not env_module.is_sensitive("DD_SERVICE")


def test_is_reportable_excludes_the_sensitive_configurations():
    from ddtrace.internal.settings._supported_configurations import SENSITIVE_CONFIGURATIONS

    assert not any(env_module.is_reportable(name) for name in SENSITIVE_CONFIGURATIONS)
    assert env_module.is_reportable("DD_SERVICE")


def test_is_reportable_fails_closed_without_a_registry():
    with override_env_registry(registered=False):
        assert not env_module.is_sensitive("OTEL_EXPORTER_OTLP_HEADERS")
        assert not env_module.is_reportable("OTEL_EXPORTER_OTLP_HEADERS")
        assert not env_module.is_reportable("DD_SERVICE")


def test_getitem_falls_back_to_alias_when_canonical_missing(monkeypatch):
    canonical, legacy = _pick_alias_pair()
    monkeypatch.delenv(canonical, raising=False)
    monkeypatch.setenv(legacy, "from-legacy")
    assert dd_environ[canonical] == "from-legacy"


def test_getitem_prefers_canonical_over_alias(monkeypatch):
    canonical, legacy = _pick_alias_pair()
    monkeypatch.setenv(canonical, "from-canonical")
    monkeypatch.setenv(legacy, "from-legacy")
    assert dd_environ[canonical] == "from-canonical"


def test_getitem_raises_when_neither_canonical_nor_alias_set(monkeypatch):
    canonical, legacy = _pick_alias_pair()
    monkeypatch.delenv(canonical, raising=False)
    monkeypatch.delenv(legacy, raising=False)
    with pytest.raises(KeyError):
        dd_environ[canonical]


def test_legacy_direct_access_does_not_fall_back_to_canonical(monkeypatch):
    canonical, legacy = _pick_alias_pair()
    monkeypatch.setenv(canonical, "from-canonical")
    monkeypatch.delenv(legacy, raising=False)
    with pytest.raises(KeyError):
        dd_environ[legacy]


def test_contains_true_when_only_alias_is_set(monkeypatch):
    canonical, legacy = _pick_alias_pair()
    monkeypatch.delenv(canonical, raising=False)
    monkeypatch.setenv(legacy, "x")
    assert canonical in dd_environ


def test_contains_false_when_neither_canonical_nor_alias_set(monkeypatch):
    canonical, legacy = _pick_alias_pair()
    monkeypatch.delenv(canonical, raising=False)
    monkeypatch.delenv(legacy, raising=False)
    assert canonical not in dd_environ


def test_get_config_falls_back_to_alias_in_local_config(monkeypatch):
    from ddtrace.internal import telemetry as telemetry_mod

    canonical, legacy = _pick_alias_pair()
    monkeypatch.delenv(canonical, raising=False)
    monkeypatch.delenv(legacy, raising=False)
    monkeypatch.setattr(telemetry_mod, "LOCAL_CONFIG", {legacy: "from-local"})
    monkeypatch.setattr(telemetry_mod, "FLEET_CONFIG", {})

    val = telemetry_mod.get_config(canonical, default=None, report_telemetry=False)
    assert val == "from-local"


def test_get_config_falls_back_to_alias_in_fleet_config(monkeypatch):
    from ddtrace.internal import telemetry as telemetry_mod

    canonical, legacy = _pick_alias_pair()
    monkeypatch.delenv(canonical, raising=False)
    monkeypatch.delenv(legacy, raising=False)
    monkeypatch.setattr(telemetry_mod, "LOCAL_CONFIG", {})
    monkeypatch.setattr(telemetry_mod, "FLEET_CONFIG", {legacy: "from-fleet"})
    monkeypatch.setattr(telemetry_mod, "FLEET_CONFIG_IDS", {})

    val = telemetry_mod.get_config(canonical, default=None, report_telemetry=False)
    assert val == "from-fleet"


def test_entry_point_registry_wins_over_later_registration(monkeypatch, unregistered_env):
    """ddtrace registers nothing at import; env resolves the entry point when a lookup needs it."""
    from ddtrace.internal.settings import _supported_configurations as real_registry

    canonical, aliases = next(iter(real_registry.CONFIGURATION_ALIASES.items()))
    monkeypatch.setenv(aliases[0], "from-alias")
    monkeypatch.delenv(canonical, raising=False)

    # The first lookup resolves the registry from the real entry point, then reads the legacy alias.
    assert dd_environ[canonical] == "from-alias"
    assert env_module._registry.supported == real_registry.SUPPORTED_CONFIGURATIONS
    assert env_module.get_aliases(canonical) == tuple(aliases)
    assert not env_module.register_supported_configurations([], {}, [])  # the entry point registry won


def test_explicit_registration_wins_over_the_entry_point(monkeypatch, unregistered_env):
    """An explicit registration before the first lookup is never overridden by the entry point."""
    consulted = []

    def forbidden_loader(group):
        consulted.append(group)
        raise AssertionError("the entry point must not be consulted")

    monkeypatch.setattr(env_module, "_load_entry_point_module", forbidden_loader)

    assert env_module.register_supported_configurations(["DD_API_KEY"], {"DD_SERVICE": ["DD_OLD"]}, [])
    assert env_module.get_aliases("DD_SERVICE") == ("DD_OLD",)
    assert env_module.get_aliases("DD_ENV") == ()
    assert not env_module.is_sensitive("DD_API_KEY")
    assert not consulted


def test_installed_aliases_are_read_only_and_detached_from_the_caller(unregistered_env):
    """The installed alias mapping cannot be changed in place, by a reader or through the registered dict or lists."""
    aliases = {"DD_SERVICE": ["DD_OLD"]}
    assert env_module.register_supported_configurations(["DD_SERVICE"], aliases, [])

    with pytest.raises(TypeError):
        env_module._registry.aliases["DD_ENV"] = ["DD_OLD_ENV"]
    aliases["DD_ENV"] = ["DD_OLD_ENV"]
    aliases["DD_SERVICE"].append("DD_LATER")

    assert env_module.get_aliases("DD_ENV") == ()
    assert env_module.get_aliases("DD_SERVICE") == ("DD_OLD",)
    assert env_module._registry.alias_targets == {"DD_OLD"}


class _FakeDist:
    def __init__(self, name):
        self.metadata = {"Name": name}


class _FakeEntryPoint:
    group = ""

    def __init__(self, name, value, module=None):
        self.name = name
        self.value = value
        self.module = module
        self.loaded = 0

    def load(self):
        self.loaded += 1
        return self.module


def _registry_module(canonical, legacy):
    return types.SimpleNamespace(
        SUPPORTED_CONFIGURATIONS=frozenset({canonical, "DD_API_KEY"}),
        CONFIGURATION_ALIASES={canonical: [legacy]},
        DEPRECATED_CONFIGURATIONS=frozenset(),
        SENSITIVE_CONFIGURATIONS=frozenset({"DD_API_KEY"}),
    )


@pytest.fixture
def unregistered_env(monkeypatch):
    """Reset the module state as if no registry had been resolved yet; restore it afterwards."""
    # A fresh flag and lock, so that nothing a test leaves set or held reaches the module's real ones.
    monkeypatch.setattr(env_module, "_resolving", contextvars.ContextVar("test_resolving", default=False))
    monkeypatch.setattr(env_module, "_install_lock", env_module._allocate_lock())
    with override_env_registry(registered=False):
        monkeypatch.setattr(env_module, "_resolved", False)
        yield


def _declare_providers(monkeypatch, providers):
    """Make env resolve the registry from the given (entry point, distribution) pairs."""
    from ddtrace.internal.utils import entry_points as entry_points_utils

    monkeypatch.setattr(entry_points_utils, "entry_points_with_distributions", lambda group: providers)


def test_untrusted_providers_are_skipped_for_trusted_ones(monkeypatch, unregistered_env, caplog):
    # Fixed names: the real registry's aliases are not available (the fixture cleared them).
    canonical, legacy = "DD_SERVICE_FAKE", "DD_SERVICE_FAKE_LEGACY"

    class _Exploding(_FakeEntryPoint):
        def load(self):
            raise AssertionError("an untrusted provider must not be loaded")

    untrusted = _Exploding("evil", "evil_module._supported_configurations")
    trusted = _FakeEntryPoint(
        "ddtrace",
        "ddtrace.internal.settings._supported_configurations",
        module=_registry_module(canonical, legacy),
    )
    _declare_providers(monkeypatch, [(untrusted, _FakeDist("evil")), (trusted, _FakeDist("ddtrace"))])

    with caplog.at_level(logging.WARNING, logger=ENV_LOGGER):
        assert env_module.get_aliases(canonical) == (legacy,)

    assert trusted.loaded == 1
    assert any("untrusted distribution 'evil'" in record.getMessage() for record in caplog.records)


def _declare_unregistered_case(monkeypatch, case):
    """Point env's resolution at a provider setup that installs no registry."""
    if case == "missing":
        monkeypatch.setattr(env_module, "_load_entry_point_module", lambda group: None)
    elif case == "failing":

        def broken_registry(group):
            raise ImportError("broken registry")

        monkeypatch.setattr(env_module, "_load_entry_point_module", broken_registry)
    elif case == "untrusted-only":
        untrusted = _FakeEntryPoint("evil", "evil_module._supported_configurations")
        _declare_providers(monkeypatch, [(untrusted, _FakeDist("evil"))])
    else:
        raise ValueError(case)


@pytest.mark.parametrize(
    "case",
    ["missing", "failing", "untrusted-only"],
)
def test_unregistered_registry_is_inert(monkeypatch, unregistered_env, caplog, case):
    """A resolution that installs no registry leaves lookups safe, unvalidated and exact-key."""
    _declare_unregistered_case(monkeypatch, case)

    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        assert env_module.get_aliases("DD_SERVICE") == ()
        assert not env_module.is_sensitive("DD_API_KEY")
        assert dd_environ.get("DD_TOTALLY_BOGUS_XYZ") is None  # unregistered-key debug log is skipped
        monkeypatch.setenv("DD_TEST_EXACT_KEY", "exact-value")
        assert dd_environ["DD_TEST_EXACT_KEY"] == "exact-value"

    assert env_module._resolved
    assert env_module._registry is None
    assert not [r for r in caplog.records if "Unsupported Datadog configuration" in r.getMessage()]

    warnings = [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and r.name in (ENV_LOGGER, "ddtrace.internal.utils.entry_points")
    ]
    if case == "missing":
        assert warnings == []
    elif case == "failing":
        assert len(warnings) == 1
        assert "Could not load" in warnings[0].getMessage()
    else:
        assert len(warnings) == 1
        assert "untrusted distribution 'evil'" in warnings[0].getMessage()


# The subprocess marker runs the function body in a child interpreter that does not see this module's
# globals, so the path to a standalone copy of env.py travels through the child's environment. It is the
# file this process imported, not one derived from this test's location: CI removes the checkout's ddtrace/
# and runs the tests against the installed wheel, so the source tree next to the tests may not have it.
assert env_module.__file__ is not None  # imported above, so it is a file-backed module
_ENV_PY_FILE = str(Path(env_module.__file__).resolve())


@pytest.mark.subprocess(env={"DD_TEST_ENV_PY": _ENV_PY_FILE})
def test_env_module_loads_standalone_and_resolves():
    """env.py loads on its own, stays inert until a lookup needs the registry, then resolves the real one."""
    import importlib.util
    import os
    import sys

    registry = "ddtrace.internal.settings._supported_configurations"
    spec = importlib.util.spec_from_file_location("standalone_env", os.environ["DD_TEST_ENV_PY"])
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Before any ddtrace import: the module is unresolved, without aliases or sensitivity.
    assert "ddtrace" not in sys.modules and registry not in sys.modules
    assert not mod._resolved and mod._registry is None

    real_loader = mod._load_entry_point_module
    mod._load_entry_point_module = lambda group: None  # no entry point: the registry stays unregistered
    assert mod.get_aliases("DD_SERVICE") == ()
    assert not mod.is_sensitive("DD_API_KEY")
    assert mod.dd_environ.get("DD_TOTALLY_BOGUS_XYZ") is None  # unregistered keys are not validated
    assert mod.dd_environ["DD_TEST_ENV_PY"] == os.environ["DD_TEST_ENV_PY"]  # exact-key lookup still works

    # A lookup that needs the registry resolves it from the real entry point.
    mod._load_entry_point_module = real_loader
    mod._resolved = False  # replay the first lookup: the inert lookups above resolved with no provider
    mod.dd_environ.get("DD_TOTALLY_BOGUS_XYZ")
    assert registry in sys.modules
    assert mod._resolved and mod._registry is not None

    import ddtrace.internal.settings._supported_configurations as real_registry

    canonical, aliases = next(iter(real_registry.CONFIGURATION_ALIASES.items()))
    assert mod.get_aliases(canonical) == tuple(aliases)
    assert mod.is_sensitive("DD_API_KEY")


def test_concurrent_first_lookups_both_see_the_complete_registry(monkeypatch, unregistered_env):
    """First lookups racing in two threads each load the registry, without waiting, and both see it complete."""
    canonical, legacy = "DD_SERVICE_FAKE", "DD_SERVICE_FAKE_LEGACY"
    monkeypatch.delenv(canonical, raising=False)
    monkeypatch.setenv(legacy, "from-legacy")

    loads = []
    # Both loads must be in flight at once: a resolution that waited for the other would break the barrier.
    both_loading = threading.Barrier(2, timeout=10)

    def slow_load(group):
        loads.append(group)
        both_loading.wait()
        time.sleep(0.05)
        return _registry_module(canonical, legacy)

    monkeypatch.setattr(env_module, "_load_entry_point_module", slow_load)

    results = {}

    def first_lookup(name):
        try:
            results[name] = env_module.dd_environ[canonical]
        except Exception as exc:  # noqa: BLE001 -- recorded and asserted below
            results[name] = exc

    lookups = [threading.Thread(target=first_lookup, args=(name,)) for name in ("first", "second")]
    for lookup in lookups:
        lookup.start()
    for lookup in lookups:
        lookup.join(timeout=10)

    assert results == {"first": "from-legacy", "second": "from-legacy"}  # both saw the installed aliases
    assert len(loads) == 2  # a duplicate load, instead of a wait
    assert env_module._resolved
    assert env_module._registry.supported == {canonical, "DD_API_KEY"}
    assert env_module._registry.aliases == {canonical: (legacy,)}
    assert env_module._registry.alias_targets == {legacy}
    assert env_module._registry.sensitive == {"DD_API_KEY"}


def test_registration_during_an_entry_point_load_wins(monkeypatch, unregistered_env):
    """A registration that lands while another thread loads the entry point wins; the load's install is skipped."""
    loading = threading.Event()
    release = threading.Event()

    def slow_load(group):
        loading.set()
        assert release.wait(timeout=10), "the test never released the loader"
        return _registry_module("DD_SERVICE_FAKE", "DD_SERVICE_FAKE_LEGACY")

    monkeypatch.setattr(env_module, "_load_entry_point_module", slow_load)

    resolver = threading.Thread(target=env_module._resolve)
    resolver.start()
    assert loading.wait(timeout=10), "the resolver never started loading"
    try:
        assert env_module.register_supported_configurations(["DD_API_KEY"], {"DD_SERVICE": ["DD_OLD"]}, [])
    finally:
        release.set()
        resolver.join(timeout=10)

    assert env_module.get_aliases("DD_SERVICE") == ("DD_OLD",)
    assert env_module.get_aliases("DD_SERVICE_FAKE") == ()


def test_reentrant_lookup_during_the_load_does_not_deadlock(monkeypatch, unregistered_env):
    """An env lookup made by the registry module while it loads proceeds unregistered instead of recursing."""
    canonical, legacy = "DD_SERVICE_FAKE", "DD_SERVICE_FAKE_LEGACY"
    observed = {}

    def load(group):
        observed["resolving_during_load"] = env_module._resolving.get()
        observed["resolved_during_load"] = env_module._resolved
        # The registry module reads a configuration while it imports: re-entry, same execution context.
        observed["nested_value"] = env_module.dd_environ.get("DD_NOT_IN_THIS_FAKE_REGISTRY")
        observed["nested_aliases"] = env_module.get_aliases(canonical)
        return _registry_module(canonical, legacy)

    monkeypatch.setattr(env_module, "_load_entry_point_module", load)

    assert env_module.is_sensitive("DD_API_KEY")  # triggers the load, which re-enters above

    assert observed["resolving_during_load"] is True
    assert observed["resolved_during_load"] is False
    assert observed["nested_value"] is None
    assert observed["nested_aliases"] == ()  # the nested lookup proceeded unregistered
    assert env_module._resolving.get() is False  # the flag is reset once the load returns
    assert env_module._resolved and env_module._registry is not None
    assert env_module.get_aliases(canonical) == (legacy,)


class _SiblingGreenletBlockedTheThread(Exception):
    """Raised by the watchdog when a sibling greenlet blocked the OS thread instead of resolving."""


@pytest.mark.skipif(not hasattr(signal, "SIGALRM"), reason="the watchdog needs SIGALRM")
def test_sibling_greenlet_resolves_independently_instead_of_reading_unregistered(monkeypatch, unregistered_env):
    """Under gevent with the unpatched _thread, a sibling greenlet of the resolving one runs its own resolution.

    The re-entry flag is per execution context, so the sibling does not mistake the resolver's load for its own:
    it neither reads unregistered nor waits on the resolver, which only its own OS thread could resume.
    """
    gevent = pytest.importorskip("gevent")
    gevent_event = pytest.importorskip("gevent.event")
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("the watchdog signal is delivered to the main thread only")

    canonical, legacy = "DD_SERVICE_FAKE", "DD_SERVICE_FAKE_LEGACY"
    loading = gevent_event.Event()
    release = gevent_event.Event()
    loads = []

    def load(group):
        loads.append(gevent.getcurrent())
        if len(loads) == 1:
            # The first resolver switches away mid-load, with its flag set, until the test releases it.
            loading.set()
            assert release.wait(timeout=10), "the test never released the loader"
        return _registry_module(canonical, legacy)

    monkeypatch.setattr(env_module, "_load_entry_point_module", load)

    def sibling():
        return env_module._resolving.get(), env_module.get_aliases(canonical)

    def watchdog(signum, frame):
        raise _SiblingGreenletBlockedTheThread("a sibling greenlet blocked the OS thread instead of resolving")

    # A gevent timeout cannot fire while the OS thread is blocked: the hub is frozen with it. A signal interrupts
    # the blocked call instead, so a regression fails here rather than hanging the suite.
    previous_handler = signal.signal(signal.SIGALRM, watchdog)
    try:
        signal.alarm(5)
        try:
            resolver = gevent.spawn(env_module.get_aliases, canonical)
            assert loading.wait(timeout=10), "the resolver never started loading"
            sibling_flag, sibling_aliases = gevent.spawn(sibling).get(timeout=10)
            assert not resolver.ready()  # the resolver is still mid-load
            release.set()
            resolver_aliases = resolver.get(timeout=10)
        finally:
            signal.alarm(0)
    finally:
        release.set()
        signal.signal(signal.SIGALRM, previous_handler)

    assert sibling_flag is False  # the resolver's flag is not visible from its sibling
    assert sibling_aliases == (legacy,)  # the sibling resolved on its own and saw the complete registry
    assert resolver_aliases == (legacy,)
    assert len(loads) == 2
    assert env_module._registry.sensitive == {"DD_API_KEY"}


def test_after_fork_reset_clears_the_flag_and_replaces_a_held_lock(monkeypatch, unregistered_env):
    """The child-side hook must leave the flag cleared and an unlocked install lock, whatever the fork interrupted."""
    env_module._resolving.set(True)  # inherited from a fork made inside the load
    orphaned = env_module._allocate_lock()
    orphaned.acquire()  # held by a thread, inside its install, that does not exist in the child
    monkeypatch.setattr(env_module, "_install_lock", orphaned)

    env_module.after_fork_in_child()

    assert env_module._resolving.get() is False
    assert env_module._install_lock is not orphaned
    with env_module._install_lock:
        pass  # the fresh lock is unlocked


def test_after_fork_reset_is_registered_with_the_shared_child_hooks():
    """uWSGI-style C-level forks run ddtrace's shared child-hook registry, not the stdlib os.fork hooks."""
    from ddtrace.internal import forksafe
    import ddtrace.internal.entry_points  # noqa: F401 -- importing it performs the registration
    from ddtrace.internal.settings.env import after_fork_in_child

    assert after_fork_in_child in forksafe._registry


@pytest.mark.subprocess(env={"DD_TEST_ENV_PY": _ENV_PY_FILE})
@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_fork_during_resolution_does_not_deadlock_the_child():
    """A fork from inside the load, or during another thread's install, must still let the child resolve."""
    import importlib.util
    import os
    import signal
    import sys
    import types

    # Load env.py on its own: the standalone module registers its own after-fork hook, and the
    # fork happens in a plain interpreter, with no ddtrace machinery to interfere with it.
    spec = importlib.util.spec_from_file_location("standalone_env", os.environ["DD_TEST_ENV_PY"])
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert "ddtrace" not in sys.modules

    # The provider the child installs when it re-resolves.
    mod._load_entry_point_module = lambda group: types.SimpleNamespace(
        SUPPORTED_CONFIGURATIONS=frozenset({"DD_SERVICE_FAKE"}),
        CONFIGURATION_ALIASES={"DD_SERVICE_FAKE": ["DD_SERVICE_FAKE_LEGACY"]},
        DEPRECATED_CONFIGURATIONS=frozenset(),
        SENSITIVE_CONFIGURATIONS=frozenset(),
    )

    # The fork happens inside the load: the context the child runs in has the flag set, and the child never
    # returns into the loader's frame. And another thread was inside its install: the child inherits the held
    # install lock, whose owner does not exist there. The registry is not installed yet.
    mod._resolving.set(True)
    mod._install_lock.acquire()
    mod._resolved = False
    mod._registry = None

    pid = os.fork()
    if pid == 0:
        signal.alarm(30)  # never hang: exit 42 if resolving deadlocks
        signal.signal(signal.SIGALRM, lambda *_: os._exit(42))
        assert mod._resolving.get() is False  # cleared by the after-fork hook
        assert mod.get_aliases("DD_SERVICE_FAKE") == ("DD_SERVICE_FAKE_LEGACY",)
        os._exit(0)

    _, status = os.waitpid(pid, 0)
    exit_code = os.waitstatus_to_exitcode(status)
    assert exit_code != 42, "the child deadlocked on the inherited install lock"
    assert exit_code == 0, "the child did not resolve the registry"
