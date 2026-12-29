"""Unit tests for proxy runtime state, introspection, identity, and copy/pickle support."""

import abc
import copy
import inspect
import operator
import pickle
import threading
import warnings
from collections.abc import Callable, Mapping
from enum import Enum
from typing import Any, cast

import pytest

from deprecate import DeprecationProxy, TargetMode, deprecated
from deprecate import proxy as proxy_package
from deprecate.proxy import deprecated_class, deprecated_instance
from deprecate.proxy.core import (
    _BindingDeprecatedProxy,
    _DeprecatedProxy,
    _ProxySpec,
    _reconstruct_proxy,
    _restore_pep702_marker,
)
from tests._helpers import _captured_warnings
from tests.collections.api_current.core import (
    ColorEnum,
    DoclessTarget,
    HostileSignatureCallable,
    NewCls,
    Pep702ProxyTarget,
    Pep702StaticTarget,
    RaisingEqualityData,
    base_sum_kwargs,
)
from tests.collections.api_current.forwarding import SubclassableBase
from tests.collections.api_deprecated.core import (
    _DEPRS_CASE_STD_ARGS,
    DeprecatedColorEnum,
    ast_breadcrumb_source_dict,
    depr_ast_breadcrumb_dict,
)
from tests.collections.api_deprecated.forwarding import pep702_proxy_stacked
from tests.collections.api_deprecated.regressions import (
    depr_docless_class,
    depr_documented_class,
    make_deprecated_hostile_signature_instance,
    make_deprecated_instance_over_marked_object,
    make_deprecated_instance_skip_if_true_read_only,
)
from tests.collections.misconfigured import make_stacked_legacy_proxy
from tests.collections.pep702 import StackedAlias
from tests.unittests.proxy._helpers import _ast_class_proxy, _P8Source, _P8Target


class TestProxyInit:
    """Construction of a proxy over unusual inputs."""

    def test_stacking_reads_legacy_proxy_metadata_through_accessor(self) -> None:
        """Stack a current class proxy over metadata created with the legacy layout.

        Rolling upgrades may expose a pre-v0.13 proxy as the input to a current ``deprecated_class`` call. The new
        proxy must preserve its declared name without dereferencing an attribute the inner proxy does not have.
        """
        proxy = make_stacked_legacy_proxy()

        meta = object.__getattribute__(proxy, "__deprecation_config__")
        assert meta.name == "LegacyClass"
        assert meta.args_mapping is None

    @pytest.mark.parametrize(
        "build_alias",
        [
            pytest.param(
                lambda: deprecated_instance(
                    HostileSignatureCallable(), args_mapping={"old_flag": "flag"}, **_DEPRS_CASE_STD_ARGS
                ),
                id="instance-source",
            ),
            pytest.param(
                lambda: deprecated_class(
                    target=HostileSignatureCallable(), args_mapping={"old_flag": "flag"}, **_DEPRS_CASE_STD_ARGS
                )(NewCls),
                id="class-target",
            ),
        ],
    )
    def test_raising_call_signature_leaves_split_data_empty(self, build_alias: Callable[[], Any]) -> None:
        """A mapped callable whose ``__signature__`` raises ``RuntimeError`` still wraps, with no positional-only data.

        An ``args_mapping`` makes the proxy read the signature of the object it calls, to forward renamed values onto
        positional-only parameters. A mock or lazily built extension object can expose a ``__signature__`` that raises
        something other than ``TypeError``/``ValueError``; building the alias must not fail at import time because of
        it, whether the callable is the wrapped object or the replacement of a deprecated class. The read falls back to
        empty facts, so no positional-only split is recorded and the configuration stays valid.

        """
        meta = object.__getattribute__(build_alias(), "__deprecation_config__")
        assert (meta.target_positional_only, meta.args_mapping_positional_only, meta.misconfigured) == (
            frozenset(),
            (),
            False,
        )


class TestProxyReadOnly:
    """Read-only mode enforcement."""

    @pytest.mark.parametrize(
        "operation",
        [
            pytest.param(lambda p: p.__setitem__("k", 2), id="setitem"),
            pytest.param(lambda p: p.__delitem__("k"), id="delitem"),
            pytest.param(lambda p: setattr(p, "some_attr", "value"), id="setattr"),
            pytest.param(lambda p: delattr(p, "some_attr"), id="delattr"),
        ],
    )
    def test_mutation_raises_when_read_only(self, operation: Callable) -> None:
        """All write operations raise AttributeError in read_only mode."""
        proxy = _DeprecatedProxy(
            obj={"k": 1},
            spec=_ProxySpec(name="d", **_DEPRS_CASE_STD_ARGS, read_only=True, stream=None),
        )
        with pytest.raises(AttributeError, match="read-only"):
            operation(proxy)

    @pytest.mark.parametrize(
        ("make_obj", "method", "args"),
        [
            pytest.param(lambda: [3, 1, 2], "append", (4,), id="list-append"),
            pytest.param(lambda: [3, 1, 2], "sort", (), id="list-sort"),
            pytest.param(lambda: [3, 1, 2], "reverse", (), id="list-reverse"),
            pytest.param(lambda: {"k": 1}, "popitem", (), id="dict-popitem"),
            pytest.param(lambda: {1, 2, 3}, "difference_update", ({1},), id="set-difference_update"),
            pytest.param(lambda: {1, 2, 3}, "intersection_update", ({1},), id="set-intersection_update"),
            pytest.param(
                lambda: {1, 2, 3}, "symmetric_difference_update", ({1},), id="set-symmetric_difference_update"
            ),
        ],
    )
    def test_builtin_mutator_raises_and_leaves_object_unchanged(
        self, make_obj: Callable, method: str, args: tuple
    ) -> None:
        """A built-in collection mutator is blocked in read_only mode and the wrapped object stays as it was.

        A user freezes a module-level list, dict or set with ``deprecated_instance(..., read_only=True)``.  Every
        standard in-place mutator must raise through the alias, including ``sort``, ``reverse``, ``popitem`` and the
        set ``*_update`` methods, which would otherwise rearrange or shrink the object without a word.

        """
        obj = make_obj()
        before = make_obj()
        proxy = _DeprecatedProxy(
            obj=obj,
            spec=_ProxySpec(name="d", **_DEPRS_CASE_STD_ARGS, read_only=True, stream=None),
        )
        with pytest.raises(AttributeError, match="read-only"):
            getattr(proxy, method)(*args)
        assert obj == before

    @pytest.mark.parametrize(
        ("write", "expected"),
        [
            pytest.param(lambda p: p.__setitem__("k", 99), {"k": 99, "m": 2}, id="setitem-forwards-to-source"),
            pytest.param(lambda p: p.__delitem__("k"), {"m": 2}, id="delitem-removes-from-source"),
        ],
    )
    def test_item_write_reaches_source_without_warning(self, write: Callable[[Any], None], expected: dict) -> None:
        """Item assignment and deletion on a writable proxy change the source object and never warn.

        Code that still updates a deprecated module-level dict writes new data rather than reading the old value, so
        the write must land in the object every other caller shares, and stay silent although a stream is set.

        """
        inner = {"k": 1, "m": 2}
        proxy = _DeprecatedProxy(obj=inner, spec=_ProxySpec(name="d", **_DEPRS_CASE_STD_ARGS))
        with _captured_warnings() as caught:
            write(proxy)
        assert inner == expected
        assert not caught

    def test_custom_mutator_bypasses_read_only_guard(self) -> None:
        """Custom method names not in the blocked set pass through ``read_only=True`` (known limitation).

        A user wraps a registry object with ``deprecated_instance(..., read_only=True)`` expecting it to be frozen.
        The guard blocks only well-known mutating operations, so a custom mutator such as ``register`` is not
        recognized: calling it through the proxy must not raise and must still change the wrapped object.  The test
        pins this documented limitation, so a change in behaviour is a conscious decision.

        """

        class RegistryWithCustomMutator:
            def __init__(self) -> None:
                self.items: list[str] = []

            def register(self, item: str) -> None:
                self.items.append(item)

        obj = RegistryWithCustomMutator()
        proxy = deprecated_instance(obj, **_DEPRS_CASE_STD_ARGS, read_only=True, stream=None)
        # `register` is not in the blocked set — it must NOT raise
        proxy.register("x")
        assert obj.items == ["x"]


