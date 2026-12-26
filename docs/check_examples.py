"""Compare the tables in the docs with the source. Standard library only; nothing is imported from ovos_core."""
import ast
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CODE = ROOT / "ovos_core"
SERVICES = CODE / "intent_services"

# SpecMessage members that the code uses, and their topics in ovos-spec-tools
SPEC_TOPICS = {
    "UTTERANCE": "ovos.utterance.handle",
    "UTTERANCE_HANDLED": "ovos.utterance.handled",
    "UTTERANCE_CANCELLED": "ovos.utterance.cancelled",
    "INTENT_MATCHED": "ovos.intent.matched",
    "INTENT_UNMATCHED": "ovos.intent.unmatched",
    "INTENT_HANDLER_START": "ovos.intent.handler.start",
    "INTENT_HANDLER_COMPLETE": "ovos.intent.handler.complete",
    "INTENT_HANDLER_ERROR": "ovos.intent.handler.error",
    "CONVERSE_ACTIVE_LIST": "ovos.converse.active.list",
    "CONVERSE_ACTIVE_LIST_RESPONSE": "ovos.converse.active.list.response",
    "STOP": "ovos.stop",
    "STOP_PING": "ovos.stop.ping",
    "STOP_PONG": "ovos.stop.pong",
    "AUDIO_STOP": "ovos.audio.stop",
}

failures = []
compared = 0


def check(ok, text):
    global compared
    compared += 1
    if not ok:
        failures.append(text)


def tree(path):
    return ast.parse(path.read_text(encoding="utf-8"))


def constant(path, name):
    for node in ast.walk(tree(path)):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            value = node.value
            if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Mult):
                return ast.literal_eval(value.left) * ast.literal_eval(value.right)
            return ast.literal_eval(value)
    raise LookupError(f"{name} is not in {path.name}")


def table(page, first_header):
    """The rows of the table in ``page`` whose first header cell is ``first_header``."""
    rows, inside = [], False
    for line in (ROOT / "docs" / page).read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")] if line.startswith("|") else []
        if not cells:
            inside = False
        elif cells[0] == first_header:
            inside = True
        elif inside and not set(cells[0]) <= set(":- "):
            rows.append(cells)
    if not rows:
        failures.append(f"{page}: no table with the header '{first_header}'")
    return rows


def code(cell):
    return cell.strip("`")


def same(label, documented, actual):
    check(documented == actual, f"{label}: docs only {sorted(documented - actual)}, "
                                f"code only {sorted(actual - documented)}")


def commands_flags_extras():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    same("commands", {(code(r[0]), code(r[1])) for r in table("install-and-run.md", "Command")},
         set(project["scripts"].items()))
    flags = {n.args[0].value for n in ast.walk(tree(CODE / "__main__.py"))
             if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "add_argument"}
    same("flags", {code(r[0]) for r in table("install-and-run.md", "Flag")}, flags)
    same("extras", {code(r[0]) for r in table("install-and-run.md", "Extra")},
         set(project["optional-dependencies"]))
    plugins = {(k, v.split(":")[1]) for k, v in project["entry-points"]["opm.pipeline"].items()}
    same("pipeline plugins", {(code(r[0]), code(r[1])) for r in table("pipeline.md", "Plugin ID")}, plugins)
    names = constant(SERVICES / "service.py", "_PIPELINE_MIGRATION_MAP")
    same("old matcher names", {(code(r[0]), code(r[1])) for r in table("pipeline.md", "Old name")},
         set(names.items()))


def get_calls(path):
    """``(key, default node or None)`` for each ``x.get("key", default)`` in ``path``."""
    for node in ast.walk(tree(path)):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "get" and node.args \
                and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            receiver = ast.unparse(node.func.value)
            yield node.args[0].value, (node.args[1] if len(node.args) > 1 else None), receiver


