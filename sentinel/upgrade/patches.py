"""Config changes shipped as data: `config_patches/<version>.json`.

Every patch whose version is above the running version is applied in
version order, so skipping a release still applies its config change.

    {"version": "2.12.0", "description": "...",
     "ops": [{"op": "add_if_absent", "path": "web", "value": {...}}]}

Ops: add_if_absent, set, remove, rename (to "to"), upsert_device
({"name", "fields"}), remove_device ({"name"}). Paths are dotted keys.

Placeholders, as a whole string value anywhere inside "value"/"fields":
"${laptop:<path>}" is filled from the laptop's config (sent by the agent);
"${generate:hex32}" is generated once on the server.
"""

import copy
import json
import re
import secrets
from pathlib import Path

from . import versions

PATCH_DIR = "config_patches"
OPS = ("add_if_absent", "set", "remove", "rename", "upsert_device",
       "remove_device")
_PLACEHOLDER_RE = re.compile(r"^\$\{(laptop|generate):([A-Za-z0-9_.\-]+)\}$")
_SECRET_WORDS = ("secret", "token", "password", "hash", "key")
MISSING = object()


class PatchError(ValueError):
    pass


def load(directory):
    """Every patch file in `directory`, validated, in version order."""
    directory = Path(directory)
    patches = []
    if not directory.is_dir():
        return patches
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text("utf-8"))
        except ValueError as e:
            raise PatchError(f"{path.name}: not JSON ({e})") from e
        if not isinstance(data, dict) or not isinstance(data.get("ops"), list):
            raise PatchError(f"{path.name}: needs a version and an ops list")
        try:
            versions.parse(data.get("version"))
        except ValueError as e:
            raise PatchError(f"{path.name}: {e}") from e
        check_ops(data["ops"], path.name)
        patches.append(data)
    patches.sort(key=lambda p: versions.parse(p["version"]))
    return patches


def check_ops(ops, label):
    """Refuse an ops list that is not well formed; `label` names it."""
    if not isinstance(ops, list):
        raise PatchError(f"{label}: ops must be a list")
    for i, op in enumerate(ops):
        if not isinstance(op, dict) or op.get("op") not in OPS:
            raise PatchError(f"{label} op {i}: unknown op "
                             f"{op.get('op') if isinstance(op, dict) else op!r}")
        needs = {"add_if_absent": ("path", "value"), "set": ("path", "value"),
                 "remove": ("path",), "rename": ("path", "to"),
                 "upsert_device": ("name", "fields"),
                 "remove_device": ("name",)}[op["op"]]
        missing = [k for k in needs if k not in op]
        if missing:
            raise PatchError(f"{label} op {i} ({op['op']}): missing "
                             f"{', '.join(missing)}")
        for key in ("path", "to", "name"):
            if key in op and (not isinstance(op[key], str) or not op[key]):
                raise PatchError(f"{label} op {i} ({op['op']}): {key} must "
                                 "be a non-empty string")


def pending(patches, running_version):
    """The patches newer than the running version."""
    return [p for p in patches if versions.newer(p["version"], running_version)]


def laptop_paths(patches):
    """Every "${laptop:...}" path the patches need."""
    found = set()

    def walk(value):
        if isinstance(value, str):
            m = _PLACEHOLDER_RE.match(value)
            if m and m.group(1) == "laptop":
                found.add(m.group(2))
        elif isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)
    for patch in patches:
        for op in patch["ops"]:
            walk(op.get("value"))
            walk(op.get("fields"))
    return sorted(found)


def get_path(data, path, default=MISSING):
    node = data
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def _parent(data, path, create):
    parts = path.split(".")
    node = data
    for part in parts[:-1]:
        if part not in node:
            if not create:
                return None, parts[-1]
            node[part] = {}
        node = node[part]
        if not isinstance(node, dict):
            raise PatchError(f"{path}: {part} is not an object")
    return node, parts[-1]