class TestProxyGetActive:
    """Active object selection: source vs target."""

    def test_writes_mutate_target_when_set(self) -> None:
        """Write operations mutate the active target object when a target is configured."""
        source = {"k": 1}
        target = {"k": 2}
        proxy = _DeprecatedProxy(
            obj=source,
            spec=_ProxySpec(name="x", **_DEPRS_CASE_STD_ARGS, target=target, stream=None),
        )
        proxy["k"] = 9
        assert source["k"] == 1
        assert target["k"] == 9


class TestProxyNoWarnMethods:
    """Methods that delegate without emitting a warning."""

    @pytest.mark.parametrize(
        ("inner", "probe"),
        [
            pytest.param([1, 2, 3], repr, id="repr"),
            pytest.param({"a": 1}, str, id="str"),
            pytest.param([1, 2, 3], len, id="len"),
            pytest.param({"k": 1}, lambda obj: ("k" in obj, "z" in obj), id="contains"),
            pytest.param({"a": 1}, lambda obj: obj == {"a": 1}, id="eq"),
            pytest.param((1, 2, 3), hash, id="hash"),
        ],
    )
    def test_probe_matches_source_without_warning(self, inner: object, probe: Callable[[Any], Any]) -> None:
        """A cheap probe of the proxy answers as the wrapped object does and emits no warning.

        Debuggers, log lines, size and membership checks, comparisons and dict keys touch a deprecated object without
        using its data, so they must not spend the warning meant for real use. The default stream is set, so a
        warning would be captured.

        """
        proxy = _DeprecatedProxy(obj=inner, spec=_ProxySpec(name="x", **_DEPRS_CASE_STD_ARGS))
        with _captured_warnings() as caught:
            result = probe(proxy)
        assert result == probe(inner)
        assert not caught

    def test_bool_no_warn(self) -> None:
        """``__bool__`` delegates without warning."""
        proxy_t = _DeprecatedProxy(obj=[1], spec=_ProxySpec(name="x", **_DEPRS_CASE_STD_ARGS))
        proxy_f = _DeprecatedProxy(obj=[], spec=_ProxySpec(name="x", **_DEPRS_CASE_STD_ARGS))
        with _captured_warnings() as caught:
            assert bool(proxy_t)
            assert not bool(proxy_f)
        assert not caught

    @pytest.mark.parametrize(
        ("source", "target", "probe", "expected"),
        [
            pytest.param([1, 2, 3], [], bool, False, id="bool"),
            pytest.param([1], [1, 2, 3], len, 3, id="len"),
            pytest.param({"old": 1}, {"new": 2}, lambda p: ("new" in p, "old" in p), (True, False), id="contains"),
        ],
    )
    def test_probe_reads_target_when_set(
        self, source: object, target: object, probe: Callable[[Any], Any], expected: object
    ) -> None:
        """Truthiness, size and membership are answered by the replacement, not by the deprecated source.

        A deprecated collection redirected to a new one must be tested for emptiness, counted and searched as the new
        one, which is the object every data read serves.

        """
        proxy = _DeprecatedProxy(
            obj=source,
            spec=_ProxySpec(target=target, name="x", **_DEPRS_CASE_STD_ARGS, stream=None),
        )
        assert probe(proxy) == expected

    @pytest.mark.parametrize(
        ("other", "compare"),
        [
            pytest.param({"a": 1}, operator.eq, id="eq-proxy-vs-proxy"),
            pytest.param({"a": 2}, operator.ne, id="ne"),
        ],
    )
    def test_two_proxies_compare_by_wrapped_value(self, other: dict, compare: Callable[[Any, Any], bool]) -> None:
        """Two aliases compare by the objects they serve, whatever their names and versions.

        Code that keeps both a deprecated config and a newer alias of the same data sees equal values as equal and
        different values as unequal.

        """
        first = _DeprecatedProxy(obj={"a": 1}, spec=_ProxySpec(name="x", **_DEPRS_CASE_STD_ARGS))
        second = _DeprecatedProxy(obj=other, spec=_ProxySpec(name="y", deprecated_in="2.0", remove_in="3.0"))
        assert compare(first, second)


class TestProxyWarnMethods:
    """Methods that warn on access."""

    @pytest.mark.parametrize(
        ("obj", "use", "expected"),
        [
            pytest.param({"k": 99}, lambda p: p["k"], 99, id="getitem"),
            pytest.param({"k": 1}, lambda p: p.get("k"), 1, id="getattr"),
            pytest.param([10, 20, 30], list, [10, 20, 30], id="iter"),
            pytest.param(lambda x: x * 2, lambda p: p(5), 10, id="call"),
        ],
    )
    def test_data_use_warns_and_forwards(self, obj: object, use: Callable[[Any], Any], expected: object) -> None:
        """Item reads, attribute reads, iteration and calls warn and return what the wrapped object returns.

        These are the four ways old code takes data out of a deprecated dict, list or function, so each one must both
        reach the object and announce the deprecation.

        """
        proxy = _DeprecatedProxy(obj=obj, spec=_ProxySpec(name="x", **_DEPRS_CASE_STD_ARGS))
        with pytest.warns(FutureWarning, match=r"The `x` was deprecated since v1\.0"):
            result = use(proxy)
        assert result == expected

    def test_call_with_target_invokes_target(self) -> None:
        """__call__ with a target invokes the target, not the source."""
        source = lambda x: x  # noqa: E731
        target = lambda x: x * 3  # noqa: E731
        proxy = _DeprecatedProxy(
            obj=source,
            spec=_ProxySpec(name="fn", **_DEPRS_CASE_STD_ARGS, target=target, stream=None),
        )
        assert proxy(4) == 12


class TestHashOnUnhashableType:
    """``hash()`` behaviour for proxies wrapping unhashable objects."""

    def test_hash_raises_for_unhashable_source(self) -> None:
        """``hash(proxy)`` raises TypeError when the wrapped object is unhashable (e.g. dict).

        Propagates TypeError from the underlying hash() call with no additional context.

        """
        proxy = _DeprecatedProxy(
            obj={"k": 1},
            spec=_ProxySpec(name="d", **_DEPRS_CASE_STD_ARGS, stream=None),
        )
        with pytest.raises(TypeError):
            hash(proxy)


