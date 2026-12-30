"""Bound transport context while retaining immutable, byte-pageable evidence."""

import json
from itertools import islice

from .project import atomic_write, digest

MAX_RESULT_BYTES = 32768


def serialized(value):
    return json.dumps(
        value, ensure_ascii=True, allow_nan=False, separators=(",", ":")
    ).encode("ascii")


def bounded(project, result, mode="bounded", budget=MAX_RESULT_BYTES):
    raw = serialized(result)
    if mode == "full" or len(raw) <= budget:
        return result
    revision = digest(raw)
    artifact = project.confined(f".hammer-agent/results/{revision}.json")
    try:
        atomic_write(artifact, raw, exclusive=True)
    except FileExistsError:
        from .streams import file_digest

        if file_digest(artifact) != revision:
            raise ValueError("Immutable result artifact checksum mismatch")
    if len(raw) >= 256 * 1024:
        write_index(project, revision, result, raw)
    preview, omitted, counts = {}, [], {}
    for key, value in result.items():
        size = len(serialized(value))
        if size <= 1024:
            preview[key] = value
        else:
            omitted.append(key)
            if isinstance(value, (list, dict, str)):
                counts[key] = len(value)
            if key in {
                "findings",
                "warnings",
                "errors",
                "unsupported_geometry",
            } and isinstance(value, list):
                preview[key] = [
                    (
                        item
                        if len(serialized(item)) <= 1024
                        else {"preview": str(item)[:240]}
                    )
                    for item in value[:3]
                ]
    if "source" in omitted:
        preview["source_complete"] = False
    if "value" in omitted:
        preview["field_complete"] = False
    preview["response"] = {
        "truncated": True,
        "omitted_fields": omitted,
        "totals": counts,
        "artifact": {
            "path": artifact.relative_to(project.root).as_posix(),
            "revision": revision,
            "bytes": len(raw),
            "encoding": "ascii",
        },
        "read_tool": "read_artifact",
        "page_limit": 8000,
        "detail": "Select an omitted field with read_artifact field=NAME and follow next_offset. Read all relevant findings before verification claims; whole-source replacement requires complete source. Raw byte pages and response_mode=full retain the exact result.",
    }
    if omitted:
        preview["response"]["next_call"] = {
            "tool": "read_artifact",
            "arguments": {
                "path": artifact.relative_to(project.root).as_posix(),
                "field": omitted[0],
                "limit": 20,
            },
        }
    for key in sorted(preview, key=lambda k: len(serialized(preview[k])), reverse=True):
        if len(serialized(preview)) <= budget:
            break
        if key not in {
            "response",
            "timeline",
            "valid",
            "complete",
            "field_complete",
            "revision",
            "status",
            "token",
            "recovery_token",
            "action_id",
            "head",
        }:
            preview.pop(key)
            if key not in omitted:
                omitted.append(key)
    return preview


def index_path(project, revision):
    return project.confined(f".hammer-agent/result-index/{revision}.json")


def write_index(project, revision, result, raw):
    """Index ranges in the original compact ASCII JSON, without copying evidence."""
    path = index_path(project, revision)
    if path.exists():
        return
    fields = {}
    cursor = 1
    for key, value in result.items():
        if not isinstance(key, str) or isinstance(value, tuple):
            return
        cursor += len(serialized(key)) + 1
        chunks = []
        if isinstance(value, (list, dict, str)):
            unit = "characters" if isinstance(value, str) else "entries"
            step = 32768 if isinstance(value, str) else 128
            total = len(value)
            opening = raw[cursor : cursor + 1]
            cursor += 1
            items = iter(value.items()) if isinstance(value, dict) else None
            for i in range(0, total, step):
                part = (
                    dict(islice(items, step))
                    if items is not None
                    else value[i : i + step]
                )
                encoded = serialized(part)[1:-1]
                if i and opening != b'"':
                    cursor += 1
                if not raw.startswith(encoded, cursor):
                    return  # Noncanonical input can still use the legacy reader.
                chunks.append([cursor, len(encoded), digest(encoded)])
                cursor += len(encoded)
            cursor += 1
        else:
            unit, step, total, opening = "values", 1, 1, b""
            encoded = serialized(value)
            chunks.append([cursor, len(encoded), digest(encoded)])
            cursor += len(encoded)
        fields[key] = [unit, total, step, opening.decode(), chunks]
        cursor += 1
    if cursor != len(raw):
        return
    data = serialized([revision, fields])
    try:
        atomic_write(path, digest(data).encode() + b"\n" + data, exclusive=True)
    except FileExistsError:
        pass


