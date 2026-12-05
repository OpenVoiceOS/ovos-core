"""Find which installed distributions changed version and drop their modules.

A reload then reads the new code. No bus access; `UpgradeTracker` holds the scan state.
"""
import importlib
import os
import sys
from importlib.metadata import distributions, entry_points
from typing import Dict, FrozenSet, List, Optional, Set

from ovos_plugin_manager.utils import DEPRECATED_ENTRYPOINTS, PluginTypes
from ovos_utils.log import LOG
from packaging.utils import canonicalize_name

#: Modules the runtime is built from. A changed distribution that installs one
#: of these is NOT forgotten: re-importing it leaves running skills instances
#: of a class their module no longer defines. Such a change needs a restart.
PROTECTED_RUNTIME_MODULES = frozenset({
    "ovos_core",
    "ovos_bus_client",
    "ovos_config",
    "ovos_plugin_manager",
    "ovos_utils",
    "ovos_workshop",
})


def live_runtime_modules() -> FrozenSet[str]:
    """Top-level packages already imported, plus `PROTECTED_RUNTIME_MODULES`.

    Importing this module pulls in more runtime packages than the named six
    (``padacioso``, ``langcodes``, ``combo_lock``...) and a live manager holds
    objects from them, so everything imported at start is protected too.

    A snapshot: a module a skill imports after start stays evictable.
    """
    imported = {name.split(".", 1)[0] for name in list(sys.modules)}
    return frozenset(PROTECTED_RUNTIME_MODULES | {
        name for name in imported if name and name.isidentifier()
        and not name.startswith("_")
    })


def declared_skill_versions() -> Dict[str, str]:
    """Entry point name to distribution version, read from metadata without importing.

    A skill whose metadata cannot be read is left out.
    """
    versions: Dict[str, str] = {}
    try:
        groups = [PluginTypes.SKILL.value]
        groups += [old for old, new in DEPRECATED_ENTRYPOINTS.items()
                   if new == PluginTypes.SKILL.value]
        for group in groups:
            for point in entry_points(group=group):
                dist = getattr(point, "dist", None)
                version = getattr(dist, "version", None)
                if version:
                    versions[point.name] = version
    except Exception:
        LOG.exception("Could not read the declared skill versions")
    return versions


def installed_distributions() -> Optional[Dict[str, str]]:
    """Normalized distribution name to version, or None if the scan failed.

    None is not an empty dict: treating a failed scan as empty would record
    a post-upgrade baseline and forget nothing. File lists are not read
    here (a RECORD parse per package); `UpgradeTracker.modules_of` reads them for the
    changed distributions.
    """
    versions: Dict[str, str] = {}
    try:
        for dist in distributions():
            name = (dist.metadata["Name"] if dist.metadata else None) or ""
            version = dist.version
            key = canonicalize_name(name.strip())
            # FIRST wins: a name installed twice (a venv layered over the
            # image's) is returned twice, and `distributions()` walks
            # sys.path in order, so the first copy is the one imported.
            if key and version and key not in versions:
                versions[key] = str(version)
    except Exception:
        LOG.exception("Could not read the installed distributions")
        return None
    return versions


def modules_to_forget(owned: Set[str], top_levels: Set[str],
                       files: Set[str]) -> Set[str]:
    """The cached modules an upgrade of one distribution should drop.

    Ownership is per module, not by name prefix: distributions can install
    under one package, and a prefix match forgets the other's code. A cached
    child of an owned package is dropped only if its file is one this
    distribution installed, or if it has no file (runtime-created or a
    namespace portion).

    A parent with a retained child is kept: Python binds a submodule onto
    its parent only on import, so a re-imported parent would lose the
    binding to a child still cached.

    Without a file list, falls back to the top-level rule.
    """
    cached = list(sys.modules.items())
    doomed: Set[str] = set()
    if owned:
        for module_name, module in cached:
            if module_name in owned:
                doomed.add(module_name)
                continue
            if not any(module_name.startswith(f"{m}.") for m in owned):
                continue
            path = getattr(module, "__file__", None)
            if path is None:
                doomed.add(module_name)
            elif isinstance(path, (str, os.PathLike)) \
                    and os.path.realpath(path) in files:
                doomed.add(module_name)
    else:
        doomed = {module_name for module_name, _ in cached
                  if module_name in top_levels
                  or any(module_name.startswith(f"{m}.") for m in top_levels)}

    names = [module_name for module_name, _ in cached]
    changed = True
    while changed:
        changed = False
        for parent in sorted(doomed):
            if any(child.startswith(f"{parent}.") and child not in doomed
                   for child in names):
                doomed.discard(parent)
                changed = True
    return doomed


def declared_skill_plugins() -> Optional[Set[str]]:
    """Declared skill entry point names, read without importing.

    `find_skill_plugins()` swallows import errors, so an empty result may
    mean "uninstalled" or "would not import"; only metadata tells them
    apart. None means the metadata could not be read ("cannot tell").
    """
    try:
        groups = [PluginTypes.SKILL.value]
        groups += [old for old, new in DEPRECATED_ENTRYPOINTS.items()
                   if new == PluginTypes.SKILL.value]
        declared = set()
        for group in groups:
            declared.update(point.name for point in entry_points(group=group))
        return declared
    except Exception:
        LOG.exception("Could not read the declared skill entry points")
        return None