class TestTypeProtocol:
    """Tests for __instancecheck__ and __subclasscheck__ on _DeprecatedProxy."""

    @pytest.mark.parametrize(
        ("check", "expected"),
        [
            pytest.param(lambda new, old: isinstance(new(), old), True, id="isinstance-of-target"),
            pytest.param(lambda new, old: isinstance(42, old), False, id="isinstance-of-unrelated-type"),
            pytest.param(lambda new, old: issubclass(type("Sub", (new,), {}), old), True, id="issubclass-of-target"),
        ],
    )
    def test_type_check_answers_for_target(self, check: Callable[[type, Any], bool], expected: bool) -> None:
        """``isinstance`` and ``issubclass`` against the old class name answer as they would for the replacement.

        Code written before a rename keeps type-checking against the old name. Instances and subclasses of the new
        class must pass, and unrelated values must still be rejected.

        """

        class NewConfig:
            pass

        @deprecated_class(target=NewConfig, **_DEPRS_CASE_STD_ARGS, stream=None)
        class OldConfig:
            pass

        assert check(NewConfig, OldConfig) is expected

    @pytest.mark.parametrize(
        "check",
        [
            pytest.param(lambda cls, proxy: isinstance(cls(), proxy), id="isinstance"),
            pytest.param(lambda cls, proxy: issubclass(type("Sub", (cls,), {}), proxy), id="issubclass"),
        ],
    )
    def test_type_check_keeps_warning_budget(self, check: Callable[[type, Any], bool]) -> None:
        """``isinstance`` and ``issubclass`` are structural checks: no warning, and the budget is not spent.

        Code written before a class was deprecated keeps checking types against its old name. Such a check is not a
        use of the deprecated class, so it must stay silent and leave the single-warning budget (``num_warns=1``)
        untouched: the first real call of the proxy afterwards still emits the ``FutureWarning``.

        """

        class Target:
            pass

        proxy = _DeprecatedProxy(
            obj=Target,
            spec=_ProxySpec(name="old", deprecated_in="1.0", remove_in="2.0", num_warns=1),
        )

        with _captured_warnings() as caught:
            assert check(Target, proxy)

        assert not caught
        with pytest.warns(FutureWarning):
            proxy()  # warning budget remains untouched

    def test_issubclass_respects_metaclass_semantics(self) -> None:
        """Issubclass uses the target metaclass logic (including virtual subclasses).

        A library deprecates an abstract base class whose users registered classes as virtual subclasses through
        ``ABCMeta.register``.  Code that still asks ``issubclass(VirtualSubclass, OldAbstractBase)`` must get the
        answer the target's metaclass gives (``True``), as if the old name were the target itself, so the proxy does
        not break ABC-based type checks during migration.

        """

        class AbstractBase(metaclass=abc.ABCMeta):
            pass

        class VirtualSubclass:
            pass

        AbstractBase.register(VirtualSubclass)

        @deprecated_class(target=AbstractBase, **_DEPRS_CASE_STD_ARGS, stream=None)
        class OldAbstractBase:
            pass

        assert issubclass(VirtualSubclass, OldAbstractBase)

    @pytest.mark.parametrize(
        ("check", "error"),
        [
            pytest.param(lambda proxy: isinstance(42, proxy), "arg 2 must be a type", id="isinstance"),
            pytest.param(lambda proxy: issubclass(int, proxy), "arg 2 must be a class", id="issubclass"),
        ],
    )
    def test_instance_proxy_as_class_argument_raises_type_error(self, check: Callable, error: str) -> None:
        """``isinstance`` and ``issubclass`` against an instance proxy raise ``TypeError`` like the builtins.

        Using an *instance* proxy (one wrapping a value rather than a class) as the second argument is a misuse.
        Previously the proxy silently returned ``False``, hiding the mistake; it now raises the same ``TypeError``
        the builtin raises when arg 2 is not a type.

        """
        proxy = _DeprecatedProxy(
            obj={"key": "val"},
            spec=_ProxySpec(name="old_cfg", **_DEPRS_CASE_STD_ARGS),
        )
        with pytest.raises(TypeError, match=error):
            check(cast(Any, proxy))


