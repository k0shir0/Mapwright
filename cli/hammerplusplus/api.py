"""One discoverable command contract shared by the CLI and MCP transport."""

import jsonschema
from copy import deepcopy

from .fields import FIELD_HELP

from . import backend, catalog
from .project import Project
from .vmf import MapError

STRING = {"type": "string"}
INTEGER = {"type": "integer"}
VECTOR = {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3}
PROPERTIES = {
    "type": "object",
    "additionalProperties": {"type": ["string", "number", "null"]},
}
ENTITY_PROPERTIES = {
    "type": "object",
    "additionalProperties": {"type": ["string", "number"]},
}
REVISION = {
    "type": "string",
    "pattern": "^[a-f0-9]{64}$",
    "description": "Current SHA-256 from inspect; stale writes fail.",
}
MAP = {"type": "string", "description": "VMF path inside the server workspace."}
KIND = {
    "enum": ["world", "entity", "solid", "side", "group"],
    "description": "Qualify IDs reused across VMF object namespaces.",
}


def schema(properties: dict, required: list[str]) -> dict:
    properties = deepcopy(properties)
    for key, field in properties.items():
        if key in FIELD_HELP:
            field.setdefault("description", FIELD_HELP[key])
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def operation(name: str, props: dict, required: list[str]) -> dict:
    return schema({"op": {"const": name}, **props}, ["op", *required])


OPERATIONS = {
    "oneOf": [
        operation(
            "add_box",
            {
                "min": VECTOR,
                "max": VECTOR,
                "material": STRING,
                "face_materials": schema(
                    {
                        k: STRING
                        for k in ("top", "bottom", "south", "north", "west", "east")
                    },
                    [],
                ),
                "parent_id": INTEGER,
                "parent_kind": {"enum": ["world", "entity"]},
            },
            ["min", "max"],
        ),
        operation(
            "add_room",
            {
                "min": VECTOR,
                "max": VECTOR,
                "material": STRING,
                "thickness": {"type": "number", "exclusiveMinimum": 0},
            },
            ["min", "max"],
        ),
        operation(
            "add_entity",
            {"classname": STRING, "origin": VECTOR, "properties": ENTITY_PROPERTIES},
            ["classname", "origin"],
        ),
        operation(
            "set_properties",
            {"id": INTEGER, "properties": PROPERTIES, "kind": KIND},
            ["id", "properties"],
        ),
        operation(
            "add_output",
            {
                "id": INTEGER,
                "event": STRING,
                "target": STRING,
                "input": STRING,
                "parameter": STRING,
                "delay": {"type": "number", "minimum": 0},
                "times": {"type": "integer", "minimum": -1},
            },
            ["id", "event", "target", "input"],
        ),
        operation(
            "translate",
            {"id": INTEGER, "delta": VECTOR, "kind": {"enum": ["entity", "solid"]}},
            ["id", "delta"],
        ),
        operation(
            "delete", {"id": INTEGER, "kind": {"enum": ["entity", "solid"]}}, ["id"]
        ),
        operation("replace_source", {"source": STRING}, ["source"]),
    ]
}


def spec(description: str, props: dict, required: list[str], readonly: bool = True):
    return {
        "description": description,
        "inputSchema": schema(
            {
                **props,
                "response_mode": {
                    "enum": ["bounded", "full"],
                    "default": "bounded",
                    "description": "Large results link to immutable evidence; full returns the original result.",
                },
            },
            required,
        ),
        "readonly": readonly,
    }


