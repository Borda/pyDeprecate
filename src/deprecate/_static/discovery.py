"""Locate the source a static run reads: a package directory, a namespace package or a single module file."""

import importlib
import importlib.util
import inspect
import os
from collections.abc import Iterator, Sequence
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple, Optional, Union

from deprecate._gaps import _NAMESPACE_CHILD, _FoundGap, _GapKind, _nested_files_gap
from deprecate._static.model import _display
from deprecate.audit._scan import _collect_skipped_modules, _is_excluded, _is_regular_child, _namespace_omissions


def _plain_dir_modules(directory: Path, exclude: Sequence[str]) -> Iterator[Path]:
    """Yield the non-dunder Python files a plain-directory scan includes, in filename order.

    Examples:
        >>> from tempfile import TemporaryDirectory
        >>> with TemporaryDirectory() as root:
        ...     directory = Path(root)
        ...     for name in ("later.py", "first.py", "__init__.py", "ignored.py", "notes.txt"):
        ...         (directory / name).touch()
        ...     (directory / "folder.py").mkdir()
        ...     [entry.name for entry in _plain_dir_modules(directory, ("ignored",))]
        ['first.py', 'later.py']

    """
    for entry in sorted(directory.iterdir(), key=lambda ent: ent.name):
        # skip anything that is not a regular ``*.py`` file, and dunder files such as ``__init__.py``
        if not (entry.is_file() and entry.suffix == ".py" and not entry.name.startswith("__")):
            continue
        if not _is_excluded(entry.stem, exclude):
            yield entry


class _StaticSource(NamedTuple):
    """What a ``--static`` path names: a package, a plain directory or a single module file."""

    kind: str  # "package", "plain" or "module"
    name: str
    location: Path
    import_root: Optional[Path]
    #: Every directory of a namespace package, in import-path order; empty for any other source.
    portions: tuple[Path, ...] = ()


def _locate_static(path: str, package_dir: Optional[Path]) -> Union[_StaticSource, str]:
    """Return what *path* names for a ``--static`` read, or the usage error to print (the CLI exits 2).

    A module name is located with :func:`importlib.util.find_spec`, which runs the import system's finders but never the
    package itself; a dotted name is refused, since locating it would import its parent packages.

    Examples:
        >>> source = _locate_static("ignored", Path("src/pkg"))  # a package directory the caller already resolved
        >>> source.kind, source.name, source.import_root.name, source.portions
        ('package', 'pkg', 'src', ())

    """
    if package_dir is not None:
        return _StaticSource("package", package_dir.name, package_dir, package_dir.parent)
    pth = Path(path)
    if pth.is_file():
        if pth.suffix != ".py":
            return f"{path!r} has no Python source for `--static` to read."
        pth = pth.resolve()
        return _StaticSource("module", pth.stem, pth, pth.parent)
    if pth.is_dir():
        if (pth / "__init__.py").is_file():
            pth = pth.resolve()
            return _StaticSource("package", pth.name, pth, pth.parent)
        return _StaticSource("plain", path, pth.resolve(), None)
    return _locate_static_name(path)


def _locate_static_name(path: str) -> Union[_StaticSource, str]:
    """Locate a top-level module name without importing it, refusing names that would import their parents."""
    if "." in path:
        return (
            f"`--static` takes a package directory, a plain directory or a top-level module name; locating {path!r}"
            " would import its parent packages. Pass its directory instead."
        )
    try:
        spec = importlib.util.find_spec(path)
    except (ImportError, ValueError):
        spec = None
    if spec is None:
        return f"No such path or importable module: {path!r}"
    if spec.submodule_search_locations:
        portions = tuple(Path(location) for location in spec.submodule_search_locations)
        # a namespace package has no ``__init__`` (no origin) and may span several directories, each one walked
        namespace = portions if spec.origin is None else ()
        return _StaticSource("package", path, portions[0], portions[0].parent, namespace)
    if spec.origin and spec.origin.endswith(".py"):
        return _StaticSource("module", path, Path(spec.origin), Path(spec.origin).parent)
    return f"{path!r} has no Python source for `--static` to read."


def _package_entries(
    pkg_dir: Path, package: str, gaps: list[_FoundGap], claimed: Optional[set[str]] = None
) -> Iterator[tuple[str, bool]]:
    """Yield ``(name, is_package)`` for the submodules of a package directory, as :func:`pkgutil.iter_modules` does.

    A directory that cannot be listed is a ``module not audited`` gap rather than a package with no submodules. Its
    detail opens with the module names left out, as the import scan's does: ``<package>.*`` for the submodules of
    *package*, ``<package>.<dir>`` for a subdirectory that may hold a package.

    """
    try:
        filenames = sorted(entry.name for entry in os.scandir(pkg_dir))
    except OSError as err:
        gaps.append(
            _FoundGap(_GapKind.MODULE_NOT_AUDITED, f"{package}.*: submodules of {_display(pkg_dir)} not listed: {err}")
        )
        return
    # Earlier portions of the same namespace already own these immediate children.
    yielded = claimed if claimed is not None else set()
    for filename in filenames:
        name = inspect.getmodulename(filename)
        if name == "__init__" or name in yielded:
            continue
        is_package = False
        # a directory entry may be a subpackage: no module suffix, and no dot that would make it an invalid name
        if not name and filename not in yielded and (pkg_dir / filename).is_dir() and "." not in filename:
            try:
                is_package = any(inspect.getmodulename(sub) == "__init__" for sub in os.listdir(pkg_dir / filename))
            except OSError as err:
                sub_dir = _display(pkg_dir / filename)
                gaps.append(
                    _FoundGap(
                        _GapKind.MODULE_NOT_AUDITED, f"{package}.{filename}: submodules of {sub_dir} not listed: {err}"
                    )
                )
                continue
            if not is_package:
                continue
            name = filename
        if name and "." not in name:
            yielded.add(name)
            yield name, is_package