class TestPEP702ProxyStackingRegression:
    """Stacking ``typing_extensions.deprecated`` outside ``deprecated_class`` does not break the proxy (B1b).

    PEP 702's ``typing_extensions.deprecated`` assigns ``arg.__deprecated__ = msg`` on the
    object it decorates.  For a ``_DeprecatedProxy`` instance, ``__setattr__`` stores that
    message on the proxy itself — never on the wrapped class — while pyDeprecate's
    configuration stays on ``__deprecation_config__`` untouched.  These tests guard both
    halves: the proxy keeps working, and the replacement class is never marked deprecated.

    """

    @pytest.mark.parametrize(
        ("probe", "expected"),
        [
            pytest.param(lambda instance: instance.value(), 42, id="instantiation-does-not-crash"),
            pytest.param(type, Pep702ProxyTarget, id="returns-target-instance"),
        ],
    )
    def test_pep702_proxy_stacked_builds_target(self, probe: Callable[[Any], Any], expected: object) -> None:
        """Calling a stacked PEP 702 + ``deprecated_class`` alias builds a working instance of the target class.

        A library stacks the static-checker decorator over its class alias; callers of the old name must still get
        an object of the class, with methods that dispatch.

        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            instance = pep702_proxy_stacked()
        assert probe(instance) == expected

    def test_pep702_proxy_stacked_emits_pep702_deprecation_warning(self) -> None:
        """Outer ``typing_extensions.deprecated`` emits its DeprecationWarning on call, and the inner proxy still warns.

        A library stacks the static-checker decorator over a ``deprecated_class`` alias.  One call must deliver both the
        PEP 702 ``DeprecationWarning`` and pyDeprecate's own ``FutureWarning``; neither layer may swallow the other.

        """
        with (
            pytest.warns(FutureWarning, match="`Pep702ProxyTarget` was deprecated since v0.8"),
            pytest.warns(DeprecationWarning, match="use `Pep702ProxyTarget`"),
        ):
            pep702_proxy_stacked()

    @pytest.mark.parametrize(
        "target_cls",
        [
            pytest.param(Pep702ProxyTarget, id="default-category"),
            pytest.param(Pep702StaticTarget, id="category-none"),
        ],
    )
    def test_replacement_class_stays_undeprecated(self, target_cls: type) -> None:
        """The PEP 702 marker written onto a stacked proxy never reaches the replacement class.

        A library stacks ``typing_extensions.deprecated`` over a ``deprecated_class`` alias so type checkers flag the
        old name. PEP 702 writes ``__deprecated__`` onto the object it decorates — the proxy. Forwarding that write to
        the wrapped class would mark the *replacement* deprecated for every tool that reads the attribute.

        """
        assert "__deprecated__" not in vars(target_cls)

    def test_stacked_alias_carries_pep702_message(self) -> None:
        """The proxy itself holds the PEP 702 message after stacking, as PEP 702 specifies for the decorated object.

        Runtime tools reading ``StackedAlias.__deprecated__`` must see the message the author gave the static-checker
        decorator, while pyDeprecate's own configuration stays reachable through ``get_deprecation_config``.

        """
        assert object.__getattribute__(StackedAlias, "__deprecated__") == "Use `Pep702StaticTarget` instead."

    def test_pep702_marker_write_ignores_read_only_and_skip_if(self) -> None:
        """Writing ``__deprecated__`` on a read-only, skipped proxy updates proxy metadata instead of raising.

        ``__deprecated__`` is metadata about the proxy, not state of the wrapped object: the read-only guard and the
        ``skip_if`` pass-through (which would forward the write to a plain ``list`` and raise) must not apply to it.

        """
        proxy = make_deprecated_instance_skip_if_true_read_only()
        proxy.__deprecated__ = "Use `new_list` instead."
        assert object.__getattribute__(proxy, "__deprecated__") == "Use `new_list` instead."

    def test_pep702_marker_delete_ignores_read_only_and_skip_if(self) -> None:
        """Deleting proxy metadata leaves the wrapped object unchanged under skip and read-only settings.

        A static checker decorator may remove its own marker during cleanup. The proxy must delete its local marker
        without forwarding the deletion to the read-only list it wraps.

        """
        proxy = make_deprecated_instance_skip_if_true_read_only()
        wrapped = proxy.__wrapped__
        before = list(wrapped)

        del proxy.__deprecated__

        assert "__deprecated__" not in vars(proxy)
        assert wrapped == before

    def test_deleted_marker_reads_as_missing(self) -> None:
        """After ``del proxy.__deprecated__`` the marker reads as missing, never as the wrapped object's own marker.

        A tool that removes the proxy's PEP 702 marker and then probes for it must see ``AttributeError`` — falling
        through to the wrapped object would report *its* marker as the proxy's, and a second ``del`` must fail the
        same way it does on any object whose attribute is already gone.

        """
        proxy = make_deprecated_instance_over_marked_object()
        del proxy.__deprecated__

        with pytest.raises(AttributeError):
            _ = proxy.__deprecated__
        with pytest.raises(AttributeError):
            del proxy.__deprecated__

    @pytest.mark.parametrize(
        "duplicate",
        [
            pytest.param(copy.copy, id="copy"),
            pytest.param(copy.deepcopy, id="deepcopy"),
            pytest.param(lambda obj: pickle.loads(pickle.dumps(obj)), id="pickle"),  # noqa: S301
        ],
    )
    def test_copy_keeps_user_set_marker(self, duplicate: Callable[[Any], Any]) -> None:
        """A PEP 702 message written onto the proxy survives copy, deepcopy, and a pickle round-trip.

        A library stacks a PEP 702 decorator over a deprecated alias, and later code copies or pickles that alias
        (config snapshots, multiprocessing). The duplicate must carry the message the author wrote, not a freshly
        rendered pyDeprecate message that silently replaces it.

        """
        proxy = make_deprecated_instance_over_marked_object()
        proxy.__deprecated__ = "Use `new_settings` instead."

        duplicated = duplicate(proxy)

        assert object.__getattribute__(duplicated, "__deprecated__") == "Use `new_settings` instead."

    @pytest.mark.parametrize(
        "duplicate",
        [
            pytest.param(copy.copy, id="copy"),
            pytest.param(copy.deepcopy, id="deepcopy"),
            pytest.param(lambda obj: pickle.loads(pickle.dumps(obj)), id="pickle"),  # noqa: S301
        ],
    )
    def test_copy_keeps_deleted_marker_deleted(self, duplicate: Callable[[Any], Any]) -> None:
        """A proxy whose PEP 702 marker was deleted stays marker-less after copy, deepcopy, and a pickle round-trip.

        A static-checker decorator removes its marker during cleanup, and later code copies or pickles the alias. The
        duplicate must not re-add a freshly rendered ``__deprecated__`` that the author deliberately removed, nor
        expose the wrapped object's own marker in its place.

        """
        proxy = make_deprecated_instance_over_marked_object()
        del proxy.__deprecated__

        duplicated = duplicate(proxy)

        assert "__deprecated__" not in vars(duplicated)
        with pytest.raises(AttributeError):
            _ = duplicated.__deprecated__

    def test_legacy_payload_renders_default_marker(self) -> None:
        """A pickle payload written before the marker was recorded rebuilds a proxy with the default message.

        Pickles stored by an older release carry only ``(cfg, dep, doc)``; loading one must still give a proxy whose
        ``__deprecated__`` is the rendered default message, not a missing attribute and not the wrapped object's own
        marker. The payload is built from the current ``__reduce_ex__`` result with the marker argument dropped.

        """
        proxy = make_deprecated_instance_over_marked_object()
        reconstructor, args = proxy.__reduce_ex__(2)[:2]

        rebuilt = reconstructor(*args[:3])

        marker = object.__getattribute__(rebuilt, "__deprecated__")
        assert marker == object.__getattribute__(proxy, "__deprecated__")
        assert marker != "wrapped object's own marker"


class TestProxyIntrospectionProbes:
    """Introspection probes must not warn spuriously or exhaust the warn budget.

    With the default ``num_warns=1`` the single warning a user ever sees must not be consumed by
    machinery — ``hasattr`` duck-typing probes, ``copy.deepcopy`` protocol probes, or doc tools
    reading dunders — otherwise the first *real* deprecated access is silent.
    """

    def test_hasattr_missing_does_not_warn(self) -> None:
        """A library duck-types the config object with ``hasattr`` for an absent attribute.

        The failed probe must stay silent: the attribute is resolved first and the warning fires
        only on successful access.
        """
        proxy = deprecated_instance({"k": 1}, name="cfg", **_DEPRS_CASE_STD_ARGS)
        with _captured_warnings() as caught:
            assert not hasattr(proxy, "missing_attr")
        assert not caught

    def test_missing_attribute_raises_without_burning_budget(self) -> None:
        """After a failed attribute lookup the first real access must still warn.

        The ``num_warns=1`` budget must survive the ``AttributeError`` path so the deprecation
        notice reaches actual user code.
        """
        proxy = deprecated_instance({"k": 1}, name="cfg", deprecated_in="1.0", remove_in="2.0", num_warns=1)
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            with pytest.raises(AttributeError):
                _ = proxy.missing_attr
        with pytest.warns(FutureWarning, match=r"The `cfg` was deprecated since v1\.0"):
            _ = proxy.get

    def test_dunder_access_does_not_warn(self) -> None:
        """A doc tool reads ``__mro__`` on a deprecated class alias (sphinx-style introspection).

        Dunder reads are machinery, never a user migrating code — they must neither warn nor
        consume the budget, mirroring the ``__instancecheck__`` "structural check" rationale.
        """
        with _captured_warnings() as caught:
            _ = DeprecatedColorEnum.__mro__
        assert not caught

    def test_deepcopy_does_not_consume_warn_budget(self) -> None:
        """``copy.deepcopy`` probes copy-protocol dunders before copying.

        Those probes must not consume the ``num_warns=1`` budget: the first real access on the
        original proxy after a deepcopy must still emit the warning.
        """
        proxy = deprecated_instance({"k": 1}, name="cfg", deprecated_in="1.0", remove_in="2.0", num_warns=1)
        with _captured_warnings() as caught:
            copy.deepcopy(proxy)
        assert not caught
        with pytest.warns(FutureWarning, match=r"The `cfg` was deprecated since v1\.0"):
            _ = proxy.get


class TestProxyClassProperty:
    """``__class__`` forwarding gives instance-side type transparency.

    Downstream code type-checks deprecated objects (json encoders, pydantic validators, plain
    defensive ``isinstance``); wrapping an object in a proxy must not change those checks during
    the migration window.
    """

    @pytest.mark.parametrize(
        "expected_type",
        [
            pytest.param(dict, id="wrapped_builtin_type"),
            pytest.param(Mapping, id="against_abc"),
        ],
    )
    def test_isinstance_of_wrapped_dict(self, expected_type: type) -> None:
        """Type checks on a deprecated config dict pass as they do on the dict itself.

        Consumer code calls ``isinstance(cfg, dict)`` on the deprecated config, or checks it against
        ``collections.abc.Mapping``.

        """
        proxy = deprecated_instance({"k": 1}, name="cfg", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert isinstance(proxy, expected_type)

    def test_isinstance_uses_target_when_set(self) -> None:
        """With a target configured, ``__class__`` reflects the active (target) object's type."""
        proxy = _DeprecatedProxy(
            obj=[1],
            spec=_ProxySpec(target={"a": 1}, name="x", **_DEPRS_CASE_STD_ARGS, stream=None),
        )
        assert isinstance(proxy, dict)
        assert not isinstance(proxy, list)

    def test_isinstance_walks_stacked_proxies(self) -> None:
        """A proxy stacked over another proxy resolves ``__class__`` to the innermost object."""
        inner = deprecated_instance({"k": 1}, name="inner", **_DEPRS_CASE_STD_ARGS, stream=None)
        outer = deprecated_instance(inner, name="outer", deprecated_in="1.1", remove_in="2.0", stream=None)
        assert isinstance(outer, dict)

    def test_class_proxy_keeps_reporting_proxy_class(self) -> None:
        """A deprecated class alias must not claim to be a ``type``.

        Class-dispatching decorators (e.g. PEP 702 ``typing_extensions.deprecated`` stacked over
        the proxy) branch on ``isinstance(arg, type)`` — forwarding the metaclass would make them
        patch the wrapped class in place instead of wrapping the proxy callable.  Class-side
        transparency is covered by ``__instancecheck__``/``__subclasscheck__`` instead.
        """
        assert DeprecatedColorEnum.__class__ is type(DeprecatedColorEnum)
        assert issubclass(type(DeprecatedColorEnum), _DeprecatedProxy)
        assert not isinstance(DeprecatedColorEnum, type)

    def test_type_still_reveals_proxy(self) -> None:
        """``type(proxy)`` keeps returning the proxy class for code that needs the truth.

        The class is the protocol subclass carrying the wrapped object's dunders; it keeps the ``_DeprecatedProxy``
        name, so error messages and reprs name the proxy as before.

        """
        proxy = deprecated_instance({"k": 1}, name="cfg", **_DEPRS_CASE_STD_ARGS, stream=None)
        assert (issubclass(type(proxy), _DeprecatedProxy), type(proxy).__name__) == (True, "_DeprecatedProxy")
        assert isinstance(proxy, _DeprecatedProxy)

    def test_isinstance_does_not_warn(self) -> None:
        """``isinstance(proxy, dict)`` is structural — no warning, budget untouched."""
        proxy = deprecated_instance({"k": 1}, name="cfg", deprecated_in="1.0", remove_in="2.0", num_warns=1)
        with _captured_warnings() as caught:
            isinstance(proxy, dict)
        assert not caught
        with pytest.warns(FutureWarning, match=r"The `cfg` was deprecated since v1\.0"):
            _ = proxy.get