TOOLS = {
    "list_map_files": spec(
        "List mapping files in the selected workspace.",
        {"query": STRING, "limit": {"type": "integer", "minimum": 1, "maximum": 1000}},
        [],
    ),
    "read_map_source": spec(
        "Read revision and VMF source; default 8000 characters. Follow next_offset with expected_revision before replacing source.",
        {
            "path": MAP,
            "expected_revision": REVISION,
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000000},
        },
        ["path"],
    ),
    "delete_map_file": spec(
        "Delete a VMF file after snapshotting it; returns a token for recovery. Requires current revision.",
        {"path": MAP, "expected_revision": REVISION},
        ["path", "expected_revision"],
        False,
    ),
    "restore_map_file": spec(
        "Restore a deleted map from its recovery token, refusing overwrite.",
        {"token": STRING},
        ["token"],
        False,
    ),
    "import_reference_map": spec(
        "Import external VMF/CS:GO BSP to a new VMF with provenance/limits. BSP needs bspsrc_java; embedded assets extract locally.",
        {
            "source": STRING,
            "output": MAP,
            "timeout": {"type": "integer", "minimum": 1, "maximum": 3600},
        },
        ["source", "output"],
        False,
    ),
    "search_reference_map": spec(
        "Search entity/world-brush source with optional spatial bounds. Identify requested objects before copying.",
        {
            "path": MAP,
            "query": STRING,
            "minimum": VECTOR,
            "maximum": VECTOR,
            "kind": {"enum": ["solid", "entity", ""]},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
        },
        ["path"],
    ),
    "copy_reference_objects": spec(
        "Copy typed reference IDs with both revisions checked, ID/name/link remapping, texture-locked translation and provenance. Supports displacements/overlays; inspect external-reference warnings.",
        {
            "source": MAP,
            "destination": MAP,
            "source_revision": REVISION,
            "expected_revision": REVISION,
            "selection": {
                "type": "array",
                "minItems": 1,
                "maxItems": 10000,
                "items": schema(
                    {"id": INTEGER, "kind": {"enum": ["solid", "entity"]}},
                    ["id", "kind"],
                ),
            },
            "delta": VECTOR,
            "prefix": STRING,
            "include_links": {"type": "boolean"},
            "asset_paths": {
                "type": "array",
                "items": STRING,
                "maxItems": 10000,
                "description": "Optional exact game-relative imported asset allowlist, including transitive textures/sky. Unselected assets are neither mounted nor conflict-checked; [] copies geometry only.",
            },
            "dry_run": {"type": "boolean"},
        },
        ["source", "destination", "source_revision", "expected_revision", "selection"],
        False,
    ),
    "inspect_editor": spec(
        "Inspect owned Hammer++ menus/windows/controls on its private desktop. Use open_editor's PID; requires desktop extra.",
        {
            "pid": {"type": "integer", "minimum": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
        },
        ["pid"],
    ),
    "editor_action": spec(
        "Dispatch semantic commands on the owned private desktop. Inspect resulting controls and checkpointed/document_reversible; save_editor commits staging. No global input.",
        {
            "pid": {"type": "integer", "minimum": 1},
            "action": {
                "enum": [
                    "menu",
                    "text",
                    "select",
                    "invoke",
                    "restore",
                    "maximize",
                    "close",
                ]
            },
            "hwnd": INTEGER,
            "menu": STRING,
            "text": STRING,
        },
        ["pid", "action"],
        False,
    ),
    "doctor": spec(
        "Report legacy CS:GO SDK and Hammer++ readiness without launching tools.",
        {},
        [],
    ),
    "create_map": spec(
        "Create a new native VMF, refusing overwrite. csgo-room is an enclosed test room with team spawns and light.",
        {
            "path": MAP,
            "template": {"enum": ["empty", "csgo-room", "kz-room"], "default": "empty"},
        },
        ["path"],
        False,
    ),
    "inspect_map": spec(
        "Read map revision, counts, classnames and a page of objects, including hidden objects.",
        {
            "path": MAP,
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
        },
        ["path"],
    ),
    "inspect_object": spec(
        "Read one object, outputs, side IDs and its original VMF source.",
        {"path": MAP, "id": INTEGER, "kind": KIND},
        ["path", "id"],
    ),
    "validate_map": spec(
        "Check structural VMF validity. This cannot establish sealing, convexity or playability.",
        {"path": MAP},
        ["path"],
    ),
    "edit_map": spec(
        "Apply an atomic revision-checked batch. Targeted operations preserve untouched source; replace_source replaces the whole document. dry_run previews IDs/hash. Prefer flat map_* tools for single operations. Room bounds are interior; parent_id attaches a brush.",
        {
            "path": MAP,
            "expected_revision": REVISION,
            "operations": {
                "type": "array",
                "items": OPERATIONS,
                "minItems": 1,
                "maxItems": 1000,
            },
            "dry_run": {"type": "boolean"},
        },
        ["path", "expected_revision", "operations"],
        False,
    ),
    "map_history": spec(
        "Read paged transaction history and undo position; pin expected_history_revision across pages.",
        {
            "path": MAP,
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
            "expected_history_revision": REVISION,
        },
        ["path"],
    ),
    "undo_map": spec(
        "Restore the prior transaction; refuses external map changes.",
        {"path": MAP, "expected_revision": REVISION},
        ["path", "expected_revision"],
        False,
    ),
    "redo_map": spec(
        "Reapply an undone transaction; refuses external map changes.",
        {"path": MAP, "expected_revision": REVISION},
        ["path", "expected_revision"],
        False,
    ),
    "compile_map": spec(
        "Compile fresh BSP/NAV outputs and embed discovered material/sky/prop dependencies by default (source extra required). Missing dependencies, tools, timeouts and leaks fail. NAV may be an empty placeholder, not a parsed mesh. Outputs are staged; gameplay remains unverified.",
        {
            "path": MAP,
            "expected_revision": REVISION,
            "mode": {"enum": ["bsp", "fast", "full"]},
            "timeout": {"type": "integer", "minimum": 1, "maximum": 3600},
            "pack_assets": {
                "type": "boolean",
                "default": True,
                "description": "Embed discovered dependencies; false produces an unpackaged development build that package_map refuses.",
            },
        },
        ["path", "expected_revision"],
        False,
    ),
    "open_editor": spec(
        "Open a staged VMF on an owned private desktop; handle known startup dialogs and wait for map title. Returns PID/session. No desktop switch; title readiness does not prove rendering.",
        {"path": MAP, "timeout": {"type": "integer", "minimum": 1, "maximum": 120}},
        ["path"],
        False,
    ),
    "package_map": spec(
        "Create a new ZIP from a verified compile receipt/BSP/NAV pair; verify every entry/hash. Refuses overwrite or changed builds. Does not install or prove gameplay.",
        {"build_dir": STRING, "output": STRING},
        ["build_dir", "output"],
        False,
    ),
    "save_editor": spec(
        "Save/verify owned staging, then commit with the source revision and history. Refuses modal dialogs or external source edits.",
        {"pid": {"type": "integer", "minimum": 1}, "expected_revision": REVISION},
        ["pid", "expected_revision"],
        False,
    ),
    "close_editor": spec(
        "Close the owned editor/helpers and return cleanup evidence; retain staging/receipts. Leaves other editors alone.",
        {"pid": {"type": "integer", "minimum": 1}},
        ["pid"],
        False,
    ),
    "capture_editor": spec(
        "Capture owned Hammer++ to a new PNG. viewport requires verified GPU readback; window is UI-only; auto reports any UI fallback. No focus or user-desktop capture.",
        {
            "pid": {"type": "integer", "minimum": 1},
            "output": STRING,
            "method": {"enum": ["auto", "viewport", "window"]},
        },
        ["pid", "output"],
        False,
    ),
    "entity_catalog": spec(
        "Search the installed CS:GO FGD or inspect a classname and inherited keyvalues, inputs and outputs. Requires source extra.",
        {
            "query": STRING,
            "classname": STRING,
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
        },
        [],
    ),
    "asset_catalog": spec(
        "Find materials or models in local loose files and VPK directories, without extracting assets. Requires source extra.",
        {
            "kind": {"enum": ["material", "model"]},
            "query": STRING,
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
        },
        [],
    ),
    "rea_probe": spec(
        "Run configured REA read-only PE-resource analysis on one configured tool; no target execution or injection.",
        {"target": {"enum": ["hammer", "vbsp", "vvis", "vrad"]}},
        ["target"],
    ),
}

