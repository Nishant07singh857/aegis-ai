# backend/tests/unit/test_phase41_3d_dormant_pruning.py
"""
Phase 41 Batch 3D — dormant/dead pruning guards.

- M-8: the superseded second-director stack (ObserverDirector,
  POVSelector, SafetyController, PlaybookManager) is KEPT for
  reference/tests by decision, but no production module under
  ``backend/app`` may import it. The only permitted crossings are
  ``CinematicController`` (not part of the stack), which the dormant
  orchestrator constructs, and its ``cinematic_controller``
  submodule. Construction in the orchestrator is separately pinned
  by ``test_integrity_dormant_layer.py`` (H33).

  Phase 42 (closing the §6 guard hole recorded in
  ``docs/PHASE41_FINAL_LEDGER.md``): the AST guard also catches the
  package-import and dynamic-import evasion forms that previously
  slipped past it — ``from app.agents import observer_agents``
  (absolute and relative), trailing components after a superseded
  module (``...observer_agents.director_ai.sub``), and literal
  dynamic imports (``importlib.import_module`` / ``__import__``,
  positional or keyword arguments, including aliased imports,
  alias bindings via assignment / annotated assignment / tuple
  unpacking / walrus / literal-container subscript calls,
  ``functools.partial`` and ``map`` over literal names, and names
  folded from constant concatenation, constant f-string
  interpolation, ``%``-formatting, ``str.format``/``format_map``,
  literal ``join``/``chr``/bytes-decode/slicing), relative names
  with a literal/``__package__`` package, and ``__import__``
  ``fromlist``/``level``. It likewise catches literal
  ``spec_from_file_location`` / file-loader / ``find_spec`` /
  ``runpy`` names and paths, literal ``sys.modules[...]`` /
  ``.get`` / ``.pop`` / ``.setdefault`` keys, literal
  ``getattr``/``__getattribute__``/``operator.attrgetter`` access
  to a superseded symbol, ``vars(...)``/``__dict__`` subscripting
  by a superseded name, and attribute access to the
  ``observer_agents`` package itself unless the chain continues
  only to ``CinematicController``/``cinematic_controller`` (so
  split chains like ``oa = a.observer_agents; oa.director_ai``
  are caught at the first step, and tainted-name
  ``getattr(oa, "director_ai")`` is caught too).

  Honest remaining hole (static analysis limit, pinned by the
  allowed-form tests below): a dynamic import whose module name is
  NOT statically literal — built from a variable, config/env
  value, or a non-constant interpolation/join — cannot be caught
  here. Neither can literal primitives that hide the name inside
  another execution/deserialisation layer: ``eval``/``exec``/
  ``compile`` code strings, ``pickle`` payloads, subprocess
  ``python -c`` strings, ``spec_from_file_location`` with a
  computed path, or aliasing the import function through
  ``globals()``/dict mutation, class/instance attribute storage,
  or higher-order calls other than ``partial``/``map``. The
  existing non-literal dynamic imports in the tree (``app/ml``,
  ``app/vision`` lazy loaders) name no superseded module; if one
  ever did via a computed name, this guard would not see it. Any
  ``observer_agents`` path component is treated as the superseded
  package (the pre-existing semantics), so a future unrelated
  package of that name would need a guard update.
- M-9: ContentPublisher never publishes — jobs are recorded as
  ``not_implemented``, pending is honestly zero, and the
  orchestrator does not construct it.
- L-16: XTTSTrainer carries its dormant/not-wired label and no
  hardcoded developer-machine path.
"""

import ast
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]
APP_ROOT = BACKEND_ROOT / "app"
OBSERVER_AGENTS_DIR = APP_ROOT / "agents" / "observer_agents"

SUPERSEDED_MODULES = {
    "director_ai",
    "pov_selector",
    "safety_controller",
    "playbook_manager",
}
SUPERSEDED_SYMBOLS = {
    "ObserverDirector",
    "POVSelector",
    "SafetyController",
    "PlaybookManager",
}


def _production_python_files():
    for path in sorted(APP_ROOT.rglob("*.py")):
        if OBSERVER_AGENTS_DIR in path.parents:
            continue  # the stack itself + its package __init__
        yield path


# The only names allowed to cross the observer_agents boundary:
# CinematicController is not part of the superseded stack.
ALLOWED_OBSERVER_EXPORT = "CinematicController"
ALLOWED_OBSERVER_SUBMODULE = "cinematic_controller"


def _is_forbidden_module_path(parts):
    """True if importing the dotted module ``parts`` crosses into the
    superseded stack. The package itself and every submodule except
    ``cinematic_controller`` are forbidden, however deep the path
    continues past them. NOTE: bare ``director_ai`` is NOT banned —
    ``app.intelligence.director_ai`` is a different, live module.
    Only the observer_agents stack is superseded."""
    if "observer_agents" not in parts:
        return False
    tail = parts[parts.index("observer_agents") + 1 :]
    return not tail or tail[0] != ALLOWED_OBSERVER_SUBMODULE