class _CallCounter:
    """Callable replacement holding state: it counts the calls it has served."""

    def __init__(self) -> None:
        """Start with no calls served."""
        self.calls = 0

    def __call__(self) -> int:
        """Count this call and return the running total."""
        self.calls += 1
        return self.calls


class _CopyRefusingSettings:
    """Replacement object whose own ``__copy__`` refuses with an error other than ``TypeError``."""

    def __copy__(self) -> "_CopyRefusingSettings":
        """Refuse the copy the way a resource-holding object guarding its handle might."""
        raise RuntimeError("settings hold a live handle and cannot be copied")


class TestProxyCopyPickle:
    """``copy.copy`` / ``copy.deepcopy`` / pickle round-trips reconstruct the proxy.

    A library ships a deprecated module-level config dict wrapped in ``deprecated_instance``;
    downstream consumers routinely snapshot such configs with ``copy``/``deepcopy`` or ship them
    across process boundaries via pickle.  All three must return a working proxy (deprecation
    semantics preserved) instead of crashing with ``RecursionError``.
    """

    def test_copy_returns_proxy_wrapping_copied_object(self) -> None:
        """A consumer takes a shallow working copy of a deprecated config dict.

        The copy must be a proxy again (the deprecation travels with the object) and must wrap
        an independent shallow copy — mutating the copy must not touch the original config.
        """
        proxy = deprecated_instance({"threshold": 0.5}, name="cfg", **_DEPRS_CASE_STD_ARGS, stream=None)
        dup = copy.copy(proxy)
        assert type(dup) is type(proxy)
        assert dup["threshold"] == 0.5
        dup["threshold"] = 0.9
        assert proxy["threshold"] == 0.5

    def test_deepcopy_returns_proxy_with_independent_nested_state(self) -> None:
        """A consumer deep-copies a deprecated nested config before mutating it.

        ``deepcopy`` of the proxy must deep-copy the wrapped object so nested containers are
        fully independent of the original.
        """
        proxy = deprecated_instance({"limits": {"low": 1}}, name="cfg", **_DEPRS_CASE_STD_ARGS, stream=None)
        dup = copy.deepcopy(proxy)
        assert type(dup) is type(proxy)
        dup["limits"]["low"] = 99
        assert proxy["limits"]["low"] == 1

    def test_copy_keeps_callable_replacement_state_separate(self) -> None:
        """Calling a shallow copy of an alias changes the copy's replacement, never the original's.

        An old function name serves a stateful callable object (a counter) as its replacement. A consumer that takes a
        ``copy.copy`` of the alias and calls it must update its own copy of the counter: sharing the replacement would
        let calls through the copy change the state every other caller of the original alias sees, while
        ``copy.deepcopy`` already gives the copy its own replacement.

        """
        replacement = _CallCounter()
        proxy = deprecated_instance(base_sum_kwargs, target=replacement, **_DEPRS_CASE_STD_ARGS, stream=None)
        dup = copy.copy(proxy)
        assert (dup(), replacement.calls) == (1, 0)

    @pytest.mark.parametrize(
        "build_alias",
        [
            pytest.param(
                lambda: deprecated_class(target=warnings, **_DEPRS_CASE_STD_ARGS, stream=None)(NewCls),
                id="module-target",
            ),
            pytest.param(
                lambda: deprecated_instance(
                    {}, target=(value for value in range(2)), **_DEPRS_CASE_STD_ARGS, stream=None
                ),
                id="generator-target",
            ),
            pytest.param(
                lambda: deprecated_instance({}, target=threading.Lock(), **_DEPRS_CASE_STD_ARGS, stream=None),
                id="lock-target",
            ),
            pytest.param(
                lambda: deprecated_instance({}, target=_CopyRefusingSettings(), **_DEPRS_CASE_STD_ARGS, stream=None),
                id="copy-raising-target",
            ),
        ],
    )
    def test_copy_shares_uncopyable_replacement(self, build_alias: Callable[[], Any]) -> None:
        """A shallow copy of an alias whose replacement cannot be copied shares that replacement instead of failing.

        Modules, generators and locks refuse ``copy.copy``, and an object may refuse in its own ``__copy__`` with any
        error, such as a ``RuntimeError`` guarding a live handle. Snapshotting a namespace or a settings holder that
        contains such an alias with ``copy.copy`` must still give a working proxy, so the copy falls back to serving
        the same replacement object as the original.

        """
        proxy = build_alias()
        dup = copy.copy(proxy)
        assert (
            object.__getattribute__(dup, "__deprecation_config__").target
            is object.__getattribute__(proxy, "__deprecation_config__").target
        )

    def test_copy_preserves_deprecation_metadata(self) -> None:
        """Preserve deprecation metadata when copying a proxy.

        Applications commonly copy configuration-like proxies before mutation; the duplicate must remain visible to
        audit tooling with the same name and lifecycle versions.
        """
        proxy = deprecated_instance({"k": 1}, name="cfg", **_DEPRS_CASE_STD_ARGS, stream=None)
        dup = copy.copy(proxy)
        meta = object.__getattribute__(dup, "__deprecation_config__")
        assert meta.name == "cfg"
        assert meta.deprecated_in == "1.0"
        assert meta.remove_in == "2.0"

    def test_pickle_roundtrip_preserves_proxy_and_warning(self) -> None:
        """A deprecated config object crosses a process boundary via pickle.

        The unpickled object must be a proxy again with intact metadata and default warning
        stream — the first real access on the restored proxy still emits ``FutureWarning``.
        """
        proxy = deprecated_instance({"k": 41}, name="cfg", **_DEPRS_CASE_STD_ARGS)

        restored = pickle.loads(pickle.dumps(proxy))  # noqa: S301
        assert type(restored) is type(proxy)
        assert object.__getattribute__(restored, "__deprecation_config__").name == "cfg"
        with pytest.warns(FutureWarning, match=r"The `cfg` was deprecated since v1\.0"):
            assert restored["k"] == 41

    def test_deepcopy_of_class_proxy_keeps_wrapped_class(self) -> None:
        """Deep-copying a deprecated class alias keeps forwarding to the same target class.

        Classes are atomic under ``deepcopy``, so the copied proxy must forward to the identical
        target class object.
        """
        dup = copy.deepcopy(DeprecatedColorEnum)
        assert type(dup) is type(DeprecatedColorEnum)
        with pytest.warns(FutureWarning, match="`DeprecatedColorEnum` was deprecated"):
            assert dup.RED is ColorEnum.RED

    def test_uninitialised_instance_raises_attribute_error(self) -> None:
        """Copy/pickle machinery creates instances via ``cls.__new__(cls)`` with no config set.

        Attribute access on such a half-initialised proxy must raise a clean ``AttributeError``
        (routing back into ``__getattr__`` must not recurse into the ``_cfg`` property again).
        """
        blank = _DeprecatedProxy.__new__(_DeprecatedProxy)
        assert blank.__class__ is _DeprecatedProxy
        assert not isinstance(blank, list)
        with pytest.raises(AttributeError):
            _ = blank.anything

    def test_copy_of_exhausted_proxy_is_silent(self) -> None:
        """A copy of an already-warned proxy inherits the exhausted budget and stays silent.

        With ``num_warns=1`` the original can warn exactly once.  After that warning fires,
        copying the proxy snapshots the exhausted counter — the copy never warns, even though
        it was never accessed before the copy.  Each copy is independent of the original but
        inherits the counter value at copy time, not a fresh budget.
        """
        proxy = deprecated_instance({"k": 1}, name="cfg", deprecated_in="1.0", remove_in="2.0", num_warns=1)
        with pytest.warns(FutureWarning):
            _ = proxy["k"]  # exhaust the budget on the original
        dup = copy.copy(proxy)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            _ = dup["k"]  # must not warn — counter is snapshotted as exhausted

    def test_pickle_raises_for_nonpicklable_stream(self) -> None:
        """A proxy with a non-picklable stream (lambda) cannot be pickled.

        The ``stream`` callable is serialised as part of the internal config; lambdas and
        closures are not picklable by the standard pickle protocol.  This test documents the
        known limitation so future changes do not silently regress it.
        """
        proxy = deprecated_instance({"k": 1}, name="cfg", **_DEPRS_CASE_STD_ARGS, stream=lambda msg: None)
        with pytest.raises((AttributeError, pickle.PicklingError)):
            pickle.dumps(proxy)

    def test_pickle_raises_for_class_proxy(self) -> None:
        """Pickling a deprecated_class proxy is not supported when the class name is replaced.

        When ``@deprecated_class`` replaces the module-level name ``DeprecatedColorEnum`` with
        a proxy, the wrapped class (``cfg.obj``) cannot be serialised by reference: pickle
        finds the proxy at ``tests.collections.api_deprecated.core.DeprecatedColorEnum``, not the original
        class.  This test documents the known limitation — ``deprecated_instance`` proxies
        wrapping plain objects (dicts, lists) remain fully picklable.
        """
        with pytest.raises(pickle.PicklingError):
            pickle.dumps(DeprecatedColorEnum)

    @pytest.mark.parametrize(
        "duplicate",
        [
            pytest.param(copy.copy, id="copy"),
            pytest.param(lambda obj: pickle.loads(pickle.dumps(obj)), id="pickle"),  # noqa: S301
        ],
    )
    def test_duplicate_preserves_ast_breadcrumbs(self, duplicate: Callable[[Any], Any]) -> None:
        """A shallow copy or unpickled proxy carries the same AST breadcrumbs as a freshly constructed one.

        Reconstruction bypasses ``__init__``, so the breadcrumbs have to be re-established explicitly. Without that,
        a consumer who snapshots a deprecated symbol, or ships it across a process boundary, gets a proxy that
        ``inspect.unwrap`` can no longer see through and that no longer structurally satisfies the public
        ``DeprecationProxy`` protocol. The signature is recomputed from the restored source instead of travelling
        through the pickle stream.

        """
        proxy = deprecated_instance(base_sum_kwargs, name="legacy_sum", **_DEPRS_CASE_STD_ARGS, stream=None)

        dup = duplicate(proxy)

        assert dup.__wrapped__ is base_sum_kwargs
        assert dup.__signature__ == inspect.signature(base_sum_kwargs)
        assert isinstance(dup, DeprecationProxy)

    def test_deepcopy_rebinds_breadcrumb_to_copied_object(self) -> None:
        """A deep copy points ``__wrapped__`` at its *own* wrapped object, not the original's.

        ``deepcopy`` duplicates the wrapped payload, so a breadcrumb naively carried over from the source
        proxy would describe an object the copy does not actually serve — mutating the copy would leave
        ``inspect.unwrap`` reporting stale state. The breadcrumb must track the object the copy forwards to.
        """
        proxy = deprecated_instance({"limits": {"low": 1}}, name="cfg", **_DEPRS_CASE_STD_ARGS, stream=None)

        dup = copy.deepcopy(proxy)

        assert dup.__wrapped__ is object.__getattribute__(dup, "_DeprecatedProxy__config").obj
        assert dup.__wrapped__ is not proxy.__wrapped__

    def test_deepcopy_of_class_proxy_preserves_breadcrumbs(self) -> None:
        """Deep-copying a deprecated class alias keeps both breadcrumbs intact.

        Classes are atomic under ``deepcopy``, so the copy forwards to the identical source class and must
        report exactly the same ``__wrapped__`` and ``__signature__`` as the original alias — this is the
        path Sphinx autodoc and IDEs walk when they encounter a copied module namespace.
        """
        original = cast(DeprecationProxy[Any], DeprecatedColorEnum)

        dup = cast(DeprecationProxy[Any], copy.deepcopy(DeprecatedColorEnum))

        assert dup.__wrapped__ is original.__wrapped__
        assert dup.__signature__ == original.__signature__
        assert dup.__signature__ is not None