PAGE = {
    "offset": {"type": "integer", "minimum": 0},
    "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
}
SELECTOR = schema({"id": INTEGER, "kind": {"enum": ["solid", "side"]}}, ["id"])
KZ_TOOLS = {
    "kz_audit": (
        "audit",
        "Audit GOKZ main/bonus timers, exact names, flags, starts, teleports, anti-bhop, ladders, water and spawns.",
    ),
    "kz_check_antibhop": (
        "antibhop",
        "Check >=16u anti-bhop volume thickness, delay and >=4u destination floor clearance.",
    ),
    "kz_check_bhop": (
        "bhop",
        "Check GOKZ teleport types/delays and optionally all adjacent gaps of an ordered 2..1000-node route; no truncation. Reset-ground candidates are heuristic.",
    ),
    "kz_measure_jumps": (
        "measure",
        "Measure edge gap/delta-z between box solids or top sides; report jumpstat geometry and server thresholds, not reachability.",
    ),
    "kz_check_headhitter": (
        "headhitter",
        "Find box floor/ceiling clearances, optionally along a selected jump corridor; report headhit jumpstat context.",
    ),
    "kz_check_ladders": (
        "ladders",
        "Inspect invisible-ladder material, ownership and optional LAJ landing height; in-game zero-offset verification still required.",
    ),
    "kz_check_water": (
        "water",
        "Check rectangular level water, top-only material, nodraw sides, ownership, skyname and LOD context.",
    ),
    "kz_check_teleports": (
        "teleports",
        "Resolve GOKZ/native teleport destinations and summarize angle, speed, relative/reorient behavior.",
    ),
    "kz_spawn_check": (
        "spawns",
        "Check team spawn presence/parity/capacity, box hull overlap and floor support, angles, ceilings and start zones. Does not verify replay bots or route access.",
    ),
    "kz_test_plan": (
        "test_plan",
        "Return an in-game GOKZ verification recipe tied to current VMF findings and revision.",
    ),
}
for name, (check, description) in KZ_TOOLS.items():
    props = {"path": MAP}
    required = ["path"]
    if check == "audit":
        props["timer_profile"] = {
            "enum": ["either", "buttons"],
            "description": "either accepts zones or buttons; buttons requires physical main/bonus buttons with Use Activates.",
        }
    if check in ("audit", "spawns"):
        for team in ("t", "ct"):
            props[f"minimum_{team}_spawns"] = {
                "type": "integer",
                "minimum": 1,
                "maximum": 128,
                "description": "Required team spawn capacity for this server profile; not a replay-bot certification.",
            }
    if check in ("measure", "headhitter"):
        props.update(start=SELECTOR, end=SELECTOR)
        if check == "measure":
            required.extend(["start", "end"])
    if check == "ladders":
        props["landing"] = SELECTOR
    if check in ("bhop", "measure"):
        props["minimum_mbh"] = {"type": "number", "minimum": 0, "maximum": 500}
    if check == "bhop":
        props["route"] = {
            "type": "array",
            "items": SELECTOR,
            "minItems": 2,
            "maxItems": 1000,
        }
    TOOLS[name] = spec(
        description + " Reports unsupported geometry.",
        props,
        required,
    )

