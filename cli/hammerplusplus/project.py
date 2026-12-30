"""Workspace boundary, optimistic revisions, durable history and atomic writes."""

from __future__ import annotations

from base64 import b64decode, b64encode
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
from datetime import datetime, timezone
import uuid

from . import vmf
from .cache import Cache


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def decode(data: bytes) -> tuple[str, str]:
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return data.decode("cp1252"), "cp1252"


def resolved_path(path: str | Path, *, strict: bool = False) -> Path:
    path = Path(path).resolve(strict=strict)
    # Windows realpath can retain its optional extended prefix if another
    # thread creates a previously missing directory during resolution.
    # Normalize both workspace and candidate after following junctions.
    if os.name == "nt":
        value = str(path)
        if value.startswith("\\\\?\\UNC\\"):
            path = Path("\\\\" + value[8:])
        elif value.startswith("\\\\?\\") and len(value) > 6 and value[5:7] == ":\\":
            path = Path(value[4:])
    return path


def atomic_write(path: Path, data: bytes, *, exclusive: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".hammer-agent-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if exclusive:
            os.link(temporary, path)
        else:
            os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class Project:
    def __init__(self, root: str | Path):
        self.root = resolved_path(root, strict=True)
        if not self.root.is_dir():
            raise vmf.MapError("Workspace must be an existing directory")
        self.session_id = uuid.uuid4().hex
        self._lock_state = threading.local()
        self._decoded = Cache(8 * 1024 * 1024)
        self._views = Cache(32 * 1024 * 1024)
        self._searches = Cache(8 * 1024 * 1024)
        self._catalogs = Cache(16 * 1024 * 1024)

    def confined(self, name: str | Path) -> Path:
        path = resolved_path(self.root / name)
        if not path.is_relative_to(self.root) or path == self.root:
            raise vmf.MapError("Path must be inside the configured workspace")
        return path

    def map_path(self, name: str) -> Path:
        path = self.confined(name)
        if (
            path.suffix.lower() != ".vmf"
            or ".hammer-agent" in path.relative_to(self.root).parts
        ):
            raise vmf.MapError(
                "Map path must end in .vmf and stay outside .hammer-agent"
            )
        return path

    @contextmanager
    def locked(self):
        # The action coordinator owns the outer transaction; existing map and
        # checkpoint methods may enter it again on the same worker thread.
        depth = getattr(self._lock_state, "depth", 0)
        if depth:
            if not getattr(self._lock_state, "action", False):
                raise vmf.MapError("Workspace is locked by another write")
            self._lock_state.depth += 1
            try:
                yield
            finally:
                self._lock_state.depth -= 1
            return
        state = self.confined(".hammer-agent")
        state.mkdir(exist_ok=True)
        lock = self.confined(".hammer-agent/write.lock")
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise vmf.MapError(
                "Workspace is locked by another write; after a crash verify its owner before removing .hammer-agent/write.lock"
            ) from exc
        try:
            with os.fdopen(fd, "w") as stream:
                stream.write(
                    json.dumps(
                        {
                            "pid": os.getpid(),
                            "session_id": self.session_id,
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                )
                stream.flush()
                os.fsync(stream.fileno())
            self._lock_state.depth = 1
            yield
        finally:
            self._lock_state.depth = 0
            lock.unlink()

    @contextmanager
    def action_locked(self):
        """Only the shared dispatcher may authorize nested implementation writes."""
        with self.locked():
            previous = getattr(self._lock_state, "action", False)
            self._lock_state.action = True
            try:
                yield
            finally:
                self._lock_state.action = previous

    def read(self, name: str) -> tuple[Path, bytes, str, str]:
        return self._read(name)[:4]

    def _read(self, name):
        path = self.map_path(name)
        if path.stat().st_size > 64 * 1024 * 1024:
            raise vmf.MapError("VMF exceeds the 64 MiB editing limit")
        data = path.read_bytes()
        if len(data) > 64 * 1024 * 1024:
            raise vmf.MapError("VMF exceeds the 64 MiB editing limit")
        revision = digest(data)
        decoded = self._decoded.get(revision)
        if decoded is None:
            decoded = decode(data)
            self._decoded.put(revision, decoded)
        text, encoding = decoded
        return path, data, text, encoding, revision

    def view(self, name: str, *, inspection=False):
        path, data, text, encoding, revision = self._read(name)
        view = self._views.get(revision)
        if view is None and inspection:
            view = self._views.get(("pages", revision))
        if view is None:
            root = vmf.parse(text)
            view = {
                "root": root,
                "index": vmf.id_index(root),
                "revision": revision,
                **vmf.inspection_index(root),
            }
            if not self._views.put(revision, view) and inspection:
                # Keep only independently decodable object descriptions and
                # their byte spans under the same LRU budget as full trees.
                summaries = bytearray()
                spans = []
                for node in view["objects"]:
                    start = len(summaries)
                    try:
                        summaries.extend(
                            json.dumps(
                                vmf.describe(node), separators=(",", ":")
                            ).encode()
                        )
                    except ValueError:
                        break  # Preserve page-local errors on malformed maps.
                    if len(summaries) > self._views.budget:
                        break
                    spans.append((start, len(summaries)))
                else:
                    self._views.put(
                        ("pages", revision),
                        {
                            "revision": revision,
                            "counts": view["counts"],
                            "classnames": view["classnames"],
                            "objects": spans,
                            "summaries": summaries,
                        },
                    )
        return path, data, text, encoding, view

    def inspect(self, name: str, offset: int = 0, limit: int = 100) -> dict:
        if offset < 0 or not 1 <= limit <= 1000:
            raise vmf.MapError(
                "offset must be nonnegative and limit between 1 and 1000"
            )
        path, _, _, _, view = self.view(name, inspection=True)
        return {
            "path": str(path),
            "revision": view["revision"],
            **vmf.inspection_page(view, offset, limit),
        }

    def object(self, name: str, object_id: int, kind: str | None = None) -> dict:
        _, _, text, _, view = self.view(name)
        node = vmf.find_id(view["root"], object_id, kind, index=view["index"])
        return {
            "revision": view["revision"],
            **vmf.describe(node),
            "source": text[node.start : node.end],
        }

    def validate(self, name: str) -> dict:
        _, data, text, _ = self.read(name)
        return {"revision": digest(data), **vmf.validate(text)}

    def source(
        self,
        name: str,
        offset: int = 0,
        limit: int = 100000,
        expected_revision: str | None = None,
    ) -> dict:
        _, data, text, encoding = self.read(name)
        if expected_revision is not None and digest(data) != expected_revision:
            raise vmf.MapError("Revision conflict; restart source pagination")
        if offset < 0 or not 1 <= limit <= 1000000:
            raise vmf.MapError(
                "offset must be nonnegative, limit between 1 and 1000000"
            )
        return {
            "revision": digest(data),
            "encoding": encoding,
            "source": text[offset : offset + limit],
            "source_complete": offset == 0 and len(text) <= limit,
            "offset": offset,
            "total_characters": len(text),
            "next_offset": offset + limit if offset + limit < len(text) else None,
        }

    def files(self, query: str = "", limit: int = 100) -> dict:
        if not 1 <= limit <= 1000:
            raise vmf.MapError("limit must be between 1 and 1000")
        rows = []
        for folder, dirs, files in os.walk(self.root, followlinks=False):
            dirs[:] = [
                d
                for d in dirs
                if d
                not in {".git", ".venv", ".hammer-agent", "node_modules", "__pycache__"}
                and (Path(folder) / d).resolve().is_relative_to(self.root)
            ]
            for filename in files:
                p = Path(folder) / filename
                if (
                    p.suffix.lower() in {".vmf", ".bsp", ".map", ".rmf"}
                    and query.casefold() in str(p.relative_to(self.root)).casefold()
                ):
                    if not p.resolve().is_relative_to(self.root):
                        continue
                    rows.append(
                        {
                            "path": p.relative_to(self.root).as_posix(),
                            "bytes": p.stat().st_size,
                            "format": p.suffix[1:].lower(),
                        }
                    )
        rows.sort(key=lambda r: r["path"])
        return {
            "total": len(rows),
            "files": rows[:limit],
            "truncated": len(rows) > limit,
        }

    def delete_file(self, name: str, expected_revision: str) -> dict:
        with self.locked():
            path, data, _, _ = self.read(name)
            if digest(data) != expected_revision:
                raise vmf.MapError("Revision conflict; inspect again before deleting")
            self.snapshot(expected_revision, data)
            token = os.urandom(16).hex()
            receipt = {
                "path": str(path.relative_to(self.root)),
                "revision": expected_revision,
                "token": token,
                "status": "prepared",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            from .reference import receipt_path

            link = receipt_path(self, path)
            if link.exists():
                receipt["reference_bytes"] = b64encode(link.read_bytes()).decode(
                    "ascii"
                )
            atomic_write(
                self.confined(f".hammer-agent/trash/{token}.json"),
                json.dumps(receipt).encode(),
            )
            if path.read_bytes() != data:
                raise vmf.MapError("Map changed before deletion")
            path.unlink()
            link.unlink(missing_ok=True)
            receipt["status"] = "deleted"
            atomic_write(
                self.confined(f".hammer-agent/trash/{token}.json"),
                json.dumps(receipt).encode(),
            )
        return {
            **{
                key: value for key, value in receipt.items() if key != "reference_bytes"
            },
            "deleted": True,
            "recovery": "restore_map_file with this token",
        }

    def restore_file(self, token: str) -> dict:
        if len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
            raise vmf.MapError("Invalid deletion token")
        with self.locked():
            receipt = json.loads(
                self.confined(f".hammer-agent/trash/{token}.json").read_text()
            )
            path = self.map_path(receipt["path"])
            from .reference import receipt_path

            link = receipt_path(self, path)
            raw_link = None
            if "reference_bytes" in receipt:
                raw_link = b64decode(receipt["reference_bytes"], validate=True)
            elif "reference" in receipt:
                raw_link = json.dumps(receipt["reference"]).encode()
            atomic_write(path, self.snapshot(receipt["revision"]), exclusive=True)
            if raw_link is None:
                link.unlink(missing_ok=True)
            else:
                atomic_write(link, raw_link)
            receipt["status"] = "restored"
            atomic_write(
                self.confined(f".hammer-agent/trash/{token}.json"),
                json.dumps(receipt).encode(),
            )
        return self.inspect(receipt["path"])

    def create(self, name: str, template: str = "empty") -> dict:
        if template not in ("empty", "csgo-room", "kz-room"):
            raise vmf.MapError("template must be empty, csgo-room or kz-room")
        with self.locked():
            path = self.map_path(name)
            if path.exists():
                raise vmf.MapError("Map already exists; create never overwrites")
            text = vmf.new_map()
            if template in ("csgo-room", "kz-room"):
                # Give generated rooms a saved view inside their playable volume
                # for a useful, reproducible terminal capture.
                camera = vmf.parse(text).blocks("cameras")[0]
                text = vmf.replace(
                    text,
                    [
                        (
                            camera.start,
                            camera.end,
                            vmf.block(
                                "cameras",
                                {"activecamera": "0"},
                                vmf.block(
                                    "camera",
                                    {
                                        "position": "[-256 -256 96]",
                                        "look": "[128 0 64]",
                                    },
                                ),
                            ),
                        )
                    ],
                )
                operations = [
                    dict(op="add_room", min=[-512, -512, 0], max=[512, 512, 256]),
                    dict(
                        op="add_entity",
                        classname="info_player_terrorist",
                        origin=[-128, 0, 16],
                        properties={"angles": "0 0 0", "enabled": "1"},
                    ),
                    dict(
                        op="add_entity",
                        classname="info_player_counterterrorist",
                        origin=[128, 0, 16],
                        properties={"angles": "0 180 0", "enabled": "1"},
                    ),
                    dict(
                        op="add_entity",
                        classname="light",
                        origin=[0, 0, 192],
                        properties={
                            "_light": "255 244 220 600",
                            "_constant_attn": "0",
                            "_linear_attn": "0",
                            "_quadratic_attn": "1",
                        },
                    ),
                ]
                for op in operations:
                    text, _ = vmf.mutate(text, op)
            if template == "kz-room":
                text, _ = vmf.mutate(
                    text,
                    dict(
                        op="set_properties",
                        id=1,
                        kind="world",
                        properties={"climb_mapping_api_version": "1"},
                    ),
                )
                text, _ = vmf.mutate(
                    text,
                    dict(
                        op="add_entity",
                        classname="info_teleport_destination",
                        origin=[-384, 0, 16],
                        properties={"targetname": "climb_start", "angles": "0 0 0"},
                    ),
                )
                for zone_name, lo, hi in (
                    ("climb_startzone", [-448, -128, 0], [-320, 128, 32]),
                    ("climb_endzone", [320, -128, 0], [448, 128, 32]),
                ):
                    text, result = vmf.mutate(
                        text,
                        dict(
                            op="add_entity",
                            classname="trigger_multiple",
                            origin=[0, 0, 0],
                            properties={
                                "targetname": zone_name,
                                "spawnflags": "1",
                                "wait": "0",
                            },
                        ),
                    )
                    text, _ = vmf.mutate(
                        text,
                        dict(
                            op="add_box",
                            min=lo,
                            max=hi,
                            material="tools/toolstrigger",
                            parent_id=result["ids"][0],
                            parent_kind="entity",
                        ),
                    )
            data = text.replace("\n", "\r\n").encode("utf-8")
            from .reference import receipt_path

            # A previously removed map can have an orphaned import link.
            receipt_path(self, path).unlink(missing_ok=True)
            # Publish the completed file exclusively, never an incomplete new map.
            atomic_write(path, data, exclusive=True)
        return self.inspect(name)

    def journal_path(self, path: Path) -> Path:
        # Enumerate actual component spellings rather than assuming that the OS
        # determines case sensitivity (Windows directories can be sensitive too).
        path = self.canonical_map_path(path)
        key = digest(("journal-v2/" + path.relative_to(self.root).as_posix()).encode())
        return self.confined(f".hammer-agent/history/{key}.json")

    def canonical_map_path(self, path: Path) -> Path:
        path = self.confined(path)
        current = self.root
        for part in path.relative_to(self.root).parts:
            candidate = current / part
            if current.is_dir():
                entries = list(current.iterdir())
                exact = next((p for p in entries if p.name == part), None)
                if exact is not None:
                    candidate = exact
                elif candidate.exists():
                    aliases = [p for p in entries if p.samefile(candidate)]
                    if len(aliases) == 1:
                        candidate = aliases[0]
            current = candidate
        return current

    def legacy_history(
        self, path: Path, *, recover: bool, only_pending: bool = False
    ) -> dict | None:
        key = digest(str(path.relative_to(self.root)).casefold().encode())
        journal = self.confined(f".hammer-agent/history/{key}.json")
        if not journal.exists():
            return None
        state = json.loads(journal.read_text("utf-8"))
        if state.get("migrated_to"):
            return None
        if (
            only_pending
            and state.get("migration_pending") != self.journal_path(path).name
        ):
            return None
        recorded = state.get("path") or state.get("pending", {}).get("state", {}).get(
            "path"
        )
        if recorded:
            if (
                self.canonical_map_path(self.map_path(recorded)).as_posix()
                != path.as_posix()
            ):
                return None
        else:
            candidates = [self.root]
            for part in path.relative_to(self.root).parts:
                candidates = [
                    child
                    for parent in candidates
                    if parent.is_dir()
                    for child in parent.iterdir()
                    if child.name.casefold() == part.casefold()
                    and not child.is_symlink()
                ]
            if [p.as_posix() for p in candidates] != [path.as_posix()]:
                raise vmf.MapError(
                    f"Ambiguous legacy history retained at {journal}; identify its map before migrating"
                )
            hashes = {
                entry[k]
                for entry in state.get("entries", [])
                for k in ("before", "after")
            }
            hashes.update(state.get("pending", {}).get(k) for k in ("before", "after"))
            if hashes - {None} and (
                not path.exists() or digest(path.read_bytes()) not in hashes
            ):
                raise vmf.MapError(
                    f"Unidentified legacy history retained at {journal}; external map changes prevent migration"
                )
        state = {
            **state,
            "path": path.relative_to(self.root).as_posix(),
            "journal_version": 2,
        }
        if recover:
            from .timeline import track_file

            track_file(self, journal)
            destination = self.journal_path(path)
            atomic_write(
                journal,
                json.dumps({**state, "migration_pending": destination.name}).encode(),
            )
            if not destination.exists():
                migrated = {k: v for k, v in state.items() if k != "migration_pending"}
                atomic_write(destination, json.dumps(migrated).encode(), exclusive=True)
            # Keep all original evidence. The marker prevents resurrection when a
            # timeline checkout intentionally removes the migrated journal.
            atomic_write(
                journal,
                json.dumps(
                    {
                        **{k: v for k, v in state.items() if k != "migration_pending"},
                        "migrated_to": destination.name,
                    }
                ).encode(),
            )
        return state

    def snapshot(self, revision: str, data: bytes | None = None) -> bytes:
        if len(revision) != 64 or any(c not in "0123456789abcdef" for c in revision):
            raise vmf.MapError("Invalid snapshot revision")
        path = self.confined(f".hammer-agent/snapshots/{revision}.vmf")
        if data is not None:
            if digest(data) != revision:
                raise vmf.MapError("Snapshot checksum mismatch")
            if not path.exists():
                atomic_write(path, data)
        result = path.read_bytes()
        if digest(result) != revision:
            raise vmf.MapError("Snapshot checksum mismatch")
        return result

    def load_history(self, path: Path, *, recover: bool = True) -> dict:
        path = self.canonical_map_path(path)
        journal = self.journal_path(path)
        if not journal.exists():
            state = self.legacy_history(path, recover=recover)
            if state is None:
                return {"entries": [], "position": 0}
        else:
            if recover:
                self.legacy_history(path, recover=True, only_pending=True)
            state = json.loads(journal.read_text("utf-8"))
        if "pending" in state:
            pending = state["pending"]
            current = digest(path.read_bytes())
            if current == pending["after"]:
                state = pending["state"]
            elif current == pending["before"]:
                state.pop("pending")
            else:
                raise vmf.MapError(
                    "Interrupted transaction and external edit detected; snapshots retained for manual recovery"
                )
            if recover:
                atomic_write(journal, json.dumps(state).encode())
        return state

    def publish(self, path: Path, before: bytes, after: bytes, old: dict, state: dict):
        from .reference import read_import_json, receipt_path

        state = {
            **state,
            "path": self.canonical_map_path(path).relative_to(self.root).as_posix(),
            "journal_version": 2,
        }
        before_hash, after_hash = digest(before), digest(after)
        link = receipt_path(self, path)
        association = read_import_json(link)
        self.snapshot(before_hash, before)
        self.snapshot(after_hash, after)
        if path.read_bytes() != before:
            raise vmf.MapError("Map changed during transaction; inspect and retry")
        journal = self.journal_path(path)
        pending = {
            **old,
            "pending": {"before": before_hash, "after": after_hash, "state": state},
        }
        atomic_write(journal, json.dumps(pending).encode())
        if path.read_bytes() != before:
            atomic_write(journal, json.dumps(old).encode())
            raise vmf.MapError("Map changed during transaction; inspect and retry")
        atomic_write(path, after)
        atomic_write(journal, json.dumps(state).encode())
        if association and association.get("active_revision") == before_hash:
            association["active_revision"] = after_hash
            atomic_write(link, json.dumps(association).encode())

    def apply(
        self,
        name: str,
        expected_revision: str,
        operations: list[dict],
        dry_run: bool = False,
    ) -> dict:
        if not isinstance(operations, list) or not 1 <= len(operations) <= 1000:
            raise vmf.MapError("operations must be an array of 1 to 1000 edit objects")
        with self.locked():
            path, before, text, encoding = self.read(name)
            if digest(before) != expected_revision:
                raise vmf.MapError(
                    "Revision conflict; inspect the map again before editing"
                )
            text, results = vmf.mutate_many(text, operations)
            validation = vmf.validate(text)
            if not validation["valid"]:
                raise vmf.MapError(
                    "Transaction would produce invalid VMF: "
                    + "; ".join(validation["errors"])
                )
            try:
                after = text.encode(encoding)
            except UnicodeEncodeError as exc:
                raise vmf.MapError(
                    f"Edited values cannot be encoded as {encoding}"
                ) from exc
            if len(after) > 64 * 1024 * 1024:
                raise vmf.MapError("Edited VMF exceeds the 64 MiB editing limit")
            revision = digest(after)
            if not dry_run and after != before:
                old = self.load_history(path)
                if old["position"] < len(old["entries"]):
                    branch = self.confined(
                        f".hammer-agent/history/abandoned-{uuid.uuid4().hex}.json"
                    )
                    atomic_write(
                        branch,
                        json.dumps(
                            {
                                "path": str(path.relative_to(self.root)),
                                "timestamp": datetime.now(timezone.utc).isoformat(),
                                **old,
                            }
                        ).encode(),
                        exclusive=True,
                    )
                entries = old["entries"][: old["position"]]
                entries.append(
                    {
                        "before": expected_revision,
                        "after": revision,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "session_id": self.session_id,
                        "operations": [
                            (
                                {
                                    "op": "replace_source",
                                    "source_revision": digest(op["source"].encode()),
                                }
                                if op.get("op") == "replace_source"
                                else op
                            )
                            for op in operations
                        ],
                    }
                )
                self.publish(
                    path,
                    before,
                    after,
                    old,
                    {
                        "path": str(path.relative_to(self.root)),
                        "entries": entries,
                        "position": len(entries),
                    },
                )
        return {
            "path": str(path),
            "previous_revision": expected_revision,
            "revision": revision,
            "dry_run": dry_run,
            "results": results,
            "validation": validation,
        }

    def history(
        self,
        name: str,
        offset: int = 0,
        limit: int = 100,
        expected_history_revision: str | None = None,
    ) -> dict:
        if offset < 0 or not 1 <= limit <= 1000:
            raise vmf.MapError(
                "offset must be nonnegative and limit between 1 and 1000"
            )
        path, data, _, _ = self.read(name)
        state = self.load_history(path, recover=False)
        history_revision = digest(json.dumps(state, sort_keys=True).encode())
        if (
            expected_history_revision is not None
            and history_revision != expected_history_revision
        ):
            raise vmf.MapError("History revision conflict; restart history pagination")
        entries = state["entries"]
        return {
            "revision": digest(data),
            "history_revision": history_revision,
            **state,
            "entries": entries[offset : offset + limit],
            "total": len(entries),
            "offset": offset,
            "next_offset": offset + limit if offset + limit < len(entries) else None,
        }

    def restore(self, name: str, expected_revision: str, direction: str) -> dict:
        if direction not in ("undo", "redo"):
            raise vmf.MapError("direction must be undo or redo")
        with self.locked():
            path, before, _, _ = self.read(name)
            if digest(before) != expected_revision:
                raise vmf.MapError("Revision conflict; inspect the map again")
            old = self.load_history(path)
            entries, pos = old["entries"], old["position"]
            if direction == "undo":
                if pos == 0:
                    raise vmf.MapError("Nothing to undo")
                entry, dest, source = entries[pos - 1], "before", "after"
                new_pos = pos - 1
            else:
                if pos == len(entries):
                    raise vmf.MapError("Nothing to redo")
                entry, dest, source = entries[pos], "after", "before"
                new_pos = pos + 1
            if entry[source] != expected_revision:
                raise vmf.MapError(
                    "External map changes detected; history cannot overwrite them"
                )
            after = self.snapshot(entry[dest])
            self.publish(
                path, before, after, old, {"entries": entries, "position": new_pos}
            )
        return {
            "path": str(path),
            "revision": digest(after),
            "direction": direction,
            "position": new_pos,
        }