class TestProxySubclassing:
    """PEP 560 subclassing of deprecated class aliases via ``__mro_entries__``."""

    @pytest.mark.parametrize("skip", [True, False])
    @pytest.mark.parametrize("stacked", [True, False])
    def test_skip_selects_source_base(self, skip: bool, stacked: bool) -> None:
        """Select the same class for construction, subclassing and structural checks.

        A conditional class alias must derive from its source while skipped, including when another silent proxy
        wraps it. Turning deprecation back on selects the replacement for every class operation.
        """
        inner = deprecated_class(target=NewCls, skip_if=skip, **_DEPRS_CASE_STD_ARGS)(SubclassableBase)
        alias = deprecated_class(skip_if=True, **_DEPRS_CASE_STD_ARGS)(inner) if stacked else inner
        expected = SubclassableBase if skip else NewCls
        with _captured_warnings() as caught:

            class Child(alias):  # type: ignore[misc,valid-type]
                """Mechanical subclass exercising PEP 560 base resolution."""

        assert Child.__bases__ == (expected,)
        assert isinstance(object.__new__(expected), alias)
        assert issubclass(expected, alias)
        assert len(caught) == (0 if skip or stacked else 1)

    @pytest.mark.parametrize("skip", [True, False])
    @pytest.mark.parametrize("stacked", [True, False])
    def test_skip_selects_instance_class(self, skip: bool, stacked: bool) -> None:
        """Report the type of the source while a replacement proxy is skipped.

        Structural consumers must recognize the same list or tuple that item reads serve, even through a silent
        outer proxy. Type probes must neither warn nor consume a warning budget.
        """
        inner = deprecated_instance([1, 2], target=(9, 9), skip_if=skip, **_DEPRS_CASE_STD_ARGS)
        proxy = deprecated_instance(inner, skip_if=True, **_DEPRS_CASE_STD_ARGS) if stacked else inner
        with _captured_warnings() as caught:
            is_list, is_tuple = isinstance(proxy, list), isinstance(proxy, tuple)

        assert (is_list, is_tuple) == (skip, not skip)
        assert not caught

    @pytest.mark.parametrize(
        ("use", "expected"),
        [
            pytest.param(int, 10, id="conversion"),
            pytest.param(
                lambda outer: deprecated_instance(5, **_DEPRS_CASE_STD_ARGS) + outer, 15, id="operand-of-proxy"
            ),
        ],
    )
    def test_replacement_stack_checks_each_skip_once(self, use: Callable[[Any], int], expected: int) -> None:
        """Resolve a replacement proxy using one decision per layer.

        A nested conditional replacement may change its skip decision on each call. Classifying it as a replacement
        must not evaluate that condition before the runtime walk reaches the replacement itself. The same holds when
        another proxy looks through the stack to find the operand it works with.
        """
        calls: list[bool] = []

        def _skip() -> bool:
            """Record evaluation of the mechanical condition."""
            calls.append(True)
            return True

        inner = deprecated_instance(10, target=20, skip_if=_skip, **_DEPRS_CASE_STD_ARGS)
        outer = deprecated_instance(1, target=inner, **_DEPRS_CASE_STD_ARGS)
        assert not calls

        with _captured_warnings():
            served = use(outer)

        assert served == expected
        assert calls == [True]

    def test_subclass_base_and_warning_share_skip_decision(self) -> None:
        """Choose a base and deliver its warning using the same skip decision.

        A condition that alternates after each evaluation must not warn about the replacement while selecting the
        source as the base. Subclass creation consumes just its initial live decision.
        """
        decisions = iter([False, True])

        def _skip() -> bool:
            """Return the next mechanical skip decision."""
            return next(decisions)

        alias = deprecated_class(target=NewCls, skip_if=_skip, **_DEPRS_CASE_STD_ARGS)(SubclassableBase)

        with pytest.warns(FutureWarning, match="was deprecated"):
            entries = alias.__mro_entries__(())

        assert entries == (NewCls,)
        assert next(decisions) is True

    def test_subclass_derives_from_active_class(self) -> None:
        """``class Child(DeprecatedAlias)`` transparently subclasses the wrapped class and inherits its behaviour.

        During a migration window a public base class is renamed and wrapped in ``deprecated_class``; existing
        downstream ``class Child(OldName): ...`` definitions must keep resolving to a real, usable base class.
        """
        alias = deprecated_class(**_DEPRS_CASE_STD_ARGS, stream=None)(SubclassableBase)

        class Child(alias):  # type: ignore[misc,valid-type]
            """Subclass built off the deprecated alias."""

        assert (issubclass(Child, SubclassableBase), Child().greet()) == (True, "hello")

    def test_subclassing_warns_once(self) -> None:
        """Subclassing a deprecated alias is a use of the deprecated name and emits one deprecation warning.

        The alias warns on every access (``num_warns=-1``), so one captured warning means the ``class`` statement
        itself warned once, not that the budget ran out.

        """
        alias = deprecated_class(num_warns=-1, **_DEPRS_CASE_STD_ARGS)(SubclassableBase)
        with pytest.warns(FutureWarning, match=r"The `SubclassableBase` was deprecated since v1\.0") as caught:

            class Child(alias):  # type: ignore[misc,valid-type]
                """Subclass whose creation should warn."""

        assert len(caught) == 1
        assert issubclass(Child, SubclassableBase)

    @pytest.mark.parametrize(
        "mapping",
        [
            pytest.param({"attrs_mapping": {"marker": None}}, id="attrs-remap"),
            pytest.param({"args_mapping": {"old_arg": "new_arg"}}, id="args-remap"),
        ],
    )
    def test_remap_alias_subclassing_does_not_warn(self, mapping: dict[str, Any]) -> None:
        """An ATTRS_REMAP or ARGS_REMAP alias deprecates only some names, so subclassing it stays silent.

        Both scope deprecation to a specific axis (attribute names or constructor argument names) rather than the
        class name itself, so deriving a new class from the alias is not a deprecated surface and must not brand the
        whole class deprecated.

        """
        alias = deprecated_class(**mapping, **_DEPRS_CASE_STD_ARGS)(SubclassableBase)
        with _captured_warnings() as caught:

            class Child(alias):  # type: ignore[misc,valid-type]
                """Subclass whose creation must stay silent."""

        assert not [w for w in caught if issubclass(w.category, FutureWarning)]
        assert issubclass(Child, SubclassableBase)