# Keep edit_map for atomic batches; individual tools avoid a large union schema.
for op in OPERATIONS["oneOf"]:
    name = op["properties"]["op"]["const"]
    TOOLS["map_" + name] = spec(
        "Apply "
        + name
        + " with revision check, snapshots and dry_run. "
        + (
            "Replaces the entire source; inspect a checkpoint first."
            if name == "replace_source"
            else "Preserves untouched bytes."
        ),
        {
            "path": MAP,
            "expected_revision": REVISION,
            "dry_run": {"type": "boolean"},
            **{k: v for k, v in op["properties"].items() if k != "op"},
        },
        ["path", "expected_revision", *[k for k in op["required"] if k != "op"]],
        False,
    )

TOOLS.update(
    {
        "timeline_status": spec(
            "Read the saved-file timeline HEAD, pending actions and managed scope. Editor memory/undo stacks are excluded.",
            {},
            [],
        ),
        "action_history": spec(
            "Read permanent indexed action history, including rejected/failed/read-only requests. Follow next_call with through for a finite traversal. Omit through to poll live.",
            {
                "after": {"type": "integer", "minimum": 0},
                "through": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
            },
            [],
        ),
        "inspect_action": spec(
            "Inspect an action's result/error and paginated before/after saved-file hashes; every action ID remains addressable.",
            {"action_id": {"type": "string", "pattern": "^[a-f0-9]{32}$"}, **PAGE},
            ["action_id"],
        ),
        "checkout_action": spec(
            "Restore the saved managed file state after any finalized action, preserving future history for redo. Requires current HEAD. External changes are snapshotted and cause refusal; inspect the preserved action and retry. Unsaved GUI state is excluded.",
            {
                "target": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
                "expected_head": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
                "dry_run": {"type": "boolean"},
            },
            ["target", "expected_head"],
            False,
        ),
        "operation_log": spec(
            "Read paginated permanent action events and errors. Follow next_call with through for a finite traversal. Set legacy for rotated JSONL.",
            {
                **PAGE,
                "through": {"type": "integer", "minimum": 0},
                "legacy": {"type": "boolean"},
            },
            [],
        ),
        "list_artifacts": spec(
            "List history, snapshots, trash tokens, receipts/builds, imports and checkpoints from a stable inventory. Follow next_call including snapshot.",
            {
                **PAGE,
                "category": STRING,
                "snapshot": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
            },
            [],
        ),
        "read_artifact": spec(
            "Read artifact bytes, or select a top-level field from an immutable result JSON. Byte offsets by default; field offsets count entries/characters. Follow next_offset.",
            {
                "path": STRING,
                "field": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Top-level result field; only checksummed .hammer-agent/results JSON supports selection.",
                },
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000000},
            },
            ["path"],
        ),
        "create_checkpoint": spec(
            "Snapshot explicit workspace files/folders, including saved maps, assets and local config. No overwrite. Limits 10000 files, 128 MiB/file, 512 MiB total. Unsaved GUI state is excluded.",
            {
                "paths": {
                    "type": "array",
                    "items": STRING,
                    "minItems": 1,
                    "maxItems": 100,
                },
                "label": STRING,
            },
            ["paths"],
            False,
        ),
        "inspect_checkpoint": spec(
            "Read a checkpoint and current revisions (including null for absent files); review changes before restoring.",
            {"token": STRING},
            ["token"],
        ),
        "restore_checkpoint": spec(
            "Restore checkpoint files/folders after matching every inspected current revision. Keeps a reverse checkpoint and resumable receipt; multi-file restoration is recoverable, not atomic. dry_run previews.",
            {
                "token": STRING,
                "expected_revisions": {
                    "type": "object",
                    "additionalProperties": {"anyOf": [REVISION, {"type": "null"}]},
                },
                "dry_run": {"type": "boolean"},
            },
            ["token", "expected_revisions"],
            False,
        ),
        "resume_recovery": spec(
            "Resume an interrupted checkpoint restore only if every file matches the receipt's before/after hashes. Refuses external changes.",
            {"token": STRING},
            ["token"],
            False,
        ),
        "lock_status": spec(
            "Inspect workspace write-lock owner, timestamp and process liveness without removing it.",
            {},
            [],
        ),
        "recover_lock": spec(
            "Remove the unchanged inspected write lock only when its owner is confirmed dead. Ambiguous liveness fails closed.",
            {"expected_revision": REVISION},
            ["expected_revision"],
            False,
        ),
    }
)

