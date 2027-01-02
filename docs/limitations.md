---
description: Known limitations and non-goals of pyDeprecate — async, proxies, scoped switches, static checkers, and the audit tooling — each with the workaround.
---

# Limitations and non-goals

pyDeprecate keeps its API small on purpose, and within that API it covers functions, classes, properties, modules, async code and CI audits. This page lists the corners where behaviour differs from what you might first expect, so you can plan around them instead of being surprised.

Each entry states the behaviour in one or two sentences. It links to the section with the details and, in almost every case, a workaround.

Do you have a real project where one of these gets in the way? These boundaries are design choices, not dead ends. [Open an issue](https://github.com/Borda/pyDeprecate/issues) with a small example: a practical use case is exactly how they get revisited.

!!! abstract "At a glance"

    - **Async and generators:** a few wrapper shapes need a thin `async def` in front, and generator errors surface on the first step. See [Async and generators](#async-and-generators).
    - **Proxies:** they follow the wrapped object's type, so finish setting the object up before you wrap it. See [Proxies](#proxies-deprecated_instance-deprecated_class).
    - **Configuration:** `skip_if` returns a strict `bool`, and scopes follow the interpreter's context rules. See [Configuration](#configuration).
    - **Audit tooling:** scans work per package, and `--static` reads only what the source spells. See [Audit tooling](#audit-tooling).

## Async and generators

### Callable objects with `async def __call__` are not detected as coroutine functions

`inspect.iscoroutinefunction` does not look at `__call__`. `@deprecated` rejects a nameless callable instance with `TypeError`. An instance that carries a `__name__` is accepted and `await wrapper(...)` works, but `inspect.iscoroutinefunction(wrapper)` is `False` and the warning fires at the call, not at the `await`.

!!! tip "Workaround"

    Define a thin `async def` that awaits the object and decorate that. See [functools.partial and callable wrappers](troubleshooting.md#why-cant-i-decorate-a-functoolspartial-or-callable-wrapper).

### Async and sync targets are not interchangeable in both directions

An `async def` source awaits an async target, including an object with `async def __call__` and partials over either form. A synchronous target's return value is passed through, including a `Future` or coroutine returned by a plain `def`. For an incompatible sync, generator or async generator source, a detectable coroutine target raises `TypeError` at decoration when forwarding is unconditional. A callable `skip_if` defers that error until a call actually forwards. A generator-based coroutine can pass the replacement coroutine to its awaiting caller.

### A `@types.coroutine` generator keeps the plain wrapper

A generator-based coroutine is a generator function that `await` accepts only because its own code object carries the `CO_ITERABLE_COROUTINE` flag. A generator wrapper lacks that flag, so `@deprecated` gives it the plain function wrapper.

The warning fires at the call rather than on the first step. `inspect.isgeneratorfunction` reports `False` for the wrapper.

### A deprecated generator raises its argument errors on the first step, not at the call

A native generator function called with the wrong number of arguments raises `TypeError` at once. Its deprecated wrapper accepts any arguments and only creates the generator.

That arity `TypeError` uses pyDeprecate's own wording and raises on the first `next()` or `async for` step. A `Failed mapping` error from a forwarding target also raises at that step. See [Deprecating generator functions](usage/advanced.md#deprecating-generator-functions).

**Changed in v0.15:** before v0.15 generator wrappers warned at call time and were not generator functions.

### Cycle detection is lazy

A `target=` chain that loops back on itself is not caught at decoration time. The `RuntimeError` fires when a wrapper in the cycle is first called.

For generator wrappers it fires on the first `next()` or `async for` step, because calling a generator wrapper runs nothing. The same error fires when a replacement recurses through the deprecated name while the wrapper is still on the call path. For a generator, this means before its first `yield`.

Recurse through the replacement's own name instead. See [the cycle error](troubleshooting.md#runtimeerror-circular-deprecation-cycle-detected).

## Proxies (`deprecated_instance`, `deprecated_class`)

### Item writes never warn

`proxy["key"] = value` and `del proxy["key"]` pass through silently, like attribute writes outside `attrs_mapping`, and they honour `skip_if`. With `read_only=True` they raise `AttributeError` unless `skip_if` is active. See [deprecated_instance](usage/classes.md).

### An outer proxy warns before an inner proxy refuses a mapped write

A write or deletion of an `attrs_mapping` name warns before it runs, so when a read-only or fatal inner proxy refuses it, the outer layer has already spent that name's budget; set `num_warns=-1` on the outer layer to report every attempt.

### A read-only replacement refuses every deletion

`del proxy.name` raises `AttributeError` when a `read_only=True` proxy serves the replacement, even if only the retired object still has the name. While `skip_if` switches that proxy off, its guard is off too and the deletion goes through. The proxy does not look behind a read-only layer. To remove the retired value, delete it on the original object.

### A `weakref.proxy` hides a proxy layer

When the replacement is a `weakref.proxy` around another deprecated proxy, the outer layer sees an ordinary object. For an `attrs_mapping` name set to `None`, an `AttributeError` that a read or a deletion raises then counts as a missing name. After such a read, reads and writes use the retired object; such a deletion removes the retired object's copy, whatever the reason for the refusal. Once a write has found the name, it asks the inner `skip_if` a second time, so a flag that changes in between decides which object is written. The outer layer does not keep the inner proxy alive either: if it disappears before a `with` block ends, the block fails with `ReferenceError` and the resource it entered may stay held. Pass the inner proxy itself as the replacement.

### `read_only` covers only the standard mutators

!!! warning "A custom mutator slips through"

    Besides attribute and item writes and in-place operators, `read_only` blocks sixteen standard collection mutators: `add`, `append`, `clear`, `difference_update`, `discard`, `extend`, `insert`, `intersection_update`, `pop`, `popitem`, `remove`, `reverse`, `setdefault`, `sort`, `symmetric_difference_update` and `update`. A custom method such as `register()` or `reload()` is not blocked, because the guard knows only these names.

    See [read_only troubleshooting](troubleshooting.md#my-object-mutated-despite-read_onlytrue).

### A class alias is not a type, so `except`, `match` and `singledispatch` reject it

`deprecated_class` replaces the class name with a proxy, and the proxy is not a type. `isinstance(obj, Old)` and `issubclass(Sub, Old)` work, as does subclassing. Three other uses of the name fail with `TypeError`, and none of them warns:

- `except Old:` raises `TypeError` as soon as any exception reaches the clause, hiding the original exception, and so does `except (Old, KeyError):`.
- `match value: case Old():` raises `TypeError`.
- `functools.singledispatch.register(Old)` calls the proxy instead of registering a type.

This matters most when renaming an exception class. Raising or constructing the old name works and warns, but callers who catch it by that name break. What works today is to keep the old name as a real subclass of the new class and decorate its `__init__` with `@deprecated(target=TargetMode.NOTIFY, ...)`.

`except OldError:` and `except NewError:` then both catch an `OldError`, and creating one warns. `except OldError:` does not catch a plain `NewError`, so migrate the `except` clauses to the new name first. The other route is to make the new class inherit from the old one (`class NewError(OldError)`) and raise `NewError`: `except OldError:` then keeps catching what the API raises, and callers migrate their clauses on their own schedule. Python checks an `except` target without asking the object, so no alias can offer this for you. For `match` and `singledispatch`, switch the call sites to the new class. If you need the alias itself usable in these positions, please [open an issue](https://github.com/Borda/pyDeprecate/issues) with your use case.

### A proxy over a `str` or `bytes` value claims `os.PathLike`

A proxy carries only the protocols the wrapped object supports. `callable()`, `Iterator`, `Awaitable` and the other structural ABCs answer as for the object itself.

The one exception is text: `int()`, `float()`, `complex()` and `os.fspath()` parse `str` and `bytes` without a dunder on the type. The proxy keeps those conversions so a deprecated `"8080"` or path string still converts. That makes such a proxy report `os.PathLike` and `typing.SupportsInt` too.

Check the type of the unwrapped object when you use one of those two checks as a guard.

### A proxy's protocols are fixed when it is created

The proxy picks its protocols from the type of the wrapped object, and of its replacement, at construction. These protocols cover calling, iteration, `len()`, `in`, subscript, hashing and operators.

A method the type gains afterwards does not reach that proxy. Examples include a `__call__` patched in later or a magic method set on a `Mock` after wrapping. As a result, `callable(obj)` can be `True` while `callable(proxy)` is `False`.

Finish setting up the object before you wrap it, or wrap it again after changing its type.

**Changed in v0.15:** before v0.15 every proxy forwarded every protocol.

### A class proxy cannot be pickled by reference when it replaces the class's own name

When `deprecated_class` rebinds the decorated class's module-level name, `pickle` finds the proxy where it expects the class. Pickling the class alias itself therefore raises `PicklingError`.

This covers the class object only. Instances of a class deprecated in place pickle and load as instances of the original class, and neither step warns. `deprecated_instance` proxies pickle fine. See [copy, deepcopy and pickle](troubleshooting.md#does-the-deprecation-survive-copy-deepcopy-and-pickle).

??? info "Older payloads and the `find_class` workaround"

    A payload pickled before the in-place deprecation records `module.qualname`, which now names the proxy. A payload that needs the real class there, such as a plain instance, fails to load.

    Re-pickling before deprecating does not help. A payload written while the name is still bound to the real class names that class directly. Load such payloads through a `pickle.Unpickler.find_class` override that unwraps the proxy.

    A payload that only *calls* the class still loads, as for exception and `OrderedDict` subclasses and Enum members (same member). The call goes through the proxy, so it emits the deprecation warning and fails under warnings-as-errors. Custom `__reduce_ex__` overrides in place at decoration keep their own pickle protocol. A reducer that pickles by name and refers to the hidden class can still raise `PicklingError`.

### Pickled instances of a class deprecated in place load only while the deprecation is in place

Their payload names one of pyDeprecate's rebuild helpers instead of the class, so the loading process needs pyDeprecate installed. Once the deprecation is removed, the helpers refuse the plain class with `AttributeError`.

!!! tip "Migrate stored instances first"

    The helper names stay stable across releases, so upgrading pyDeprecate is safe. To migrate stored instances:

    1. Load them while the deprecation is in place.
    2. In the migration process, set the module attribute back to the real class.
    3. Re-pickle the instances.

    Re-pickling while the proxy still holds the name writes helper-dependent payloads again. See [loading pickled instances](troubleshooting.md#what-do-pickled-instances-of-a-class-deprecated-in-place-need-to-load).

### The class of a proxy cannot be pickled

`type(proxy)` is a generated subclass of `_DeprecatedProxy` that carries the proxy's protocols and borrows the base class's module and name. `pickle.dumps(type(proxy))` raises `PicklingError` because the borrowed name resolves to a different class.

Pickling the proxy itself is unaffected. To detect a proxy, check `isinstance(obj, DeprecationProxy)` rather than storing or pickling its class.

**Changed in v0.15:** before v0.15, pyDeprecate pickled the proxy class by reference.

### A replacement object changes type checks at once

With `deprecated_instance(old, target=new)`, `isinstance`, hashing and the served protocols follow `new` as soon as the deprecation ships, not at removal. A tuple constant replaced by a list is no longer hashable through the old name.

Keep the replacement the same type as the old object, or a subclass. See [Serving a replacement object](usage/classes.md#serving-a-replacement-object).

### `attrs_mapping` on an instance covers attributes, not keys

`deprecated_instance(settings, attrs_mapping={"old": "new"})` redirects `settings.old`; a deprecated key of a dict (`settings["old"]`) cannot be renamed through the proxy.

### A `bool`, `None` or a module cannot be a replacement object

`target=None` means no replacement; `target=True`, `target=False` and a module raise `TypeError`. To replace a `bool` constant, wrap the new value itself (`deprecated_instance(NEW_FLAG, name="OLD_FLAG", ...)`); redirect a module with `deprecated_module`.

A proxied scalar warns only on data-use operations such as `int(flag)` or `value + 1`. Truth tests (`if OLD_FLAG:`), `==`, `str()` and f-strings stay silent, and `OLD_FLAG is True` is `False`. A flag read through `if` therefore never warns; if that is your main use, please [open an issue](https://github.com/Borda/pyDeprecate/issues) with your case.

### `args_mapping` passes a renamed value by keyword when the called object hides its signature

To place a renamed value onto a positional-only parameter positionally, `deprecated_instance` and `deprecated_class` read the called object's signature once, when building the proxy.

A builtin such as `iter` exposes none. An object whose `__signature__` raises is treated the same way. Consequently, `deprecated_instance(iter, args_mapping={"collection": "object"})` passes `object=` by keyword and the call raises the builtin's own `TypeError` (`iter() takes no keyword arguments`).

Building the proxy does not warn about this. Builtins such as `max` and `min` hide their signature too, yet accept the renamed keyword (`key=`).

!!! tip "Workaround"

    Rename the arguments of such a builtin in a small Python function and wrap that function instead.

### `cached_property` warns at most once per instance while its value stays cached

The cache is filled by the first read, so later reads of that instance never reach pyDeprecate and `num_warns` cannot raise the count. Deleting the cached attribute makes the next read call the getter again, which warns again when the budget allows. With `num_warns=-1` every instance warns on its first read; the default `num_warns=1` budget is shared by all instances, so only the first one warns. See [Properties](usage/properties.md).

## Configuration

### `skip_if` must return a strict `bool`

A truthy `int` or a string raises `TypeError`; wrap the result in `bool(...)`. See [the `skip_if` error](troubleshooting.md#typeerror-skip_if-function-must-return-bool).

### A bound target does not work for a classmethod source

A bound target such as `target=YourClass.method` works only for a source that is not a classmethod. For a genuine classmethod source it fails: the bound target has no receiver parameter, so the source's receiver argument is rejected.

Inside the class body pass the raw descriptor (`target=method`) instead. See [Class methods and static methods](usage/advanced.md#class-methods-and-static-methods).

### A classmethod target cannot tell a plain or static source from a classmethod

A static source written `@deprecated(...)` above `@staticmethod` is rejected at decoration. A plain function, or a static source written `@staticmethod` above `@deprecated(...)`, looks like a classmethod source.

Its first argument is forwarded as the replacement's class. When the call leaves that argument out, the parameter's default is forwarded instead. A value that is not a class raises `TypeError` before any warning.

A class passed there or given as the default is forwarded as the receiver. Make the source a `@classmethod`, or give a static source a bound target such as `target=YourClass.method`. See [Class methods and static methods](usage/advanced.md#class-methods-and-static-methods).

### An `as_exceptions()` scope reaches a new thread only if the interpreter copies the context

The scope is local to the current thread and `asyncio` task, and tasks created inside it inherit it.

Whether a thread started inside the block inherits it depends on the interpreter; [The global switch](usage/functions.md#the-global-switch) lists which threads and executors do. Run the thread's target through `contextvars.copy_context().run(...)` when it must inherit the scope. Inside a scope `deprecate.AS_EXCEPTIONS` still reports the global value, so do not read it to detect a scope.

### An `as_exceptions()` scope held across a generator `yield` applies to the consumer

A generator or async generator runs in its consumer's context. While it is suspended inside `with as_exceptions():`, the consumer's own code is fatal too.

!!! warning "Open and close the scope within one step"

    If the generator is closed from another task (`aclose()` elsewhere, garbage collection), the scope stays open in the consumer's context. See [The global switch](usage/functions.md#the-global-switch).

### Overlapping manual entries need a constant `skip_if`

A `with` or `async with` block always leaves the object it entered, even when a callable `skip_if` changes inside it. Only code that calls `__enter__` and `__exit__` itself, or through a helper such as `contextlib.ExitStack`, can be ambiguous: if the condition changes while **several such entries overlap**, the proxy cannot tell which one is ending. Use a `with` statement there, or keep the condition unchanged until the last entry ends. The same applies to overlapping `with` blocks on a host that refuses frame inspection, for example through an audit hook.

## Static checkers

### Only a literal `warnings.deprecated` is visible to type checkers

PEP 702 tools recognise the decorator by name, so deprecations that pyDeprecate applies at runtime are invisible to mypy, pyright and IDEs.

Stack a literal `warnings.deprecated` (or `typing_extensions.deprecated`) on top as shown in [Static type checkers (PEP 702)](usage/functions.md#static-type-checkers-pep-702). For classes see [PEP 702 static checkers](usage/classes.md#pep-702-static-checkers).

## Audit tooling

### Recursive scans stop at namespace boundaries

A package can contain an importable Python subdirectory without an `__init__.py`. Import and static scans report a gap for skipped Python code there. Audit that directory separately, or add an initializer if it should be a regular package.

<a id="check-nested-classes-and-inner-schedules-manually"></a>

### Check deeper classes and inner schedules manually

Import and static scans cover methods of module-level classes, including classes deprecated in place. They also cover **one level of public nested classes**, including inherited methods. If the nested class carries its own deprecation, only the import scan reads its methods; the static scan records a gap. For example, the scan checks `Catalog.Product.lookup`. Check methods one level deeper, such as `Catalog.Product.Price.convert`, separately. The same goes for the methods of a class nested under a private name, such as `Catalog._Product.lookup`: no row names them. The methods of a publicly named class nested in a private one get rows only when a module-level proxy such as `@deprecated_class` wraps that private class. A static scan reports a gap only when a public class holds the privately named one, that class carries its own deprecation, and it has members to audit: deprecated ones, nested classes or a base the scan cannot read.

A private class behind a module-level `deprecated_class` proxy is checked through that proxy alone. Methods its replacement hides get no row, because they go away together with the proxy. A `deprecated_instance` object imported from another package counts as the importing package's own in an import scan, under a public or a private name, because the object does not record where it was created. An object under a private name that computes `__wrapped__` in a property gives neither a row nor a gap in an import scan, because reading it would run its code. Two more private shapes have neither: a method that `type(...)` stores under a string-enum key instead of a plain string, which both scans skip, and a helper whose outer wrapper lost its link through `del _outer.__wrapped__`, which the static scan does not see.

On a stack of `@deprecated` function decorators, expiry and `min-grace` each report the **first violation** among distinct schedules under the public wrapper’s finding id. Copying the same metadata adds no schedule. Static scans can leave gaps for computed dates or an unknown decorator between layers while still checking readable removal dates. Run without `--static` to resolve runtime values. An import scan also reports a gap if reading a wrapped namespace would invoke a custom `__dict__` hook. Gaps fail `--strict`.

### Dynamic bindings can hide or misplace a finding

Audits can miss or misreport a deadline when sibling modules import each other through the package. For two stacked `@deprecated_class` decorators, the static scan reports a gap and the import scan checks both deadlines. If a module may have copied a wrapper from its package before the package deletes or rebinds that name, the static scan reports a gap. Run the import scan on trusted code and check such definitions by hand.

### The Python static API shares the CLI `--static` blind spots

`find_deprecation_wrappers_static()` (since v0.16) returns a `StaticScanResult`. Read `.gaps` for recognized unresolved settings and unaudited source, even when `.wrappers` is empty.

Dynamic forms such as wrappers built in loops or through `getattr`, `importlib` or `exec` can remain invisible without a gap. Empty `.gaps` therefore does not prove complete coverage. Rows are approximations with stand-in targets that raise `TypeError` when called.

See [scanning from Python without importing](audit/index.md#scanning-from-python-without-importing) and [CLI static mode](audit/cli.md#static-mode).

### The full audit imports the package it scans

The full audit imports the package, so its <u>module-level code runs</u> and its runtime dependencies must be installed in the scanning environment. The import-mode remote pre-commit hooks therefore only suit packages without such dependencies; use a `repo: local` hook otherwise.

See [Audit Tools](audit/index.md) and [the CLI reference](audit/cli.md).

### A rename stacked on a replaced class is a gap

The full audit also lists the deprecated methods that callers still reach on the original class behind a `deprecated_class` proxy. When proxies are stacked, one layer can replace the class while *another* redirects attribute names with `attrs_mapping`. If the replacing layer still lets a name fall back to the original class (a `None` entry in its own `attrs_mapping` for a name the replacement lacks), the audit does not work out which name reaches which method. It then reports this gap for an original class with deprecated methods, and `--strict` fails:

```text
pydeprecate gap: module not audited: mypackage.Catalog: a stacked proxy renames attributes of a replaced source
```

A replacing layer with no such entry and no callable `skip_if` hides every original method behind the proxy, so there is nothing to list and no gap. A callable `skip_if` gets a gap of its own, because it can expose more members at run time.

Declare the replacement and the renames in **one** `deprecated_class`, which the audit can read. This works when the replacement has every name the renames lead to; otherwise check the deadlines of the original class's methods yourself. The deadlines of the proxies themselves are always checked.

### CLI `--static` covers `expiry` and `policy` only, and only what the source spells

`pydeprecate expiry --static` and `policy --static` read the source with `ast`. `check`, `chains`, `all` and `status` need the imported wrappers, so they have no static mode.

The following settings are reported as a `not statically resolvable` gap rather than checked:

- A setting computed at runtime is a gap.
- A setting held in a name bound more than once is a gap.
- A setting splatted from anything but a module-level dict literal is a gap.
- A wrapper passed to a call the scan does not know, as in `old = wrap(old)` or in a display indexed at once such as `old = [wrap(old)][0]`, is a gap, since the call may return it.
- A module that reaches its namespace under another spelling (`g = globals`, `import sys as s`) gets the same gap, and none of its own wrappers are audited.
- A class body that stores a possible wrapper through `vars()` or `locals()`, or binds a member it pops from them, is a gap on the class.
- An import from the scanned package inside a block of a class body, such as `if` or `try`, is a gap on the class.
- A class that holds and inherits nothing deprecated, passed to a call nested in another, as in `wrap(helper(Plain))`, gives no gap, so a member `helper` adds to it at runtime is not audited.
- A module that deletes globals under a computed key or through `globals().pop(...)`, deletes one from a decorator, a default or a class body, writes or deletes one inside a generator, changes its namespace through a name bound to it (`ns = globals()`), or uses `sys.modules[__name__]` after rebinding `__name__`, gets one gap for the whole module. An `if TYPE_CHECKING:` body never counts.

A gap does not fail the run unless `--strict` is enabled; strict mode exits with status `1` for a recorded gap. Static mode cannot see:

- It cannot resolve wrappers built in loops, in `if` blocks or through `getattr`, `importlib` or `exec`; a loop or branch use of `deprecated` prints an `unrecognized use` gap. A computed `globals()` or `setattr(sys.modules[...])` write leaves every wrapper of that module unresolved.
- It cannot see a proxy built from the private `_DeprecatedProxy` directly.
- It cannot see a deprecated object or configured decorator imported from outside the scanned package.
- A few rare shapes can still give a row the import scan would not, or miss one without a gap: a helper that writes a global under a computed key, a project decorator named `dataclass` that replaces the class, and a class attribute that copies a bound method through an alias of an imported instance. An empty nested class under a replacement proxy can give a gap the import scan does not need. Gaps for namespace changes, export lists and wrapping calls cover only the documented spellings: a second rename or an indirection (another alias, `*args`, a plain copy out of a container such as `old = _registry['old']`, a wrapper input read through a call such as `_registry.get('old')`, a write or deletion made by a sibling module) prints no gap and may leave a stale row. A public name that such a spelling or a `functools` wrapper gives to a private wrapper is missed the same way, so the row keeps the private name and its finding id differs from the import scan's. A lookup that a factory wraps, as in `deprecated(...)(_registry['old'])`, is a gap unless it reads a literal of plain values.

It reads a `target` imported from outside the package as a replacement, even when it holds `None` or a `TargetMode` member. Members inherited from a base class outside the package are a gap. Its `--report-json` table names a replacement by its source text.

See [Static mode](audit/cli.md#static-mode).

### CLI scans are per package, never per file

A single `.py` path is rejected with `File paths are not supported`. A directory holding two or more top-level packages is rejected as well.

Therefore, "scan only the files changed in this commit" is not available. Pass the package directory or an importable name. See [Path formats](audit/cli.md#path-formats).

### The GitHub Action's `install: true` re-pins pyDeprecate

The default installs pyDeprecate from the action's own ref into the job's Python, replacing the version your job already had.

!!! tip "Keep your own pin"

    Set `install: false` when your project pins its own version. See [GitHub Action](audit/ci-integration.md#github-action).

## Missing something you need?

If one of the boundaries above blocks a practical use case, we would like to hear about it. Open an issue on [GitHub Issues](https://github.com/Borda/pyDeprecate/issues) and include:

- the code you are deprecating and what you expect callers to see
- the decorator or proxy call you tried
- your Python and pyDeprecate versions (`pip show pyDeprecate`)

We are happy to discuss the case, and to integrate a change when it fits the design.
