"""Maintenance regressions using disposable authoring and delivery fixtures."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
import zipfile

from cli.hammerplusplus import api, reference, results, timeline, vmf, workspace
from cli.hammerplusplus.backend import BackendError
from cli.hammerplusplus.project import Project, digest


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = Project(self.root)

    def call(self, tool, **args):
        return api.execute(self.project, {}, tool, args)

    def test_package_limit_and_relative_manifest(self):
        build = self.root / "build"
        build.mkdir()
        receipt = {
            "assets": {"complete": True},
            "source": str(self.root),
            "stages": [{"command": str(build)}],
        }
        for ext in ("bsp", "nav"):
            path = build / ("demo." + ext)
            path.write_bytes(b"x" * 10000 if ext == "bsp" else b"")
            receipt[ext] = {"path": str(path), "revision": digest(path.read_bytes())}
        local = build / "receipt.json"
        local.write_text(json.dumps(receipt))
        size = self.call("package_map", build_dir="build", output="first.zip")["bytes"]
        with patch.object(timeline, "MAX_BYTES", size):
            self.assertTrue(
                self.call("package_map", build_dir="build", output="exact.zip")[
                    "verified"
                ]
            )
        with zipfile.ZipFile(self.root / "exact.zip") as archive:
            manifest = json.loads(archive.read("mapwright-receipt.json"))
            self.assertNotIn(self.root.name, json.dumps(manifest))
            self.assertEqual(manifest["bsp"]["path"], "maps/demo.bsp")
            self.assertTrue(manifest["nav"]["empty"])
        self.assertEqual(json.loads(local.read_text()), receipt)
        with patch.object(timeline, "MAX_BYTES", size - 1):
            with self.assertRaisesRegex(BackendError, "timeline limit"):
                self.call("package_map", build_dir="build", output="over.zip")
            self.assertFalse((self.root / "over.zip").exists())
            self.assertFalse(list(self.root.glob(".hammer-agent-*")))
            self.call("list_map_files")
            self.assertFalse(timeline.Timeline(self.project).status()["pending"])

    def test_legacy_oversized_pending_snapshot_does_not_block_reads(self):
        ledger = timeline.Timeline(self.project)
        action = ledger.begin("package_map", {})
        action.track("big.zip")
        action.prepare()
        path = self.root / "big.zip"
        path.write_bytes(b"abc")
        with patch.object(timeline, "MAX_BYTES", 2):
            action.fail(ValueError("interrupted"))
            status = self.call("timeline_status")
            self.assertIn("big.zip", status["pending_snapshot_error"])
            self.assertIn("snapshot_required", [x["status"] for x in status["pending"]])
            self.call("list_map_files")
            with self.assertRaises(BackendError):
                self.call("create_map", path="a.vmf")
            self.assertEqual(path.read_bytes(), b"abc")
        self.call("timeline_status")
        self.assertFalse(ledger.status()["pending"])

    def test_checkout_preview_excludes_writer_through_finish(self):
        head = self.call("create_map", path="x.vmf")["timeline"]["head"]
        start, release = Event(), Event()
        finish = timeline.Action.finish

        def wait(action, status, result=None, **kwargs):
            if result and result.get("dry_run"):
                start.set()
                self.assertTrue(release.wait(15))
            return finish(action, status, result, **kwargs)

        with (
            patch.object(timeline.Action, "finish", wait),
            ThreadPoolExecutor(1) as pool,
        ):
            future = pool.submit(
                self.call,
                "checkout_action",
                target=timeline.ROOT,
                expected_head=head,
                dry_run=True,
            )
            try:
                self.assertTrue(start.wait(15))
                with self.assertRaisesRegex(BackendError, "locked"):
                    self.call("create_map", path="y.vmf")
            finally:
                release.set()
            preview = future.result()["timeline"]
        self.assertEqual(preview["head"], head)
        self.assertFalse(preview["changed"])
        self.call("create_map", path="y.vmf")
        ledger = timeline.Timeline(self.project)
        for name, revision in ledger.state(ledger.head()).items():
            self.assertEqual(revision, timeline.file_hash(self.root / name))

    def test_stale_finalizer_retains_evidence_without_replacing_head(self):
        ledger = timeline.Timeline(self.project)
        stale = ledger.begin("checkout_action", {})
        stale.track("x.vmf")
        stale.prepare()
        self.call("create_map", path="x.vmf")
        new = self.call("create_map", path="y.vmf")["timeline"]["head"]
        with self.assertRaisesRegex(vmf.MapError, "HEAD conflict") as error:
            stale.finish("completed")
        stale.fail(error.exception)
        self.assertEqual(ledger.head(), new)
        self.assertEqual(ledger.inspect(stale.id)["status"], "conflicted")
        self.assertFalse(ledger.status()["pending"])

    def test_legacy_jsonl_is_explicit(self):
        folder = self.root / ".hammer-agent"
        folder.mkdir()
        (folder / "operations.jsonl").write_text('{"status":"old"}')
        self.assertEqual(
            self.call("operation_log", legacy=True)["events"], [{"status": "old"}]
        )
        self.assertNotIn({"status": "old"}, self.call("operation_log")["events"])

    def test_import_rejects_bad_ids_before_publication(self):
        src = self.root / "input.vmf"
        dest = self.root / "ref.vmf"
        for count in (0, 25):
            for invalid in (
                'entity { "id" "oops" }',
                'solid { "id" "55" side { "id" "oops" } }',
            ):
                src.write_text(
                    vmf.new_map()
                    + "".join(f'entity {{ "id" "{i+2}" }}' for i in range(count))
                    + invalid
                )
                with self.assertRaisesRegex(BackendError, "invalid id"):
                    self.call("import_reference_map", source=str(src), output=dest.name)
                self.assertFalse(dest.exists())
                self.assertFalse(reference.receipt_path(self.project, dest).exists())

    def test_pages_are_finite_while_reads_are_audited(self):
        for tool, key, identity in [
            ("action_history", "actions", "id"),
            ("operation_log", "events", None),
            ("list_artifacts", "artifacts", "path"),
        ]:
            for limit in (1, 2, 3):
                with tempfile.TemporaryDirectory() as d:
                    project = Project(d)
                    api.execute(project, {}, "timeline_status", {})
                    page = api.execute(project, {}, tool, {"limit": limit})
                    total = page.get("total", page.get("through"))
                    rows = []
                    while True:
                        rows.extend(
                            (
                                row[identity]
                                if identity
                                else (row["action_id"], row["status"])
                            )
                            for row in page[key]
                        )
                        self.assertLessEqual(len(rows), total)
                        if not page["next_call"]:
                            break
                        page = api.execute(
                            project, {}, tool, page["next_call"]["arguments"]
                        )
                    self.assertEqual(len(set(rows)), total)
                    self.assertGreater(
                        timeline.Timeline(project).status()["actions"], 1
                    )

    def test_artifact_inventory_retains_only_recent_snapshots(self):
        with patch.object(workspace, "INVENTORY_LIMIT", 2):
            first = self.call("list_artifacts", limit=1)
            self.call("list_artifacts", limit=1)
            latest = self.call("list_artifacts", limit=1)
        snapshots = self.project.confined(".hammer-agent/inventories")
        self.assertEqual(len(list(snapshots.glob("*.json"))), 2)
        with self.assertRaisesRegex(BackendError, "snapshot expired"):
            self.call("list_artifacts", **first["next_call"]["arguments"])
        page = self.call("list_artifacts", **latest["next_call"]["arguments"])
        self.assertEqual(page["total"], latest["total"])

    def test_malformed_provenance_does_not_break_edits_or_trash_restore(self):
        source = self.root / "input.vmf"
        source.write_bytes(vmf.new_map().encode())
        imported = self.call(
            "import_reference_map", source=str(source), output="ref.vmf"
        )
        link = reference.receipt_path(self.project, self.root / "ref.vmf")
        malformed = b"{"
        link.write_bytes(malformed)
        edited = self.call(
            "map_add_entity",
            path="ref.vmf",
            expected_revision=imported["revision"],
            classname="info_target",
            origin=[0, 0, 0],
        )
        self.assertEqual(
            reference.active_import(
                self.project, self.root / "ref.vmf", edited["revision"]
            )["status"],
            "ambiguous",
        )
        deleted = self.call(
            "delete_map_file", path="ref.vmf", expected_revision=edited["revision"]
        )
        self.assertFalse(link.exists())
        restored = self.call("restore_map_file", token=deleted["token"])
        self.assertEqual(restored["revision"], edited["revision"])
        self.assertEqual(link.read_bytes(), malformed)

    def test_legacy_dict_artifact_offset_beyond_platform_limit(self):
        raw = results.serialized({"mapping": {"key": "value"}})
        path = f".hammer-agent/results/{digest(raw)}.json"
        source = self.project.confined(path)
        source.parent.mkdir(parents=True)
        source.write_bytes(raw)
        page = self.call("read_artifact", path=path, field="mapping", offset=10**30)
        self.assertEqual(page["value"], {})
        self.assertEqual(page["total"], 1)
        self.assertIsNone(page["next_offset"])

    def test_new_map_does_not_adopt_orphaned_import_with_identical_bytes(self):
        self.call("create_map", path="input.vmf")
        imported = self.call(
            "import_reference_map",
            source=str(self.root / "input.vmf"),
            output="ref.vmf",
        )
        path = self.project.map_path("ref.vmf")
        path.unlink()
        created = self.call("create_map", path="ref.vmf")
        self.assertEqual(created["revision"], imported["revision"])
        self.assertIsNone(
            reference.active_import(self.project, path, created["revision"])
        )

    def test_streamed_mixed_checkpoint(self):
        for name in ("same", "changed", "gone"):
            (self.root / name).write_bytes(b"x")
        token = workspace.checkpoint(self.project, ["same", "changed", "gone"])["token"]
        (self.root / "gone").unlink()
        (self.root / "changed").write_bytes(b"new")
        with patch.object(Path, "read_bytes", side_effect=AssertionError):
            state = workspace.checkpoint_status(self.project, token)
        self.assertEqual(
            state["current_revisions"],
            {"same": digest(b"x"), "changed": digest(b"new"), "gone": None},
        )
        with (self.root / "same").open("wb") as f:
            f.truncate(timeline.MAX_BYTES + 1)
        with self.assertRaisesRegex(vmf.MapError, "read limits"):
            workspace.checkpoint_status(self.project, token)

    def test_compact_pages_and_revision_changes(self):
        self.project._views.budget = 120000
        src = vmf.new_map() + "".join(
            f'entity {{ "id" "{i+2}" "classname" "logic_relay" "origin" "0 0 0" }}'
            for i in range(240)
        )
        path = self.root / "map.vmf"
        path.write_text(src)
        expected = vmf.inspect(src, limit=1000)["objects"]
        with patch.object(vmf, "parse", wraps=vmf.parse) as parser:
            for start in (0, 100, 239):
                self.assertEqual(
                    self.project.inspect(path.name, start, 20)["objects"],
                    expected[start : start + 20],
                )
            self.assertEqual(parser.call_count, 1)
        self.assertIsNotNone(
            self.project._views.get(("pages", digest(path.read_bytes())))
        )
        path.write_text(src.replace("logic_relay", "info_target"))
        self.assertEqual(
            self.project.inspect(path.name)["classnames"], {"info_target": 240}
        )

    def test_property_batches_and_literal_paths(self):
        src = 'world { "id" "1" "a" "abc" solid { "id" "2" "a" "old" side { "id" "3" "a" "old" } } }'
        for value in (r"\\share\folder", r"materials\temp\new", r"a\\b\n"):
            self.assertEqual(vmf.unquote(vmf.quote(value)), value)
        with self.assertRaises(vmf.MapError):
            vmf.quote("end\\")
        ops = [
            dict(op="set_properties", id=i, properties={"a": r"\\share\folder"})
            for i in (1, 3, 2)
        ]
        for source, batch in (
            (src, ops),
            (src, ops + ops),
            (src.replace('"abc"', '"abc" "a" "dup"'), ops),
            (src, ops + [dict(op="set_properties", id=2, properties={"a": None})]),
        ):
            text = source
            receipts = []
            for op in batch:
                text, result = vmf.mutate(text, op)
                receipts.append(result)
            with patch.object(vmf, "parse", wraps=vmf.parse) as parser:
                self.assertEqual(vmf.mutate_many(source, batch), (text, receipts))
                if source == src and batch is ops:
                    self.assertEqual(parser.call_count, 1)

    def test_field_chunks_and_legacy_evidence(self):
        data = {
            "source": 'é😀"\\' * 100000,
            "items": list(range(300)),
            "mapping": {str(i): i for i in range(300)},
            "ok": True,
        }
        artifact = results.bounded(self.project, data)["response"]["artifact"]
        path = self.project.confined(artifact["path"])
        index = results.index_path(self.project, artifact["revision"])
        self.assertTrue(index.exists())
        for field, start in (
            ("source", 32765),
            ("source", 399998),
            ("items", 125),
            ("mapping", 125),
            ("ok", 0),
        ):
            result = results.read_field(self.project, path, field, start, 20)
            value = data[field]
            expected = (
                dict(list(value.items())[start : start + 20])
                if isinstance(value, dict)
                else value if field == "ok" else value[start : start + 20]
            )
            self.assertEqual(result["value"], expected)
        raw = path.read_bytes()
        path.write_bytes(raw[:-2] + b"xx")
        with self.assertRaisesRegex(vmf.MapError, "checksum"):
            results.read_field(self.project, path, "source")
        path.write_bytes(raw)
        index.write_bytes(b"corrupt")
        with self.assertRaisesRegex(vmf.MapError, "checksum"):
            results.read_field(self.project, path, "source")
        index.unlink()
        self.assertEqual(
            results.read_field(self.project, path, "source")["value"],
            data["source"][:20],
        )