OUTPUT_SCHEMA = schema(
    {
        "ok": {"type": "boolean"},
        "data": {"type": "object"},
        "error": STRING,
        "details": {"type": "object"},
        "warnings": {"type": "array", "items": STRING},
    },
    ["ok"],
)
for name, tool in TOOLS.items():
    tool["outputSchema"] = OUTPUT_SCHEMA
    tool["destructive"] = (
        name
        in {
            "delete_map_file",
            "edit_map",
            "undo_map",
            "redo_map",
            "copy_reference_objects",
            "editor_action",
            "restore_checkpoint",
            "resume_recovery",
            "recover_lock",
            "checkout_action",
            "save_editor",
            "close_editor",
        }
        or name.startswith("map_")
        and name != "map_history"
    )
    tool["openworld"] = name in {
        "import_reference_map",
        "compile_map",
        "open_editor",
        "save_editor",
        "close_editor",
        "inspect_editor",
        "editor_action",
        "capture_editor",
        "rea_probe",
        "entity_catalog",
        "asset_catalog",
        "doctor",
    }


TOOL_GROUPS = ("mapping", "kz", "native", "reference", "recovery")


def tool_group(name):
    if name.startswith("kz_"):
        return "kz"
    if name in {
        "import_reference_map",
        "search_reference_map",
        "copy_reference_objects",
    }:
        return "reference"
    if name in {
        "doctor",
        "compile_map",
        "package_map",
        "open_editor",
        "save_editor",
        "close_editor",
        "inspect_editor",
        "editor_action",
        "capture_editor",
        "rea_probe",
    }:
        return "native"
    if name in {
        "map_history",
        "undo_map",
        "redo_map",
        "timeline_status",
        "action_history",
        "inspect_action",
        "checkout_action",
        "operation_log",
        "list_artifacts",
        "read_artifact",
        "create_checkpoint",
        "inspect_checkpoint",
        "restore_checkpoint",
        "resume_recovery",
        "lock_status",
        "recover_lock",
        "restore_map_file",
    }:
        return "recovery"
    return "mapping"