class TestProxyIdentityUsesActive:
    """``__eq__`` / ``__hash__`` / ``__repr__`` / ``__str__`` reflect the served (active) object."""

    @pytest.mark.parametrize(
        ("probe", "expected"),
        [
            pytest.param(
                lambda p: (p == _P8Target, p != _P8Source), (True, True), id="eq-matches-active-target-not-source"
            ),
            pytest.param(repr, repr(_P8Target), id="repr-shows-active-target"),
        ],
    )
    def test_identity_follows_active_target(self, probe: Callable[[Any], Any], expected: object) -> None:
        """A target-forwarding proxy compares and prints as the object it serves, not as the deprecated source.

        Data access forwards to the active object (the ``target`` when set), so a proxy comparing equal to its
        source while never returning it was inconsistent. Identity routes through the active object too.

        """
        proxy = _DeprecatedProxy(
            obj=_P8Source,
            spec=_ProxySpec(target=_P8Target, name="_P8Source", **_DEPRS_CASE_STD_ARGS),
        )
        assert probe(proxy) == expected


class TestProxyAstFriendliness:
    """The proxy exposes ``__wrapped__`` and ``__signature__`` for static-analysis tools.

    Tools like Sphinx autodoc and ``inspect.signature`` need a stable breadcrumb back to the
    original callable so they can render the source's documentation and signature rather than
    the proxy's own internals. This set of tests pins down the contract.
    """

    @pytest.mark.parametrize(
        "reach",
        [
            pytest.param(lambda: _ast_class_proxy.__wrapped__, id="wrapped-points-to-source"),
            pytest.param(lambda: inspect.unwrap(DeprecatedColorEnum), id="unwrap-reaches-source"),
        ],
    )
    def test_breadcrumb_leads_to_source_on_class_proxy(self, reach: Callable[[], Any]) -> None:
        """``__wrapped__`` and ``inspect.unwrap`` on a class alias land on the source class.

        Sphinx autodoc and AST-aware tools walk ``__wrapped__`` or call ``inspect.unwrap``. Both must reach the
        original class definition and terminate there instead of looping or stopping at the proxy.

        """
        source = reach()
        assert source is object.__getattribute__(DeprecatedColorEnum, "_DeprecatedProxy__config").obj
        assert inspect.isclass(source)
        assert issubclass(source, Enum)

    @pytest.mark.parametrize(
        "read",
        [
            pytest.param(lambda: _ast_class_proxy.__signature__, id="signature-attribute-matches-source"),
            pytest.param(lambda: inspect.signature(DeprecatedColorEnum), id="inspect-signature-returns-source"),
        ],
    )
    def test_signature_on_class_proxy_is_source_signature(self, read: Callable[[], Any]) -> None:
        """``__signature__`` and ``inspect.signature(proxy)`` give the signature of the source class.

        Tools that call ``inspect.signature`` on the deprecated symbol get the real constructor signature instead of
        an unhelpful ``(*args, **kwargs)`` or ``ValueError``.

        """
        assert read() == inspect.signature(_ast_class_proxy.__wrapped__)

    @pytest.mark.parametrize(
        ("attribute", "expected"),
        [
            pytest.param("__wrapped__", ast_breadcrumb_source_dict, id="wrapped-set"),
            pytest.param("__signature__", None, id="signature-skipped-for-non-introspectable-object"),
        ],
    )
    def test_breadcrumbs_on_instance_proxy(self, attribute: str, expected: object) -> None:
        """``deprecated_instance`` sets ``__wrapped__`` to the wrapped object and ``__signature__`` to ``None``.

        A dict has no signature, so ``inspect.signature`` raises on it. Wrapping must stay infallible, and both
        attributes are always set so ``@runtime_checkable`` Protocol checks succeed uniformly.

        """
        assert getattr(depr_ast_breadcrumb_dict, attribute) is expected

    def test_signature_fallback_survives_hostile_descriptor(self) -> None:
        """A source whose ``__signature__`` descriptor raises ``RuntimeError`` still wraps successfully.

        ``ValueError``/``TypeError`` are only the *normalised* introspection failures. A wrapped object may
        expose a ``__signature__`` property that raises anything at all — mocks, lazily built extension
        wrappers, and some model metaclasses do — and ``inspect.signature`` forwards that exception verbatim
        instead of converting it. Since the breadcrumbs are a convenience for static tooling, never a
        precondition of the deprecation itself, such a source must degrade to ``__signature__ = None`` rather
        than turning a routine ``deprecated_instance`` call into an import-time crash.
        """
        proxy = make_deprecated_hostile_signature_instance()
        assert proxy.__signature__ is None
        assert isinstance(proxy.__wrapped__, HostileSignatureCallable)