def resolve(value, laptop_values, generate=lambda kind: secrets.token_hex(16),
            unresolved=None):
    """`value` with its placeholders filled. Unfilled laptop paths are
    collected in `unresolved` (and left as the placeholder string)."""
    if isinstance(value, str):
        m = _PLACEHOLDER_RE.match(value)
        if not m:
            return value
        kind, path = m.groups()
        if kind == "generate":
            if path != "hex32":
                raise PatchError(f"unknown generator: {path}")
            return generate(path)
        got = get_path(laptop_values or {}, path)
        if got is MISSING or got in ("", None):
            if unresolved is not None:
                unresolved.append(path)
            return value
        return copy.deepcopy(got)
    if isinstance(value, dict):
        return {k: resolve(v, laptop_values, generate, unresolved)
                for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, laptop_values, generate, unresolved) for v in value]
    return value


def apply(config, patches, laptop_values=None, generate=None):
    """(new config, changes, unresolved laptop paths). `config` is not
    modified. A change is {"version", "op", "path", "before", "after"}."""
    generate = generate or (lambda kind: secrets.token_hex(16))
    data = copy.deepcopy(config)
    changes, unresolved = [], []
    for patch in patches:
        for op in patch["ops"]:
            kind = op["op"]
            if kind in ("add_if_absent", "set"):
                parent, key = _parent(data, op["path"], create=True)
                before = parent.get(key, MISSING)
                if kind == "add_if_absent" and before is not MISSING:
                    continue
                after = resolve(op["value"], laptop_values, generate, unresolved)
                parent[key] = after
                changes.append(_change(patch, kind, op["path"], before, after))
            elif kind == "remove":
                parent, key = _parent(data, op["path"], create=False)
                if parent is not None and key in parent:
                    before = parent.pop(key)
                    changes.append(_change(patch, kind, op["path"], before, MISSING))
            elif kind == "rename":
                parent, key = _parent(data, op["path"], create=False)
                if parent is None or key not in parent:
                    continue
                to_parent, to_key = _parent(data, op["to"], create=True)
                if to_key in to_parent:
                    raise PatchError(f"rename {op['path']} -> {op['to']}: "
                                     f"{op['to']} already exists")
                to_parent[to_key] = parent.pop(key)
                changes.append(_change(patch, kind, op["path"], op["path"],
                                       op["to"]))
            elif kind == "upsert_device":
                devices = data.setdefault("devices", [])
                fields = resolve(op["fields"], laptop_values, generate, unresolved)
                found = next((d for d in devices
                              if isinstance(d, dict) and d.get("name") == op["name"]),
                             None)
                path = f"devices[{op['name']}]"
                if found is None:
                    new = {"name": op["name"], **fields}
                    devices.append(new)
                    changes.append(_change(patch, kind, path, MISSING, new))
                else:
                    before = copy.deepcopy(found)
                    found.update(fields)
                    if found != before:
                        changes.append(_change(patch, kind, path, before,
                                               copy.deepcopy(found)))
            elif kind == "remove_device":
                devices = data.get("devices") or []
                keep = [d for d in devices
                        if not (isinstance(d, dict) and d.get("name") == op["name"])]
                if len(keep) != len(devices):
                    data["devices"] = keep
                    changes.append(_change(patch, kind, f"devices[{op['name']}]",
                                           op["name"], MISSING))
    return data, changes, sorted(set(unresolved))


def _change(patch, op, path, before, after):
    return {"version": patch["version"], "op": op, "path": path,
            "before": before, "after": after}


def _secret(key):
    key = str(key).lower()
    return any(word in key for word in _SECRET_WORDS)


def mask(value, key=""):
    """`value` with every secret-looking key's value reduced to ****xx."""
    if value is MISSING:
        return "(absent)"
    if isinstance(value, dict):
        return {k: mask(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [mask(v, key) for v in value]
    if _secret(key) and isinstance(value, str) and value:
        return "****" + value[-2:]
    return value


def masked_changes(changes):
    out = []
    for c in changes:
        leaf = c["path"].rsplit(".", 1)[-1]
        out.append({**c, "before": mask(c["before"], leaf),
                    "after": mask(c["after"], leaf)})
    return out