# Explicit per-tool units and overloaded names take precedence over common help.
for name, fields in {
    "read_map_source": {
        "offset": "Zero-based character offset",
        "limit": "Maximum source characters; default 8000",
    },
    "read_artifact": {
        "offset": "Zero-based byte offset, or entries/characters with field",
        "limit": "Maximum bytes, or entries/characters with field; default 8000, field pages capped at 1000",
    },
    "checkout_action": {"target": "Finalized action ID to restore"},
    "rea_probe": {"target": "Configured executable to inspect with REA"},
    "import_reference_map": {
        "source": "Absolute external VMF/BSP path, or a path relative to the workspace"
    },
    "map_replace_source": {"source": "Complete inspected VMF source text"},
}.items():
    for key, description in fields.items():
        TOOLS[name]["inputSchema"]["properties"][key]["description"] = description


def discover(tool=None, group=None, index=False):
    if tool is not None and tool not in TOOLS:
        raise MapError(
            f"Unknown tool: {str(tool)[:80]}",
            {"code": "UNKNOWN_TOOL", "hint": "Run mapwright --json schema --index."},
        )
    if group is not None and group not in TOOL_GROUPS:
        raise MapError(
            f"Unknown tool group: {group}",
            {"code": "INVALID_ARGUMENT", "hint": "Choose " + ", ".join(TOOL_GROUPS)},
        )
    selected = {
        name: spec
        for name, spec in TOOLS.items()
        if (tool is None or name == tool)
        and (group is None or tool_group(name) == group)
    }
    if tool is not None and not selected:
        raise MapError(f"{tool} belongs to group {tool_group(tool)}, not {group}")
    if index:
        return {
            name: {"group": tool_group(name), "description": spec["description"]}
            for name, spec in selected.items()
        }
    return selected