class UpgradeTracker:
    """Scan state for upgraded dependencies of plugin skills."""

    def __init__(self) -> None:
        # Taken BEFORE discovery: find_skill_plugins() imports the skills and
        # their libraries, which a later snapshot would protect from refresh.
        self._protected_modules = live_runtime_modules()
        # Every installed distribution's version as of the last installer run.
        # Read at the first skill load, not here: the scan costs ~0.25s. None
        # until a scan succeeded; an empty dict is a valid reading.
        self._distribution_versions: Optional[Dict[str, str]] = None
        #: dotted modules each distribution ships, filled by modules_of
        self._distribution_owned: Dict[str, Set[str]] = {}
        #: resolved file paths each distribution ships, filled by modules_of
        self._distribution_files: Dict[str, Set[str]] = {}

    def set_baseline(self) -> None:
        """Record the installed versions once, for the next installer run to compare with."""
        if self._distribution_versions is None:
            self._distribution_versions = installed_distributions()

    def modules_of(self, names: Set[str]) -> Dict[str, Set[str]]:
        """The top-level modules each named distribution installs, in one pass.

        Uses ``top_level.txt``, else the first path component of the recorded
        files. A distribution that cannot be read is left out. Also fills
        `_distribution_owned` and `_distribution_files`. Imports nothing.
        """
        found: Dict[str, Set[str]] = {}
        if not names:
            return found
        try:
            for dist in distributions():
                raw = (dist.metadata["Name"] if dist.metadata else None) or ""
                name = canonicalize_name(raw.strip())
                if name not in names or name in found:
                    continue
                modules: Set[str] = set()
                try:
                    declared = dist.read_text("top_level.txt") or ""
                    modules.update(line.strip() for line in declared.splitlines() if line.strip())
                    if not modules:
                        for path in dist.files or []:
                            head = str(path).split("/")[0]
                            if head and not head.endswith((".dist-info", ".egg-info", ".pth")):
                                if head.endswith(".py"):
                                    head = head[:-3]
                                elif head.endswith((".so", ".pyd")):
                                    head = head.split(".", 1)[0]
                                modules.add(head)
                except Exception:
                    # left out on purpose: the caller then retries it next install
                    LOG.debug(f"Could not read the modules of {name}")
                    continue
                # dotted modules, not top levels: two distributions can share a
                # namespace, and evicting the top level would forget the other's code
                owned: Set[str] = set()
                files: Set[str] = set()
                try:
                    for path in dist.files or []:
                        parts = [part for part in str(path).split("/") if part]
                        if not parts or parts[0].endswith(
                                (".dist-info", ".egg-info", ".pth")):
                            continue
                        if parts[-1].endswith(".py"):
                            parts[-1] = parts[-1][:-3]
                        elif parts[-1].endswith((".so", ".pyd")):
                            # extension module: `name.cpython-313-x86_64-linux-gnu.so`
                            parts[-1] = parts[-1].split(".", 1)[0]
                        else:
                            continue
                        try:
                            files.add(os.path.realpath(dist.locate_file(path)))
                        except Exception:
                            pass
                        if parts[-1] == "__init__":
                            parts.pop()
                        if parts and all(part.isidentifier() for part in parts):
                            owned.add(".".join(parts))
                except Exception:
                    LOG.debug(f"Could not read the file list of {name}")
                found[name] = {m for m in modules if m and m.isidentifier()}
                self._distribution_owned[name] = owned
                self._distribution_files[name] = files
        except Exception:
            LOG.exception("Could not read the modules of the changed distributions")
        return found

    def forget_upgraded_dependencies(self) -> List[str]:
        """Drop the modules of upgraded dependencies from the import cache.

        An upgrade replaces what a skill requires too. `sys.modules` keeps the
        old library, so skills reloaded afterwards are built against it, and
        one needing a symbol only the new version has cannot import.
        `_protected_modules` are never forgotten.

        Returns the distributions whose modules were forgotten.
        """
        previous = self._distribution_versions
        current = installed_distributions()
        if current is None:
            # keep the baseline rather than replace it with a guess
            return []
        if previous is None:
            self._distribution_versions = current
            return []
        changed = {name for name, version in current.items()
                   if name in previous and previous[name] != version}
        if not changed:
            self._distribution_versions = current
            return []
        installs = self.modules_of(changed)
        # a distribution whose modules could not be read keeps its old version,
        # so the next install retries it
        self._distribution_versions = {
            name: (version if name not in changed or name in installs
                   else previous.get(name, version))
            for name, version in current.items()
        }
        forgotten: List[str] = []
        for name in sorted(changed):
            modules = {module for module in installs.get(name, set())
                       if module not in self._protected_modules}
            if not modules:
                continue
            owned = {m for m in self._distribution_owned.get(name) or set()
                     if m.split(".")[0] in modules}
            doomed = modules_to_forget(
                owned, modules, self._distribution_files.get(name) or set())
            for cached in doomed:
                sys.modules.pop(cached, None)
            if doomed:
                forgotten.append(name)
                LOG.info(f"{name} changed {previous[name]} -> {current[name]}; "
                         "forgetting its modules so reloads read the new code")
        if forgotten:
            importlib.invalidate_caches()
        return forgotten