class TestPackageIdentity:
    """Objects whose ``__module__`` names ``deprecate.proxy`` resolve there, so references to them keep working."""

    @pytest.mark.parametrize(
        "obj",
        [
            pytest.param(_DeprecatedProxy, id="proxy-class"),
            pytest.param(_BindingDeprecatedProxy, id="binding-proxy-class"),
            pytest.param(_reconstruct_proxy, id="reconstruct"),
            pytest.param(_restore_pep702_marker, id="restore-marker"),
        ],
    )
    def test_resolves_on_package_and_pickles_by_reference(self, obj: Any) -> None:  # noqa: ANN401
        """Each pinned class or function is an attribute of ``deprecate.proxy`` and survives a pickle round trip.

        Pickle stores classes and functions by ``__module__`` and ``__qualname__``, and so do ``pydoc.locate`` and
        debuggers. These objects live in a submodule of the proxy package but keep ``deprecate.proxy`` as their
        module so payloads and reprs written before the package split stay valid; the package must therefore
        expose each of them, or pickling the proxy type itself fails.
        """
        assert obj.__module__ == "deprecate.proxy"
        assert getattr(proxy_package, obj.__qualname__) is obj
        assert pickle.loads(pickle.dumps(obj)) is obj  # noqa: S301 - payload produced in this test


class TestClassDocstringInjection:
    """Class deprecation notices use only the wrapped class's documentation."""

    def test_missing_docstring_preserved(self) -> None:
        """Keep a docless class undocumented when automatic injection is enabled.

        An autodoc consumer reading a deprecated alias must see the wrapped class's absent docstring rather than
        documentation inherited from the proxy's implementation class.
        """
        assert DoclessTarget.__doc__ is None
        assert depr_docless_class.__doc__ is None

    def test_documented_class_receives_notice(self) -> None:
        """Add the deprecation notice to an existing class docstring without mutating its source.

        A class with existing API documentation still needs that documentation and its deprecation notice exposed
        through the alias, while tools inspecting the original class retain its unchanged text.
        """
        assert NewCls.__doc__ is not None
        assert depr_documented_class.__doc__ is not None
        assert NewCls.__doc__ in depr_documented_class.__doc__
        assert ".. deprecated:: 1.0" in depr_documented_class.__doc__
        assert ".. deprecated::" not in NewCls.__doc__


class TestProxyTargetIdentityChecks:
    """The proxy never compares a replacement object with ``==`` when deciding its own mode."""

    def test_mro_entries_does_not_compare_replacement(self) -> None:
        """Resolving the alias as a base warns and returns the replacement without calling its ``__eq__``.

        Mode checks must use identity: a replacement such as an array or a data frame raises from ``==``, which would
        turn the base-class resolution of a ``class`` statement into a ``ValueError``.
        """
        replacement = RaisingEqualityData()
        alias = deprecated_instance({}, target=replacement, deprecated_in="1.0", remove_in="2.0")
        with pytest.warns(FutureWarning, match="was deprecated since v1.0"):
            entries = alias.__mro_entries__(())
        assert entries[0] is replacement

    @pytest.mark.parametrize(
        "duplicate",
        [
            pytest.param(copy.copy, id="copy"),
            pytest.param(copy.deepcopy, id="deepcopy"),
            pytest.param(lambda obj: pickle.loads(pickle.dumps(obj)), id="pickle"),  # noqa: S301
        ],
    )
    def test_copy_does_not_compare_replacement(self, duplicate: Callable[[Any], Any]) -> None:
        """Copy, deepcopy and a pickle round-trip duplicate the replacement without calling its ``__eq__``.

        A deprecated alias that serves an array or a data frame is snapshotted by a config-saving tool or sent to a
        worker process. Deciding whether the replacement is plain data to copy must use identity and type checks, so
        the duplicate is a proxy again serving its own copy of the replacement instead of a ``ValueError``.
        """
        replacement = RaisingEqualityData()
        alias = deprecated_instance({}, target=replacement, deprecated_in="1.0", remove_in="2.0")

        duplicated = duplicate(alias)

        served = object.__getattribute__(duplicated, "__deprecation_config__").target
        assert type(duplicated) is type(alias)
        assert type(served) is RaisingEqualityData
        assert served is not replacement


def test_nested_data_proxy_construction_does_not_evaluate_skip() -> None:
    """Construct a nested data alias without consulting the inner runtime condition.

    A conditional alias may depend on application state unavailable during import. Wrapping it in another alias
    should retain static breadcrumbs without evaluating the condition, even when its data is not callable.
    """
    calls: list[bool] = []

    def _skip() -> bool:
        """Record an unwanted live decision."""
        calls.append(True)
        return True

    inner = deprecated_instance(1, name="inner", skip_if=_skip, **_DEPRS_CASE_STD_ARGS)
    calls.clear()

    outer = deprecated_instance(inner, name="outer", **_DEPRS_CASE_STD_ARGS)

    assert object.__getattribute__(outer, "__wrapped__") is inner
    assert object.__getattribute__(outer, "__signature__") is None
    assert calls == []


def _caught_by(error: BaseException, target: Any) -> bool:  # noqa: ANN401
    """Raise *error* inside ``try`` and report whether ``except target`` caught it."""
    try:
        raise error
    except target:
        return True


class TestClassProxyIsNotAType:
    """A class alias made by ``deprecated_class`` is a proxy, so positions that need a real type reject it."""

    @pytest.fixture
    def alias(self) -> Any:  # noqa: ANN401
        """A renamed exception class kept under its old name, as a maintainer writes it after a rename."""

        class NewError(Exception):
            """Replacement exception raised by the new API."""

        return deprecated_class(target=NewError, **_DEPRS_CASE_STD_ARGS, stream=None)(NewError)

    @pytest.mark.parametrize(
        "clause",
        [
            pytest.param(lambda alias: alias, id="single"),
            pytest.param(lambda alias: (alias, KeyError), id="tuple"),
        ],
    )
    def test_except_clause_raises_type_error(self, alias: Any, clause: Callable[[Any], Any]) -> None:  # noqa: ANN401
        """``except Old:`` fails with ``TypeError`` when an exception reaches it, hiding the original exception.

        A caller who catches the renamed exception by its old name gets a ``TypeError`` instead of the handler. The
        interpreter checks the ``except`` target at the C level and ignores ``__subclasscheck__``, so no proxy can
        satisfy it. This pins the documented limitation and its recipe: keep a real subclass, or make the new class
        inherit from the old one.

        """
        with pytest.raises(TypeError, match="do not inherit from BaseException"):
            _caught_by(ValueError("boom"), clause(alias))

    def test_instance_and_subclass_checks_still_work(self, alias: Any) -> None:  # noqa: ANN401
        """``isinstance`` and ``issubclass`` accept the alias, so only the type-only positions are affected."""
        replacement = object.__getattribute__(alias, "_DeprecatedProxy__config").obj
        assert isinstance(replacement("x"), alias)
        assert issubclass(replacement, alias)

    def test_old_name_kept_as_subclass_warns_and_is_caught(self) -> None:
        """The documented way to rename an exception: keep the old name as a subclass with a deprecated ``__init__``.

        ``docs/limitations.md`` tells a maintainer to do this instead of using a class alias. Raising the old name
        warns, and callers catch it with either name, so their ``except`` clauses migrate on their own schedule.

        """

        class NewError(Exception):
            """Replacement exception raised by the new API."""

        class OldError(NewError):
            """Old name kept as a real class, so ``except`` accepts it."""

            @deprecated(target=TargetMode.NOTIFY, **_DEPRS_CASE_STD_ARGS)
            def __init__(self, *args: object) -> None:
                super().__init__(*args)

        with pytest.warns(FutureWarning, match="was deprecated since v1.0"):
            error = OldError("boom")

        assert (_caught_by(error, OldError), _caught_by(error, NewError)) == (True, True)