def validate_arguments(action: str, args: dict):
    import json

    try:
        json.dumps(args, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise MapError("Tool arguments must contain finite JSON values") from exc
    if action not in TOOLS:
        discover(tool=action)
    try:
        jsonschema.Draft202012Validator(TOOLS[action]["inputSchema"]).validate(args)
    except jsonschema.ValidationError as exc:
        # Select the operation branch before explaining a union failure. Never echo
        # arbitrary payloads (source bodies and user keys can be very large).
        if exc.validator == "oneOf" and isinstance(exc.instance, dict):
            op = exc.instance.get("op")
            branch = next(
                (
                    s
                    for s in exc.schema["oneOf"]
                    if s.get("properties", {}).get("op", {}).get("const") == op
                ),
                None,
            )
            if branch is not None:
                nested = next(
                    jsonschema.Draft202012Validator(branch).iter_errors(exc.instance),
                    None,
                )
                if nested is not None:
                    path = [*exc.absolute_path, *nested.absolute_path]
                    exc = nested
                else:
                    path = list(exc.absolute_path)
            else:
                path = [*exc.absolute_path, "op"]
        else:
            path = list(exc.absolute_path)
        if exc.validator == "required":
            missing = next(k for k in exc.validator_value if k not in exc.instance)
            path.append(missing)
            reason = "is required"
        elif exc.validator == "type":
            reason = "must have type " + str(exc.validator_value)
        elif exc.validator == "oneOf":
            reason = (
                "must name a supported edit operation; inspect the selected tool schema"
            )
        else:
            reason = (
                exc.message
                if len(exc.message) <= 200
                else f"fails {exc.validator} constraint"
            )
        location = (
            "".join(
                f"[{p}]" if isinstance(p, int) else ("." if i else "") + str(p)[:60]
                for i, p in enumerate(path)
            )[:160]
            or "arguments"
        )
        raise MapError(
            f"Invalid {action} argument: {location} {reason}",
            {
                "code": "INVALID_ARGUMENT",
                "field": location,
                "schema_tool": action,
                "hint": f"Run mapwright --json schema --tool {action}.",
            },
        ) from exc


def _execute(project: Project, config: dict, action: str, args: dict) -> dict:
    values = dict(args)
    values.pop("response_mode", None)
    path = values.pop("path", None)
    if action == "package_map":
        from .delivery import package_map

        return package_map(project, **values)
    if action in {
        "timeline_status",
        "action_history",
        "inspect_action",
        "checkout_action",
    }:
        from . import timeline

        if action == "checkout_action":
            return timeline.checkout(project, config, **values)
        ledger = timeline.Timeline(project)
        return {
            "timeline_status": ledger.status,
            "action_history": ledger.history,
            "inspect_action": ledger.inspect,
        }[action](**values)
    if action in KZ_TOOLS:
        from . import kz

        check = KZ_TOOLS[action][0]
        return (
            kz.test_plan(project, path)
            if check == "test_plan"
            else kz.run(project, path, check, **values)
        )
    if action.startswith("map_") and action != "map_history":
        expected = values.pop("expected_revision")
        dry = values.pop("dry_run", False)
        return project.apply(path, expected, [{"op": action[4:], **values}], dry)
    if action in {
        "operation_log",
        "list_artifacts",
        "read_artifact",
        "create_checkpoint",
        "inspect_checkpoint",
        "restore_checkpoint",
        "resume_recovery",
        "lock_status",
        "recover_lock",
    }:
        from . import workspace

        method = {
            "operation_log": workspace.operations,
            "list_artifacts": workspace.artifacts,
            "read_artifact": workspace.read_artifact,
            "create_checkpoint": workspace.checkpoint,
            "inspect_checkpoint": workspace.checkpoint_status,
            "restore_checkpoint": workspace.restore_checkpoint,
            "resume_recovery": workspace.resume_recovery,
            "lock_status": workspace.lock_status,
            "recover_lock": workspace.recover_lock,
        }[action]
        if action == "read_artifact":
            values["path"] = path
        return method(project, **values)
    if action == "list_map_files":
        return project.files(**values)
    if action == "read_map_source":
        values.setdefault("limit", 8000)
        return project.source(path, **values)
    if action == "delete_map_file":
        return project.delete_file(path, **values)
    if action == "restore_map_file":
        return project.restore_file(**values)
    if action in (
        "import_reference_map",
        "search_reference_map",
        "copy_reference_objects",
    ):
        from . import reference

        if action == "import_reference_map":
            import zipfile

            try:
                return reference.import_map(project, config, **values)
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
                raise backend.BackendError(f"Reference import failed: {exc}") from exc
        if action == "search_reference_map":
            return reference.search(project, path, **values)
        return reference.copy_objects(project, config=config, **values)
    if action in ("inspect_editor", "editor_action", "capture_editor"):
        if action == "capture_editor":
            from . import windows as native
        else:
            from . import desktop as native

        try:
            return getattr(native, action)(project, config, **values)
        except backend.BackendError:
            raise
        except Exception as exc:
            # Native binding exceptions are not necessarily OSError subclasses.
            raise backend.BackendError(
                f"Native editor operation failed: {exc}"
            ) from exc
    if action == "doctor":
        return backend.doctor(project, config)
    if action == "create_map":
        return project.create(path, **values)
    if action == "inspect_map":
        return project.inspect(path, **values)
    if action == "inspect_object":
        return project.object(path, values["id"], values.get("kind"))
    if action == "validate_map":
        return project.validate(path)
    if action == "edit_map":
        return project.apply(path, **values)
    if action == "map_history":
        return project.history(path, **values)
    if action in ("undo_map", "redo_map"):
        return project.restore(path, values["expected_revision"], action.split("_")[0])
    if action == "compile_map":
        return backend.compile_map(project, config, path, **values)
    if action == "open_editor":
        return backend.open_editor(project, config, path, **values)
    if action in {"save_editor", "close_editor"}:
        return getattr(backend, action)(project, config, **values)
    if action == "entity_catalog":
        return catalog.entities(project, config, **values)
    if action == "asset_catalog":
        return catalog.assets(project, config, **values)
    return backend.rea_probe(project, config, **values)


def execute(project: Project, config: dict, action: str, args: dict) -> dict:
    from . import timeline

    mutating = action in TOOLS and not TOOLS[action]["readonly"]
    # Lock recovery has to inspect/remove the existing lock itself.
    if action == "recover_lock" or (
        action != "checkout_action" and isinstance(args, dict) and args.get("dry_run")
    ):
        mutating = False
    return timeline.run(
        project,
        config,
        action,
        args,
        lambda: _execute(project, config, action, args),
        mutating=mutating,
        validate=lambda: validate_arguments(action, args),
    )