def _shadowed(child: str, portions: Sequence[Path], *, directory: Path, package: str, failed: dict[str, str]) -> bool:
    """Tell whether a portion other than *directory* holds a regular module or package *child*, which import prefers.

    A portion that cannot be checked is recorded in *failed* under ``<package>.*: <portion>``, as the import scan
    records it, and does not count as shadowing; the remaining portions are still checked.

    Examples:
        >>> from tempfile import TemporaryDirectory
        >>> with TemporaryDirectory() as root:
        ...     first, second = Path(root, "first"), Path(root, "second")
        ...     second.mkdir()
        ...     (second / "child.py").touch()
        ...     failed = {}
        ...     _shadowed("child", (first, second), directory=first, package="pkg", failed=failed), failed
        (True, {})

    """
    for other in portions:
        if other == directory:
            continue
        try:
            if _is_regular_child(directory=other, name=child):
                return True
        except OSError as exc:
            failed.setdefault(f"{package}.*: {other}", f"cannot inspect package path: {exc!r}")
    return False


def _walk_package(
    pkg_dir: Path,
    name: str,
    gaps: list[_FoundGap],
    *,
    recursive: bool,
    exclude: Sequence[str],
    top: bool = True,
    portions: Sequence[Path] = (),
    claimed: Optional[set[str]] = None,
) -> Iterator[tuple[str, Optional[Path]]]:
    """Yield ``(module name, source file or None)`` for a package and, when *recursive*, its submodules depth-first.

    *portions* lists every directory of a namespace package whose root is *pkg_dir*; a regular package or module of that
    name in any of them takes the place of a namespace child directory, so it is no omission.

    """
    if top:
        yield name, pkg_dir / "__init__.py" if (pkg_dir / "__init__.py").is_file() else None
    if not recursive:
        return
    # A child folder the search stops in or fails on is reported by the search itself; collecting it keeps it a gap
    # here instead of a bare warning.
    failed: dict[str, str] = {}
    with suppress(OSError), _collect_skipped_modules() as unchecked:
        for missing in _namespace_omissions(directory=pkg_dir, package=name, exclude=exclude):
            # import prefers a regular module or package found in any path entry over a namespace directory
            if not _shadowed(missing.rpartition(".")[2], portions, directory=pkg_dir, package=name, failed=failed):
                gaps.append(_FoundGap(kind=_GapKind.MODULE_NOT_AUDITED, detail=f"{missing}: {_NAMESPACE_CHILD}"))
    # The package listing below records an unreadable package directory itself, in its own words.
    unchecked.pop(f"{name}.*: {pkg_dir}", None)
    for subject, reason in unchecked.items():
        # the child folder the failure is in: the first name below the package (``child`` of ``pkg.child.deep``)
        child = subject.partition(": ")[0][len(name) + 1 :].partition(".")[0]
        # a folder a module of another portion shadows is never imported, so a failure inside it leaves nothing out
        if not _shadowed(child, portions, directory=pkg_dir, package=name, failed=failed):
            gaps.append(_FoundGap(kind=_GapKind.MODULE_NOT_AUDITED, detail=f"{subject}: {reason}"))
    gaps.extend(
        _FoundGap(kind=_GapKind.MODULE_NOT_AUDITED, detail=f"{subject}: {reason}") for subject, reason in failed.items()
    )
    for sub, is_package in _package_entries(pkg_dir, name, gaps, claimed=claimed):
        modname = f"{name}.{sub}"
        if _is_excluded(modname, exclude):
            continue
        if is_package:
            init = pkg_dir / sub / "__init__.py"
            yield modname, init if init.is_file() else None
            yield from _walk_package(pkg_dir / sub, modname, gaps, recursive=True, exclude=exclude, top=False)
        else:
            source = pkg_dir / f"{sub}.py"
            yield modname, source if source.is_file() else None


def _walk_namespace(
    portions: Sequence[Path], name: str, gaps: list[_FoundGap], *, recursive: bool, exclude: Sequence[str]
) -> Iterator[tuple[str, Optional[Path]]]:
    """Yield the submodules of a namespace package across its directories, as the import scan walks ``__path__``.

    The package has no ``__init__`` of its own, so its root is neither read nor a gap; a submodule found in more than
    one directory is taken from the first, as importing it would.

    """
    claimed: set[str] = set()
    for portion in portions:
        # Share only the top-level names. A shadowed package cannot contribute descendants or gaps.
        yield from _walk_package(
            portion, name, gaps, recursive=recursive, exclude=exclude, top=False, portions=portions, claimed=claimed
        )


def _plain_modules(
    directory: Path, exclude: Sequence[str], gaps: list[_FoundGap]
) -> Iterator[tuple[str, Optional[Path]]]:
    """Yield the top-level ``*.py`` modules of a plain directory, as the import scan of one does."""
    for entry in _plain_dir_modules(directory, exclude):
        yield entry.stem, entry
    gap = _nested_files_gap(directory)
    if gap is not None:
        gaps.append(gap)