def _fold_literal_int(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        value = _fold_literal_int(node.operand)
        return -value if value is not None else None
    return None


def _fold_literal_str(node, env):
    """Fold a statically literal string expression, else None.

    Covers plain literals, ``"a" + "b"`` concatenation, f-strings
    whose interpolations are themselves literal (or
    ``__name__``/``__package__`` from ``env``), ``%``-formatting and
    ``str.format``/``format_map`` over literal operands, literal
    ``join``/``chr``/bytes-``decode``/``str(...)``, and literal
    slicing/indexing. Anything else (variables, config/env values,
    non-constant interpolation) is not literal and returns None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(
        node.op, (ast.Add, ast.Mod)
    ):
        left = _fold_literal_str(node.left, env)
        if left is None:
            return None
        if isinstance(node.op, ast.Add):
            right = _fold_literal_str(node.right, env)
            return left + right if right is not None else None
        # "%s.%s" % ("a", "b") / "%s" % "a"
        if isinstance(node.right, ast.Tuple):
            values = [_fold_literal_str(elt, env) for elt in node.right.elts]
            if any(value is None for value in values):
                return None
            operands = tuple(values)
        else:
            single = _fold_literal_str(node.right, env)
            if single is None:
                return None
            operands = single
        try:
            return left % operands
        except (TypeError, ValueError):
            return None
    if isinstance(node, ast.JoinedStr):
        chunks = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(
                value.value, str
            ):
                chunks.append(value.value)
            elif isinstance(value, ast.FormattedValue):
                inner = _fold_literal_str(value.value, env)
                if inner is None and isinstance(
                    value.value, ast.Constant
                ):
                    inner = str(value.value.value)
                if inner is None or value.conversion != -1:
                    return None
                if value.format_spec is not None:
                    spec = _fold_literal_str(value.format_spec, env)
                    if spec is None:
                        return None
                    try:
                        inner = format(inner, spec)
                    except (TypeError, ValueError):
                        return None
                chunks.append(inner)
            else:
                return None
        return "".join(chunks)
    if isinstance(node, ast.Subscript):
        base = _fold_literal_str(node.value, env)
        if base is None:
            return None
        if isinstance(node.slice, ast.Slice):
            bounds = []
            for bound in (node.slice.lower, node.slice.upper,
                          node.slice.step):
                if bound is None:
                    bounds.append(None)
                else:
                    folded = _fold_literal_int(bound)
                    if folded is None:
                        return None
                    bounds.append(folded)
            return base[slice(*bounds)]
        index = _fold_literal_int(node.slice)
        if index is not None and -len(base) <= index < len(base):
            return base[index]
        return None
    if isinstance(node, ast.Call) and not node.keywords:
        func = node.func
        if isinstance(func, ast.Name) and len(node.args) == 1:
            if func.id == "chr":
                code = _fold_literal_int(node.args[0])
                if code is not None and 0 <= code <= 0x10FFFF:
                    return chr(code)
                return None
            if func.id == "str":
                return _fold_literal_str(node.args[0], env)
            return None
        if isinstance(func, ast.Attribute):
            receiver = _fold_literal_str(func.value, env)
            if func.attr == "format" and receiver is not None:
                values = [_fold_literal_str(arg, env) for arg in node.args]
                if any(value is None for value in values):
                    return None
                try:
                    return receiver.format(*values)
                except (IndexError, KeyError, ValueError):
                    return None
            if func.attr == "format_map" and receiver is not None:
                if len(node.args) == 1 and isinstance(
                    node.args[0], ast.Dict
                ):
                    mapping = {}
                    for key_node, value_node in zip(
                        node.args[0].keys, node.args[0].values
                    ):
                        key = (
                            _fold_literal_str(key_node, env)
                            if key_node is not None
                            else None
                        )
                        value = _fold_literal_str(value_node, env)
                        if key is None or value is None:
                            return None
                        mapping[key] = value
                    try:
                        return receiver.format_map(mapping)
                    except (KeyError, ValueError):
                        return None
                return None
            if func.attr == "join" and receiver is not None:
                if len(node.args) != 1:
                    return None
                arg = node.args[0]
                if isinstance(arg, (ast.List, ast.Tuple)):
                    parts = [_fold_literal_str(elt, env)
                             for elt in arg.elts]
                    if any(part is None for part in parts):
                        return None
                    return receiver.join(parts)
                single = _fold_literal_str(arg, env)
                return receiver.join(single) if single is not None else None
            if func.attr == "decode" and len(node.args) <= 1:
                raw = None
                if isinstance(func.value, ast.Constant) and isinstance(
                    func.value.value, bytes
                ):
                    raw = func.value.value
                elif (
                    isinstance(func.value, ast.Call)
                    and isinstance(func.value.func, ast.Name)
                    and func.value.func.id == "bytes"
                    and len(func.value.args) == 1
                    and isinstance(func.value.args[0], (ast.List,
                                                         ast.Tuple))
                ):
                    codes = [_fold_literal_int(elt)
                             for elt in func.value.args[0].elts]
                    if all(code is not None and 0 <= code <= 255
                           for code in codes):
                        raw = bytes(codes)
                if raw is None:
                    return None
                encoding = (
                    _fold_literal_str(node.args[0], env)
                    if node.args
                    else "utf-8"
                )
                if encoding is None:
                    return None
                try:
                    return raw.decode(encoding)
                except (LookupError, UnicodeDecodeError):
                    return None
    if isinstance(node, ast.Call) and node.keywords:
        # "{name}".format(name="observer_agents")
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "format":
            receiver = _fold_literal_str(func.value, env)
            if receiver is None or node.args:
                return None
            mapping = {}
            for keyword in node.keywords:
                if keyword.arg is None:
                    return None
                value = _fold_literal_str(keyword.value, env)
                if value is None:
                    return None
                mapping[keyword.arg] = value
            try:
                return receiver.format(**mapping)
            except (IndexError, KeyError, ValueError):
                return None
    return None


def _fold_literal_str_list(node, env):
    if isinstance(node, (ast.List, ast.Tuple)):
        values = [_fold_literal_str(elt, env) for elt in node.elts]
        if all(value is not None for value in values):
            return values
    return None


def _dynamic_name_parts(name, package):
    """Resolve a dynamic-import name (possibly relative, leading
    dots) against a literal package string, if one was given."""
    stripped = name.lstrip(".")
    dots = len(name) - len(stripped)
    parts = tuple(stripped.split(".")) if stripped else ()
    if dots and package:
        base = tuple(package.split("."))
        if dots > 1:
            base = base[: -(dots - 1)] if dots - 1 <= len(base) else ()
        return base + parts
    return parts


# Callable kinds whose literal arguments can reach the superseded
# stack, recognised by name/attribute regardless of receiver (a
# literal superseded name passed to anything called e.g.
# ``import_module`` is exactly what this guard exists to stop).
_CALLABLE_KINDS = {
    "import_module",
    "__import__",
    "getattr",
    "attrgetter",
    "spec_from_file_location",
    "find_spec",
    "run_module",
    "run_path",
    "vars",
    "partial",
    "map",
}
_LOADER_KINDS = {
    "SourceFileLoader",
    "SourcelessFileLoader",
    "ExtensionFileLoader",
}
_DEFAULT_CALLABLE_NAMES = {"__import__", "getattr", "vars", "map"}


def _attribute_chain(node):
    """(base_node, [attr, ...]) for an attribute chain, outermost
    first-component order: ``a.b.c`` -> (Name a, ["b", "c"])."""
    chain = []
    cursor = node
    while isinstance(cursor, ast.Attribute):
        chain.append(cursor.attr)
        cursor = cursor.value
    chain.reverse()
    return cursor, chain


def _m8_violations_in_source(source, *, current_package=(), current_module=None):
    """Return M-8 violations in one module's source, as
    ``"line N: ..."`` strings. ``current_package``/``current_module``
    are the dotted-name parts of the file being scanned, used to
    resolve relative imports and ``__package__``/``__name__``."""
    if current_module is None:
        current_module = current_package
    env = {
        "__package__": ".".join(current_package),
        "__name__": ".".join(current_module),
    }
    tree = ast.parse(source)
    violations = []
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    # --- alias tracking -------------------------------------------------
    # alias_map: local name -> callable kind, for bindings like
    # ``from builtins import __import__ as imp``, ``imp = __import__``,
    # tuple unpacking, annotated assignment and walrus bindings.
    alias_map = {}
    modules_names = set()  # names bound to sys.modules
    bindings = []  # (target_name, value_node)

    def record_binding(target, value):
        if isinstance(target, ast.Name):
            bindings.append((target.id, value))
        elif isinstance(target, (ast.Tuple, ast.List)):
            if isinstance(value, (ast.Tuple, ast.List)) and len(
                target.elts
            ) == len(value.elts):
                for sub_target, sub_value in zip(target.elts, value.elts):
                    record_binding(sub_target, sub_value)
            else:
                for sub_target in target.elts:
                    record_binding(sub_target, value)

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                bound = alias.asname or alias.name
                if alias.name in _CALLABLE_KINDS or (
                    alias.name in _LOADER_KINDS
                ):
                    alias_map[bound] = (
                        "loader"
                        if alias.name in _LOADER_KINDS
                        else alias.name
                    )
                if node.module == "sys" and alias.name == "modules":
                    modules_names.add(bound)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                record_binding(target, node.value)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            record_binding(node.target, node.value)
        elif isinstance(node, ast.NamedExpr):
            record_binding(node.target, node.value)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            if isinstance(node.iter, (ast.List, ast.Tuple)):
                for element in node.iter.elts:
                    record_binding(node.target, element)

    def canonical_kind(node):
        """Callable kind an expression evaluates to, if statically
        recognisable: plain/aliased names, attribute access,
        literal-container subscript (``[importlib.import_module][0]``,
        ``{"f": __import__}["f"]``, ``__builtins__["__import__"]``,
        ``globals()["getattr"]``), ``getattr(x, "import_module")``,
        walrus, and conditional/boolean branches."""
        if isinstance(node, ast.Name):
            if node.id in alias_map:
                return alias_map[node.id]
            return node.id if node.id in _DEFAULT_CALLABLE_NAMES else None
        if isinstance(node, ast.Attribute):
            if node.attr in _CALLABLE_KINDS:
                return node.attr
            return "loader" if node.attr in _LOADER_KINDS else None
        if isinstance(node, ast.NamedExpr):
            return canonical_kind(node.value)
        if isinstance(node, ast.IfExp):
            return canonical_kind(node.body) or canonical_kind(node.orelse)
        if isinstance(node, ast.BoolOp):
            for value in node.values:
                kind = canonical_kind(value)
                if kind:
                    return kind
            return None
        if isinstance(node, ast.Subscript):
            key = _fold_literal_str(node.slice, env)
            index = _fold_literal_int(node.slice)
            container = node.value
            if isinstance(container, (ast.List, ast.Tuple)):
                if index is not None and -len(container.elts) <= index < len(
                    container.elts
                ):
                    return canonical_kind(container.elts[index])
                return None
            if isinstance(container, ast.Dict):
                for key_node, value_node in zip(
                    container.keys, container.values
                ):
                    if (
                        key_node is not None
                        and key is not None
                        and _fold_literal_str(key_node, env) == key
                    ):
                        return canonical_kind(value_node)
                return None
            if key in _CALLABLE_KINDS or key in _LOADER_KINDS:
                if isinstance(container, ast.Name) and (
                    container.id == "__builtins__"
                ):
                    return "loader" if key in _LOADER_KINDS else key
                if isinstance(container, ast.Attribute) and (
                    container.attr == "__builtins__"
                ):
                    return "loader" if key in _LOADER_KINDS else key
                if isinstance(container, ast.Call) and (
                    canonical_kind(container.func) == "vars"
                    or (
                        isinstance(container.func, ast.Name)
                        and container.func.id in ("globals", "locals")
                    )
                ):
                    return "loader" if key in _LOADER_KINDS else key
            return None
        if isinstance(node, ast.Call) and canonical_kind(node.func) == (
            "getattr"
        ):
            attr_node = _arg_or_keyword(node, 1, "name")
            attr = (
                _fold_literal_str(attr_node, env)
                if attr_node is not None
                else None
            )
            if attr in _CALLABLE_KINDS:
                return attr
            return "loader" if attr in _LOADER_KINDS else None
        return None

    def is_modules_expr(node):
        if isinstance(node, ast.Name):
            return node.id in modules_names
        return isinstance(node, ast.Attribute) and node.attr == "modules"

    # Fixpoint: aliases of aliases, in any source order.
    changed = True
    while changed:
        changed = False
        for name, value in bindings:
            if name not in alias_map:
                kind = canonical_kind(value)
                if kind:
                    alias_map[name] = kind
                    changed = True
            if name not in modules_names and is_modules_expr(value):
                modules_names.add(name)
                changed = True

    # --- taint: names bound to the observer_agents package/module --
    def expr_taints(node):
        for sub in ast.walk(node):
            if isinstance(sub, ast.Attribute):
                _, chain = _attribute_chain(sub)
                if "observer_agents" in chain:
                    tail = chain[chain.index("observer_agents") + 1 :]
                    if not tail or tail[0] in (
                        SUPERSEDED_MODULES | SUPERSEDED_SYMBOLS
                    ):
                        return True
            elif isinstance(sub, ast.Call):
                kind = canonical_kind(sub.func)
                if kind == "getattr":
                    attr_node = _arg_or_keyword(sub, 1, "name")
                    attr = (
                        _fold_literal_str(attr_node, env)
                        if attr_node is not None
                        else None
                    )
                    if attr == "observer_agents" or (
                        attr in SUPERSEDED_MODULES
                    ):
                        return True
                elif kind in ("import_module", "__import__"):
                    name_node = _arg_or_keyword(sub, 0, "name")
                    name = (
                        _fold_literal_str(name_node, env)
                        if name_node is not None
                        else None
                    )
                    if name is not None and _is_forbidden_module_path(
                        _dynamic_name_parts(name, None)
                    ):
                        return True
            elif isinstance(sub, ast.Name) and sub.id in tainted_names:
                return True
        return False

    tainted_names = set()
    changed = True
    while changed:
        changed = False
        for name, value in bindings:
            if name not in tainted_names and expr_taints(value):
                tainted_names.add(name)
                changed = True

    def check_dynamic_name(node, name, package=None, fromlist=None,
                           resolved_parts=None):
        parts = (
            resolved_parts
            if resolved_parts is not None
            else _dynamic_name_parts(name, package)
        )
        if _is_forbidden_module_path(parts):
            violations.append(
                f"line {node.lineno}: dynamic import of {name!r}"
            )
            return
        for item in fromlist or []:
            if _is_forbidden_module_path(parts + (item,)) or (
                item in SUPERSEDED_SYMBOLS
                and "observer_agents" in parts
            ):
                violations.append(
                    f"line {node.lineno}: dynamic import of "
                    f"{name!r} fromlist {item!r}"
                )

    def check_literal_name_or_path(node, literal, what):
        if _is_forbidden_module_path(tuple(literal.split("."))):
            violations.append(
                f"line {node.lineno}: {what}({literal!r}, ...)"
            )
            return True
        components = literal.replace("\\", "/").split("/")
        if "observer_agents" in components:
            idx = components.index("observer_agents")
            following = components[idx + 1 :]
            stem = following[0].removesuffix(".py") if following else ""
            if stem != ALLOWED_OBSERVER_SUBMODULE:
                violations.append(
                    f"line {node.lineno}: {what} path {literal!r}"
                )
                return True
        return False

    def check_import_call(node, kind, args, keywords):
        """args/keywords: already-extracted argument nodes for an
        import_module/__import__ call (also used for partial/map)."""

        def pick(index, name):
            if name in keywords:
                return keywords[name]
            return args[index] if index < len(args) else None

        name_node = pick(0, "name")
        name = (
            _fold_literal_str(name_node, env)
            if name_node is not None
            else None
        )
        if name is None:
            return
        package = None
        fromlist = None
        resolved_parts = None
        if kind == "import_module":
            package_node = pick(1, "package")
            if package_node is not None:
                package = _fold_literal_str(package_node, env)
        else:  # __import__(name, globals, locals, fromlist, level)
            fromlist_node = pick(3, "fromlist")
            if fromlist_node is not None:
                fromlist = _fold_literal_str_list(fromlist_node, env)
            level_node = pick(4, "level")
            level = (
                _fold_literal_int(level_node)
                if level_node is not None
                else None
            )
            if level and not name.startswith("."):
                base = current_package
                if level > 1:
                    keep = len(base) - (level - 1)
                    base = base[:keep] if keep > 0 else ()
                resolved_parts = base + tuple(name.split("."))
        check_dynamic_name(node, name, package, fromlist, resolved_parts)

    def check_getattr_call(node, args, keywords):
        def pick(index, name):
            if name in keywords:
                return keywords[name]
            return args[index] if index < len(args) else None

        attr_node = pick(1, "name")
        attr = (
            _fold_literal_str(attr_node, env)
            if attr_node is not None
            else None
        )
        if attr is None:
            return
        receiver = pick(0, "object")
        receiver_tainted = receiver is not None and (
            expr_taints(receiver)
            or (
                isinstance(receiver, ast.Name)
                and receiver.id in tainted_names
            )
        )
        if (
            attr in SUPERSEDED_SYMBOLS
            or attr == "observer_agents"
            or (attr in SUPERSEDED_MODULES and receiver_tainted)
        ):
            violations.append(
                f"line {node.lineno}: getattr(..., {attr!r})"
            )

    attribute_lines = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden_module_path(tuple(alias.name.split("."))):
                    violations.append(
                        f"line {node.lineno}: import {alias.name}"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = current_package
                if node.level > 1:
                    keep = len(base) - (node.level - 1)
                    base = base[:keep] if keep > 0 else ()
                module_parts = base + (
                    tuple(node.module.split(".")) if node.module else ()
                )
            else:
                module_parts = (
                    tuple(node.module.split(".")) if node.module else ()
                )
            for alias in node.names:
                if "observer_agents" in module_parts:
                    tail = module_parts[
                        module_parts.index("observer_agents") + 1 :
                    ]
                    if not tail:
                        # Only CinematicController may cross this
                        # boundary; it is not part of the stack.
                        # Superseded submodules/symbols, ``*`` and
                        # everything else are forbidden.
                        if alias.name != ALLOWED_OBSERVER_EXPORT:
                            violations.append(
                                f"line {node.lineno}: from "
                                f"{'.'.join(module_parts)} import "
                                f"{alias.name}"
                            )
                    elif tail[0] == ALLOWED_OBSERVER_SUBMODULE:
                        if alias.name in SUPERSEDED_SYMBOLS:
                            violations.append(
                                f"line {node.lineno}: from "
                                f"{'.'.join(module_parts)} import "
                                f"{alias.name}"
                            )
                    else:
                        violations.append(
                            f"line {node.lineno}: from "
                            f"{'.'.join(module_parts)} import "
                            f"{alias.name}"
                        )
                elif alias.name == "observer_agents":
                    # ``from <package> import observer_agents`` —
                    # importing the superseded package itself as a
                    # submodule (the pre-Phase-42 guard hole).
                    violations.append(
                        f"line {node.lineno}: from "
                        f"{'.'.join(module_parts) or '.'} import "
                        "observer_agents"
                    )
        elif isinstance(node, ast.Call):
            func = node.func
            kind = canonical_kind(func)
            keywords = {
                kw.arg: kw.value for kw in node.keywords if kw.arg
            }
            if kind in ("import_module", "__import__"):
                check_import_call(node, kind, node.args, keywords)
            elif kind == "getattr":
                check_getattr_call(node, node.args, keywords)
            elif kind in ("spec_from_file_location", "loader"):
                what = (
                    "spec_from_file_location"
                    if kind == "spec_from_file_location"
                    else "file loader"
                )
                seen_arg_ids = set()
                for index, kw_name in (
                    (0, "name"),
                    (1, "location"),
                    (1, "path"),
                ):
                    arg_node = _arg_or_keyword(node, index, kw_name)
                    if arg_node is None or id(arg_node) in seen_arg_ids:
                        continue
                    seen_arg_ids.add(id(arg_node))
                    literal = (
                        _fold_literal_str(arg_node, env)
                        if arg_node is not None
                        else None
                    )
                    if literal is not None:
                        check_literal_name_or_path(node, literal, what)
            elif kind in ("find_spec", "run_module", "run_path"):
                name_node = _arg_or_keyword(
                    node, 0, "path" if kind == "run_path" else "name"
                )
                literal = (
                    _fold_literal_str(name_node, env)
                    if name_node is not None
                    else None
                )
                if literal is not None:
                    if kind == "find_spec":
                        package_node = _arg_or_keyword(node, 1, "package")
                        package = (
                            _fold_literal_str(package_node, env)
                            if package_node is not None
                            else None
                        )
                        if _is_forbidden_module_path(
                            _dynamic_name_parts(literal, package)
                        ):
                            violations.append(
                                f"line {node.lineno}: "
                                f"find_spec({literal!r}, ...)"
                            )
                    else:
                        check_literal_name_or_path(node, literal, kind)
            elif kind == "attrgetter":
                for arg in node.args:
                    literal = _fold_literal_str(arg, env)
                    if literal is None:
                        continue
                    parts = tuple(literal.split("."))
                    if any(part in SUPERSEDED_SYMBOLS for part in parts) or (
                        _is_forbidden_module_path(parts)
                    ) or parts[-1:] == ("observer_agents",):
                        violations.append(
                            f"line {node.lineno}: "
                            f"attrgetter({literal!r})"
                        )
            elif kind == "partial" and node.args:
                inner_kind = canonical_kind(node.args[0])
                if inner_kind in ("import_module", "__import__"):
                    check_import_call(
                        node, inner_kind, node.args[1:], keywords
                    )
                elif inner_kind == "getattr":
                    check_getattr_call(node, node.args[1:], keywords)
            elif kind == "map" and len(node.args) >= 2:
                inner_kind = canonical_kind(node.args[0])
                names = _fold_literal_str_list(node.args[1], env)
                if inner_kind in ("import_module", "__import__") and (
                    names is not None
                ):
                    for name in names:
                        check_dynamic_name(node, name)
            elif isinstance(func, ast.Attribute) and func.attr in (
                "get",
                "pop",
                "setdefault",
                "__getitem__",
            ):
                key_node = _arg_or_keyword(node, 0, "key")
                key = (
                    _fold_literal_str(key_node, env)
                    if key_node is not None
                    else None
                )
                if key is not None and is_modules_expr(func.value):
                    if _is_forbidden_module_path(tuple(key.split("."))):
                        violations.append(
                            f"line {node.lineno}: "
                            f"sys.modules.{func.attr}({key!r})"
                        )
                elif key is not None and _is_dict_expr(
                    func.value, canonical_kind
                ):
                    if key in (
                        SUPERSEDED_SYMBOLS
                        | SUPERSEDED_MODULES
                        | {"observer_agents"}
                    ):
                        violations.append(
                            f"line {node.lineno}: "
                            f"dict.{func.attr}({key!r})"
                        )
            elif isinstance(func, ast.Attribute) and (
                func.attr == "__getattribute__"
            ):
                for arg in node.args:
                    literal = _fold_literal_str(arg, env)
                    if literal in (
                        SUPERSEDED_SYMBOLS
                        | SUPERSEDED_MODULES
                        | {"observer_agents"}
                    ):
                        violations.append(
                            f"line {node.lineno}: "
                            f"__getattribute__({literal!r})"
                        )
        elif isinstance(node, ast.Subscript):
            # ``sys.modules["app.agents.observer_agents.director_ai"]``,
            # ``vars(oa)["ObserverDirector"]``,
            # ``pkg.__dict__["ObserverDirector"]``
            literal = _fold_literal_str(node.slice, env)
            if literal is not None:
                if _is_forbidden_module_path(tuple(literal.split("."))):
                    violations.append(
                        f"line {node.lineno}: subscript [{literal!r}]"
                    )
                elif literal in (
                    SUPERSEDED_SYMBOLS
                    | SUPERSEDED_MODULES
                    | {"observer_agents"}
                ) and _is_dict_expr(node.value, canonical_kind):
                    violations.append(
                        f"line {node.lineno}: subscript [{literal!r}]"
                    )
        elif isinstance(node, ast.Attribute):
            # Attribute access reaching into the stack after a
            # package import, e.g.
            # ``agents.observer_agents.director_ai.ObserverDirector``,
            # ``pkg.ObserverDirector``, or the bare package itself
            # (``oa = a.observer_agents`` — split-chain first step).
            # Only the outermost chain is judged, and a chain that
            # continues only to CinematicController /
            # cinematic_controller stays allowed.
            parent = parents.get(node)
            if isinstance(parent, ast.Attribute) and parent.value is node:
                continue
            if node.lineno in attribute_lines:
                continue
            base, chain = _attribute_chain(node)
            reached = any(part in SUPERSEDED_SYMBOLS for part in chain)
            if "observer_agents" in chain:
                tail = chain[chain.index("observer_agents") + 1 :]
                if not tail or tail[0] not in (
                    ALLOWED_OBSERVER_EXPORT,
                    ALLOWED_OBSERVER_SUBMODULE,
                ):
                    reached = True
            if (
                isinstance(base, ast.Name)
                and base.id in tainted_names
                and chain
                and chain[0] in SUPERSEDED_MODULES
            ):
                reached = True
            if reached:
                attribute_lines.add(node.lineno)
                violations.append(
                    f"line {node.lineno}: attribute access "
                    f"{'.'.join(chain)}"
                )
    return violations


def _arg_or_keyword(node, index, name):
    for keyword in node.keywords:
        if keyword.arg == name:
            return keyword.value
    return node.args[index] if index < len(node.args) else None


def _is_dict_expr(node, canonical_kind):
    """``vars(...)`` call or ``__dict__`` attribute access."""
    if isinstance(node, ast.Call):
        return canonical_kind(node.func) == "vars"
    return isinstance(node, ast.Attribute) and node.attr == "__dict__"


class TestM8SupersededDirectorStackGuard:
    def test_no_production_module_imports_superseded_stack(self):
        violations = []
        for path in _production_python_files():
            module_parts = path.relative_to(BACKEND_ROOT).with_suffix(
                ""
            ).parts
            if module_parts[-1] == "__init__":
                current_module = module_parts[:-1]
            else:
                current_module = module_parts
            for violation in _m8_violations_in_source(
                path.read_text(encoding="utf-8"),
                current_package=current_module[:-1]
                if module_parts[-1] != "__init__"
                else current_module,
                current_module=current_module,
            ):
                violations.append(
                    f"{path.relative_to(BACKEND_ROOT)}:{violation}"
                )
        assert violations == [], (
            "production code imports the superseded second-director "
            f"stack (M-8): {violations}"
        )

    def test_superseded_modules_carry_honest_labelling(self):
        for name in sorted(SUPERSEDED_MODULES):
            text = (OBSERVER_AGENTS_DIR / f"{name}.py").read_text(
                encoding="utf-8"
            )
            assert "SUPERSEDED" in text[:2000], name
            assert "live_director" in text[:2000], name
        package_init = (OBSERVER_AGENTS_DIR / "__init__.py").read_text(
            encoding="utf-8"
        )
        assert "SUPERSEDED STACK" in package_init
        assert "CinematicController is NOT part of the superseded stack" in (
            package_init
        )


class TestM8GuardEvasionForms:
    """Phase 42: synthetic snippets pinning the guard logic itself.

    Evasion forms must be detected; legitimate imports — including
    the one permitted CinematicController crossing and the live
    ``app.intelligence.director_ai`` — must stay allowed. The
    non-literal dynamic cases in the allowed list pin the honest
    remaining hole documented in the module docstring: the guard
    cannot see a module name that is not statically literal."""

    @pytest.mark.parametrize(
        "source,package",
        [
            # from <package> import <submodule> (the old hole)
            ("from app.agents import observer_agents\n", ()),
            ("from . import observer_agents\n", ("app", "agents")),
            (
                "from ..agents import observer_agents\n",
                ("app", "services"),
            ),
            # package / submodule imports, incl. trailing components
            ("import app.agents.observer_agents\n", ()),
            ("import app.agents.observer_agents.director_ai\n", ()),
            ("import app.agents.observer_agents.director_ai.sub\n", ()),
            (
                "from app.agents.observer_agents.pov_selector.sub "
                "import thing\n",
                (),
            ),
            (
                "from app.agents.observer_agents import director_ai\n",
                (),
            ),
            ("from app.agents.observer_agents import *\n", ()),
            (
                "from app.agents.observer_agents import "
                "ObserverDirector as OD\n",
                (),
            ),
            (
                "from .observer_agents import SafetyController\n",
                ("app", "agents"),
            ),
            # literal dynamic imports
            (
                "import importlib\n"
                "importlib.import_module("
                "'app.agents.observer_agents.safety_controller')\n",
                (),
            ),
            (
                "from importlib import import_module\n"
                "import_module("
                "'app.agents.observer_agents.playbook_manager')\n",
                (),
            ),
            (
                "from importlib import import_module as im\n"
                "im('app.agents.observer_agents.director_ai')\n",
                (),
            ),
            (
                "import importlib\n"
                "load = importlib.import_module\n"
                "load('app.agents.observer_agents.pov_selector')\n",
                (),
            ),
            ("__import__('app.agents.observer_agents.director_ai')\n", ()),
            (
                "import builtins\n"
                "builtins.__import__("
                "'app.agents.observer_agents.safety_controller')\n",
                (),
            ),
            (
                "__import__('app.agents', "
                "fromlist=['observer_agents'])\n",
                (),
            ),
            (
                "import importlib\n"
                "importlib.import_module('app.agents.observer_agents')\n",
                (),
            ),
            (
                "import importlib\n"
                "importlib.import_module('.observer_agents.director_ai', "
                "package='app.agents')\n",
                (),
            ),
            (
                "import importlib\n"
                "importlib.import_module('.director_ai', "
                "package='app.agents.observer_agents')\n",
                (),
            ),
            (
                "import importlib\n"
                "importlib.import_module('.director_ai', "
                "package=__package__)\n",
                ("app", "agents", "observer_agents"),
            ),
            (
                "import importlib\n"
                "importlib.import_module("
                "'app.agents.observer_' + 'agents.director_ai')\n",
                (),
            ),
            (
                "import importlib\n"
                "importlib.import_module("
                "f'{__name__}.observer_agents.director_ai')\n",
                ("app", "agents"),
            ),
            # literal file-location / sys.modules / getattr / attribute
            (
                "import importlib.util\n"
                "importlib.util.spec_from_file_location('director_ai', "
                "'backend/app/agents/observer_agents/director_ai.py')\n",
                (),
            ),
            (
                "import sys\n"
                "mod = sys.modules["
                "'app.agents.observer_agents.director_ai']\n",
                (),
            ),
            ("director = getattr(pkg, 'ObserverDirector')\n", ()),
            (
                "import app.agents as agents\n"
                "director = agents.observer_agents.director_ai\n",
                (),
            ),
            ("director = pkg.ObserverDirector\n", ()),
            # keyword-argument dynamic imports (QA round 2)
            (
                "import importlib\n"
                "importlib.import_module("
                "name='app.agents.observer_agents.director_ai')\n",
                (),
            ),
            (
                "__import__(name='app.agents', "
                "fromlist=['observer_agents'])\n",
                (),
            ),
            (
                "import importlib.util\n"
                "importlib.util.spec_from_file_location(name='x', "
                "location='backend/app/agents/observer_agents/"
                "safety_controller.py')\n",
                (),
            ),
            ("director = getattr(object=pkg, name='ObserverDirector')\n", ()),
            (
                "__import__('observer_agents.director_ai', globals(), "
                "locals(), [], 1)\n",
                ("app", "agents"),
            ),
            # sys.modules dict access with a literal forbidden key
            (
                "import sys\n"
                "mod = sys.modules.get("
                "'app.agents.observer_agents.director_ai')\n",
                (),
            ),
            (
                "import sys\n"
                "mod = sys.modules.setdefault("
                "'app.agents.observer_agents.pov_selector', None)\n",
                (),
            ),
            (
                "from sys import modules\n"
                "mod = modules.pop("
                "'app.agents.observer_agents.director_ai')\n",
                (),
            ),
            # alias bindings beyond simple assignment
            (
                "imp = __import__\n"
                "imp('app.agents.observer_agents.director_ai')\n",
                (),
            ),
            (
                "from builtins import __import__ as imp\n"
                "imp('app.agents.observer_agents.director_ai')\n",
                (),
            ),
            ("g = getattr\ndirector = g(pkg, 'ObserverDirector')\n", ()),
            (
                "from builtins import getattr as g\n"
                "director = g(pkg, 'POVSelector')\n",
                (),
            ),
            (
                "import importlib\n"
                "load, other = importlib.import_module, len\n"
                "load('app.agents.observer_agents.director_ai')\n",
                (),
            ),
            (
                "import importlib\n"
                "load: object = importlib.import_module\n"
                "load('app.agents.observer_agents.director_ai')\n",
                (),
            ),
            (
                "import importlib\n"
                "(load := importlib.import_module)("
                "'app.agents.observer_agents.director_ai')\n",
                (),
            ),
            (
                "import importlib\n"
                "[importlib.import_module][0]("
                "'app.agents.observer_agents.director_ai')\n",
                (),
            ),
            (
                "import importlib\n"
                "getattr(importlib, 'import_module')("
                "'app.agents.observer_agents.director_ai')\n",
                (),
            ),
            (
                "from functools import partial\n"
                "import importlib\n"
                "partial(importlib.import_module, "
                "'app.agents.observer_agents.director_ai')()\n",
                (),
            ),
            (
                "import importlib\n"
                "list(map(importlib.import_module, "
                "['app.agents.observer_agents.director_ai']))\n",
                (),
            ),
            # split attribute chain via the bare package
            ("oa = a.observer_agents\ndirector = oa.director_ai\n", ()),
            (
                "oa = a.observer_agents\n"
                "director = getattr(oa, 'director_ai')\n",
                (),
            ),
            # dict-style / dunder access to a superseded symbol
            ("director = vars(oa)['ObserverDirector']\n", ()),
            ("director = pkg.__dict__['ObserverDirector']\n", ()),
            ("director = pkg.__getattribute__('ObserverDirector')\n", ()),
            (
                "import operator\n"
                "director = operator.attrgetter('ObserverDirector')(pkg)\n",
                (),
            ),
            (
                "import importlib.util\n"
                "importlib.util.find_spec("
                "'app.agents.observer_agents.director_ai')\n",
                (),
            ),
            # literal name construction: constant f-string
            # interpolation, %-formatting, str.format
            (
                "import importlib\n"
                "importlib.import_module("
                "f'app.agents.{\"observer_agents\"}.director_ai')\n",
                (),
            ),
            (
                "import importlib\n"
                "importlib.import_module("
                "'%s.%s' % ('app.agents.observer_agents', "
                "'director_ai'))\n",
                (),
            ),
            (
                "import importlib\n"
                "importlib.import_module("
                "'{}.{}'.format('app.agents.observer_agents', "
                "'director_ai'))\n",
                (),
            ),
            (
                "import importlib\n"
                "importlib.import_module("
                "'{pkg}.director_ai'.format("
                "pkg='app.agents.observer_agents'))\n",
                (),
            ),
        ],
    )
    def test_evasion_forms_detected(self, source, package):
        violations = _m8_violations_in_source(
            source, current_package=package
        )
        assert violations, f"guard missed evasion form: {source!r}"

    @pytest.mark.parametrize(
        "source,package",
        [
            # the one permitted crossing (orchestrator's real import)
            (
                "from .observer_agents import CinematicController\n",
                ("app", "agents"),
            ),
            (
                "from app.agents.observer_agents import "
                "CinematicController\n",
                (),
            ),
            ("import app.agents.observer_agents.cinematic_controller\n", ()),
            (
                "from app.agents.observer_agents.cinematic_controller "
                "import CinematicController, TransitionType\n",
                (),
            ),
            (
                "import importlib\n"
                "importlib.import_module("
                "'app.agents.observer_agents.cinematic_controller')\n",
                (),
            ),
            ("x = agents.observer_agents.CinematicController\n", ()),
            # the live director_ai is a different module
            ("from app.intelligence.director_ai import DirectorAIEngine\n", ()),
            ("import app.intelligence.director_ai\n", ()),
            (
                "import importlib\n"
                "importlib.import_module('app.intelligence.director_ai')\n",
                (),
            ),
            # ordinary imports
            ("from . import base_agent\n", ("app", "agents")),
            ("from app.agents import orchestrator\n", ()),
            ("import app.agents\n", ()),
            ("from ..core.event_bus import EventBus\n", ("app", "agents")),
            ("import json\nimport os.path\n", ()),
            (
                "__import__('app.agents', fromlist=['orchestrator'])\n",
                (),
            ),
            # non-literal dynamic imports: the documented hole.
            # These are the lazy-loader shapes already in the tree
            # (app/ml, app/vision) and must not false-positive.
            ("import importlib\nimportlib.import_module(name)\n", ()),
            (
                "import importlib\n"
                "importlib.import_module(f'{__name__}.{name}')\n",
                ("app", "vision"),
            ),
            (
                "import importlib\n"
                "importlib.import_module(_LAZY_EXPORTS[name], __name__)\n",
                ("app", "ml"),
            ),
            (
                "import importlib.util\n"
                "spec = importlib.util.spec_from_file_location("
                "name, str(path))\n",
                (),
            ),
            ("value = getattr(record, 'event_type', '')\n", ()),
            # keyword-arg / dict-access / alias forms with
            # legitimate literal names (QA round 2 counterparts)
            (
                "import importlib\n"
                "importlib.import_module("
                "name='app.intelligence.director_ai')\n",
                (),
            ),
            (
                "import sys\n"
                "mod = sys.modules.get('app.agents')\n",
                (),
            ),
            ("x = agents.observer_agents.cinematic_controller\n", ()),
            ("director = getattr(pkg, 'CinematicController')\n", ()),
            ("value = vars(obj)['name']\n", ()),
            ("value = pkg.__dict__['name']\n", ()),
            (
                "g = getattr\n"
                "value = g(record, 'event_type', '')\n",
                (),
            ),
            ("imp = __import__\nimp('app.agents')\n", ()),
            # alias precision: load is len, not an import function
            (
                "load, other = len, str\n"
                "n = load('app.agents.observer_agents.director_ai')\n",
                (),
            ),
            (
                "import importlib\n"
                "importlib.import_module("
                "f'{\"app.intelligence.director_ai\"}')\n",
                (),
            ),
            (
                "import importlib\n"
                "importlib.import_module("
                "'%s' % 'app.intelligence.director_ai')\n",
                (),
            ),
        ],
    )
    def test_legitimate_forms_allowed(self, source, package):
        violations = _m8_violations_in_source(
            source, current_package=package
        )
        assert violations == [], (
            f"guard false-positived on legitimate form: {source!r} "
            f"-> {violations}"
        )

    def test_violation_reports_line_number(self):
        violations = _m8_violations_in_source(
            "import json\nfrom app.agents import observer_agents\n"
        )
        assert len(violations) == 1
        assert violations[0].startswith("line 2:")


class TestM9ContentPublisherHonesty:
    def _publisher(self):
        from app.agents.base_agent import AgentConfig
        from app.agents.highlight_agents.content_publisher import (
            ContentPublisher,
        )
        from app.core.event_bus import EventBus

        return ContentPublisher(
            AgentConfig(
                agent_id="content_publisher",
                agent_type="content_publisher",
            ),
            EventBus(),
        )

    def test_queue_publish_records_not_implemented_never_published(self):
        from app.agents.highlight_agents.content_publisher import (
            Platform,
            PublishStatus,
        )

        publisher = self._publisher()
        job_ids = publisher.queue_publish(
            {"clip_id": "clip1234", "title": "Ace", "duration_seconds": 30},
            [Platform.YOUTUBE_SHORTS, Platform.TIKTOK],
            scheduled_at=1234567890.0,
        )
        assert len(job_ids) == 2
        for job_id in job_ids:
            job = publisher.jobs[job_id]
            assert job.status is PublishStatus.NOT_IMPLEMENTED
            assert job.published_at is None
        # Nothing is pending, because nothing will ever be sent.
        assert publisher.get_pending_jobs() == []
        assert publisher.get_stats()["pending_jobs"] == 0

    def test_publish_best_to_all_also_never_publishes(self):
        from app.agents.highlight_agents.content_publisher import (
            PublishStatus,
        )

        publisher = self._publisher()
        job_ids = publisher.publish_best_to_all(
            {
                "clip_id": "clip5678",
                "title": "Clutch",
                "duration_seconds": 30,
                "excitement_score": 95,
                "platform_suitability": {"youtube_shorts": 90},
            }
        )
        assert job_ids
        assert all(
            publisher.jobs[j].status is PublishStatus.NOT_IMPLEMENTED
            for j in job_ids
        )

    def test_orchestrator_does_not_construct_content_publisher(self):
        tree = ast.parse(
            (APP_ROOT / "agents" / "orchestrator.py").read_text(
                encoding="utf-8"
            )
        )
        called = set()
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name):
                    called.add(func.id)
                elif isinstance(func, ast.Attribute):
                    called.add(func.attr)
            elif isinstance(node, ast.ImportFrom):
                imported.update(alias.name for alias in node.names)
        assert "ContentPublisher" not in called
        assert "ContentPublisher" not in imported

    def test_module_header_labels_dormant_never_publishes(self):
        text = (
            APP_ROOT
            / "agents"
            / "highlight_agents"
            / "content_publisher.py"
        ).read_text(encoding="utf-8")
        assert "DORMANT — NEVER PUBLISHES" in text[:2000]


class TestL16XttsLabelling:
    def test_xtts_trainer_labelled_dormant_no_hardcoded_dev_path(self):
        text = (APP_ROOT / "training" / "xtts_trainer.py").read_text(
            encoding="utf-8"
        )
        assert "DORMANT / NOT WIRED" in text[:2000]
        assert "/Users/" not in text
        assert "Downloads" not in text