def configuration():
    files = {"skills.converse.": [SERVICES / "converse_service.py"],
             "skills.fallbacks.": [SERVICES / "fallback_service.py"],
             "skills.stop.": [SERVICES / "stop_service.py"],
             "skills.installer.": [CODE / "skill_installer.py"],
             "skills.": [CODE / "skill_manager.py"],
             "websocket.": [CODE / "skill_manager.py"],
             "context.": [SERVICES / "service.py"],
             "open_data.": [SERVICES / "service.py"]}
    every_file = sorted(CODE.rglob("*.py"))
    constants = {"intents.match_timeout": constant(SERVICES / "service.py", "DEFAULT_MATCH_TIMEOUT"),
                 "intents.match_workers": constant(SERVICES / "service.py", "DEFAULT_MATCH_WORKERS"),
                 "intents.handler_timeout": constant(SERVICES / "dispatcher.py", "DEFAULT_HANDLER_TIMEOUT"),
                 "skills.fallbacks.poll_timeout": constant(SERVICES / "fallback_service.py",
                                                           "DEFAULT_POLL_TIMEOUT")}
    literals = {n.value for f in every_file for n in ast.walk(tree(f))
                if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    documented = set()
    for row in table("configuration.md", "Key"):
        key = code(row[0])
        leaf = key.split(".")[-1]
        documented.update(key.split("."))
        effect = row[-1]
        if "reads this key" not in effect and "ovos-config" not in row[1]:
            check(leaf in literals, f"configuration: the code has no '{leaf}' ({key})")
        if len(row) < 3 or not row[1].startswith("`") or row[1].startswith("`intents."):
            continue
        shown = code(row[1])
        if key in constants:
            check(shown == str(constants[key]), f"configuration: {key} is {constants[key]}, docs say {shown}")
            continue
        prefix = next((p for p in files if key.startswith(p)), None)
        defaults = set()
        for path in files.get(prefix, every_file):
            for name, default, _ in get_calls(path):
                if name != leaf or default is None:
                    continue
                if isinstance(default, ast.Constant):
                    value = default.value
                    defaults.add(str(value).lower() if isinstance(value, bool) else str(value))
                elif isinstance(default, (ast.List, ast.Dict)):
                    defaults.add(ast.unparse(default))
                elif isinstance(default, ast.Attribute):
                    defaults.add(default.attr.lower())
                elif isinstance(default, ast.Name) and default.id.startswith("DEFAULT_"):
                    defaults.add(str(constant(path, default.id)))
        if defaults:
            check(shown in defaults, f"configuration: {key} default in the code is {sorted(defaults)}, "
                                     f"docs say {shown}")
    documented.update(re.findall(r"[a-z_]+", " ".join(
        r[0] for r in table("configuration.md", "Variable"))))
    for path in every_file:
        for name, _, receiver in get_calls(path):
            if re.search(r"Configuration\(\)|config|cfg", receiver):
                check(name in documented or f"`{name}`" in (ROOT / "docs/configuration.md").read_text(),
                      f"configuration: {path.name} reads '{name}', not in configuration.md")


def topic(node):
    """The bus topic of a first argument, with ``<...>`` for each formatted part, or None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(p.value if isinstance(p, ast.Constant) else "<>" for p in node.values)
    if isinstance(node, ast.Attribute):
        inner = node.value if node.attr == "value" else node
        if isinstance(inner, ast.Attribute) and getattr(inner.value, "id", "") == "SpecMessage":
            return SPEC_TOPICS.get(inner.attr, f"unknown SpecMessage.{inner.attr}")
    return None


def bus_messages():
    text = (ROOT / "docs/bus-events.md").read_text(encoding="utf-8") \
        + (ROOT / "docs/architecture.md").read_text(encoding="utf-8")
    documented = {re.sub(r"<[^>]*>", "<>", t) for t in re.findall(r"`([^`\n]+)`", text)}
    found = set()
    for path in sorted(CODE.rglob("*.py")):
        for node in ast.walk(tree(path)):
            if not (isinstance(node, ast.Call) and node.args):
                continue
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            receiver = ast.unparse(node.func.value) if isinstance(node.func, ast.Attribute) else ""
            if name == "Message" or name in ("forward", "reply", "_forward_legacy") \
                    or (name == "on" and receiver.endswith("bus")):
                index = 1 if name == "_forward_legacy" else 0
                value = topic(node.args[index])
                if value and ("." in value or ":" in value or "_context" in value):
                    found.add(value)
    for value in sorted(found):
        check(value in documented, f"bus-events: the code uses '{value}', not in bus-events.md")


def stop_languages():
    locale = SERVICES / "locale"
    rows = table("converse-fallback.md", "Language")
    listed = set()
    for language, directory, stop, global_stop in (r for r in rows if len(r) == 4):
        name = directory.split("`")[1] if "`" in directory else None
        if name is None:
            continue
        listed.add(name)
        for voc, shown in (("stop.voc", stop), ("global_stop.voc", global_stop)):
            exists = (locale / name / voc).is_file()
            check(exists == (shown == "yes"), f"stop languages: {language} {voc} exists={exists}, docs say {shown}")
    present = {p.name for p in locale.iterdir() if p.is_dir()}
    check(present <= listed, f"stop languages: no row for {sorted(present - listed)}")


def installer_fallback_metrics():
    installer = tree(CODE / "skill_installer.py")
    errors = next(n for n in installer.body if isinstance(n, ast.ClassDef) and n.name == "InstallError")
    same("installer errors", {(code(r[0]), code(r[1])) for r in table("skill-installer.md", "Error")},
         {(n.targets[0].id, n.value.value) for n in errors.body if isinstance(n, ast.Assign)})
    page = (ROOT / "docs/skill-installer.md").read_text(encoding="utf-8")
    for name in constant(CODE / "skill_installer.py", "PROTECTED_FLOOR"):
        check(f"`{name}`" in page, f"skill-installer: protected package {name} is not named")
    url = constant(CODE / "skill_installer.py", "DEFAULT_CONSTRAINTS")
    check(url in page, "skill-installer: the default constraints URL differs")

    ranges = {}
    for node in ast.walk(tree(SERVICES / "fallback_service.py")):
        if isinstance(node, ast.FunctionDef) and node.name.startswith("match_"):
            call = next(n for n in ast.walk(node)
                        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "FallbackRange")
            start, stop = (a.value for a in call.args)
            ranges[f"ovos-fallback-pipeline-plugin-{node.name[6:]}"] = f"{start + 1} to {stop}"
    same("fallback ranges", {(code(r[0]), r[1]) for r in table("converse-fallback.md", "Matcher")
                             if "fallback" in r[0]}, set(ranges.items()))

    metrics = {n.value for n in ast.walk(tree(CODE / "_metrics.py"))
               if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.startswith("ovos_") and n.value.endswith("_ms")}
    shown = {code(r[0]) for r in table("performance-metrics.md", "Metric")}
    same("metrics", shown - {"ovos_intent_matching_{family}_seconds"},
         {m[:-3] + "_seconds" for m in metrics})
    family_row = next(r for r in table("performance-metrics.md", "Metric") if "{family}" in r[0])
    for family in constant(CODE / "_metrics.py", "_PIPELINE_FAMILIES"):
        check(f"`{family}`" in family_row[1], f"metrics: family {family} is not named")


for step in (commands_flags_extras, configuration, bus_messages, stop_languages, installer_fallback_metrics):
    step()

for failure in failures:
    print(f"DIFF {failure}")
print(f"compared {compared} items, {len(failures)} differences")
sys.exit(1 if failures else 0)