def indexed_page(source, index, field, offset, limit):
    from .streams import copy_hash
    from .vmf import MapError

    checksum, _, data = index.read_bytes().partition(b"\n")
    if digest(data).encode() != checksum:
        raise MapError("Result index checksum mismatch")
    revision, fields = json.loads(data)
    with source.open("rb") as stream:
        # Keep full evidence verification, including bytes outside this page.
        if revision != source.stem or copy_hash(stream) != revision:
            raise MapError("Immutable result artifact checksum mismatch")
        if field not in fields:
            return None
        unit, total, step, opening, chunks = fields[field]
        closing = {'"': '"', "[": "]", "{": "}", "": ""}[opening]
        page = {'"': "", "[": [], "{": {}, "": None}[opening]
        end = min(offset + limit, total)
        for i in range(offset // step, (end + step - 1) // step):
            start, size, expected = chunks[i]
            stream.seek(start)
            raw = stream.read(size)
            if digest(raw) != expected:
                raise MapError("Immutable result chunk checksum mismatch")
            part = json.loads(opening + raw.decode("ascii") + closing)
            lo, hi = max(0, offset - i * step), end - i * step
            if isinstance(part, dict):
                page.update(islice(part.items(), lo, hi))
            elif opening:
                page += part[lo:hi]
            else:
                page = part
        return page, total, unit


def read_field(project, source, field, offset=0, limit=20):
    """Select one field without sending unrelated result data to the agent."""
    from .vmf import MapError

    relative = source.relative_to(project.root)
    if (
        relative.parent.as_posix() != ".hammer-agent/results"
        or source.suffix != ".json"
    ):
        raise MapError(
            "Field selection requires an immutable .hammer-agent/results JSON artifact"
        )
    limit = min(limit, 1000)
    index = index_path(project, source.stem)
    if index.is_file():
        selected = indexed_page(source, index, field, offset, limit)
    else:
        raw = source.read_bytes()
        if digest(raw) != source.stem:
            raise MapError("Immutable result artifact checksum mismatch")
        document = json.loads(raw)
        selected = None
        if field in document:
            value = document[field]
            if isinstance(value, dict):
                start = min(offset, len(value))
                end = min(offset + limit, len(value))
                selected = (
                    dict(islice(value.items(), start, end)),
                    len(value),
                    "entries",
                )
            elif isinstance(value, (list, str)):
                selected = (
                    value[offset : offset + limit],
                    len(value),
                    "characters" if isinstance(value, str) else "entries",
                )
            else:
                selected = value if offset == 0 else None, 1, "values"
    if selected is None:
        raise MapError(
            f"Unknown result field: {field[:80]}",
            {
                "code": "INVALID_ARGUMENT",
                "hint": "Select a name from response.omitted_fields.",
            },
        )
    page, total, unit = selected
    next_offset = offset + limit if offset + limit < total else None
    result = {
        "path": relative.as_posix(),
        "revision": source.stem,
        "field": field,
        "value": page,
        "offset": offset,
        "total": total,
        "unit": unit,
        "next_offset": next_offset,
        "field_complete": offset == 0 and next_offset is None,
    }
    if next_offset is not None:
        result["next_call"] = {
            "tool": "read_artifact",
            "arguments": {
                "path": relative.as_posix(),
                "field": field,
                "offset": next_offset,
                "limit": limit,
            },
        }
    return result
