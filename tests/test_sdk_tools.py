"""Fast SDK boundary tests. No SDK, Engine, customer project or external service."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import sdk_catalog as catalog
import sdk_ops as ops


class ValidationTests(unittest.TestCase):
    def test_tools_are_closed_and_unique(self):
        defs = catalog.tools()
        self.assertEqual(len(defs), len({d["name"] for d in defs}))
        for tool in defs:
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
            self.assertFalse(tool["annotations"]["openWorldHint"])
            with self.assertRaises(ops.SDKError):
                catalog._validate(tool["name"], {"raw_project": "unexpected.ccmx"})

    def test_namespaced_schema(self):
        props = catalog.workflow_properties()
        valid = {
            "driver": "OSGB", "driver_options": {"LODType": "Adaptive", "TextureEnabled": True},
            "at_settings": {"keyPointsDensity": "high", "pairSelectionMode": "loop"},
            "reconstruction_settings": {"geometryPrecisionMode": "ultra", "geometryResolutionLimit": 0.02},
        }
        ops.validate(valid, ops.obj(props))
        for bad in ({"keyPointsDensity": "ultra"}, {"unknown": 1}, {"pairSelectionMaxDistance": True}):
            with self.assertRaises(ops.SDKError):
                ops.validate(bad, props["at_settings"])
        for bad in (float("nan"), float("inf"), True, "3", -1):
            with self.assertRaises(ops.SDKError):
                ops.validate({"textureResolutionLimit": bad}, props["reconstruction_settings"])

    def test_invalid_project_never_passes_worker(self):
        for args in [
            {"name": "test", "request_id": "bad/id"},
            {"name": "test", "request_id": "good", "blocks": [{"name": "x", "at_settings": {"bad": 0}}]},
            {"name": "test", "request_id": "good", "blocks": [{"name": "x", "positions": [
                {"photo": "a.jpg", "srs": "EPSG:4326", "position": [1, 2], "accurate": True}
            ]}]},
        ]:
            with patch("sdk_catalog.subprocess.run") as runner:
                with self.assertRaises(ops.SDKError):
                    catalog.invoke("cc3_project_create", args)
                runner.assert_not_called()

    def test_no_user_supplied_sdk_module(self):
        with tempfile.TemporaryDirectory() as temp:
            cfg = Path(temp) / "sdk.json"
            cfg.write_text('{"module":"other"}', encoding="utf8")
            with patch("sdk_catalog.BINDING", cfg):
                with self.assertRaises(ops.SDKError) as fail:
                    catalog.invoke("cc3_sdk_catalog", {})
                self.assertEqual(fail.exception.code, "SDK_INCOMPATIBLE")

    def test_driver_choices_preserve_repeated_property_tree_items(self):
        # Simulated SDK tree with duplicate JSON keys and nested group.
        raw = """{"Output":{"Type":"Group","Format":{"Name":"Format","Type":"String",
            "Item":{"Name":"Raw","Value":"None"},"Item":{"Name":"Compressed","Value":"LAZ"},
            "Default":"None"}},"Texture":{"Type":"Bool","Default":"false"}}"""
        meta = ops._flatten(json.loads(raw, object_pairs_hook=ops._pairs))
        self.assertEqual([x["value"] for x in meta["Output.Format"]["choices"]], ["None", "LAZ"])
        self.assertIs(meta["Texture"]["default"], False)
        with patch("sdk_ops.driver_metadata", return_value=meta):
            for choice in ("None", "LAZ"):
                ops.validate_driver_options(None, "test", {"Output.Format": choice})
            for bad in ({"Output.Format": "fake"}, {"Output": {}}, {"Texture": 1}):
                with self.assertRaises(ops.SDKError):
                    ops.validate_driver_options(None, "test", bad)

    def test_spatial_overrides_cannot_be_smuggled(self):
        meta = {"SRS": dict(type="String", configurable=False),
                "SRSOrigin": dict(type="String", configurable=False)}
        with patch("sdk_ops.driver_metadata", return_value=meta):
            for key in meta:
                with self.assertRaises(ops.SDKError):
                    ops.validate_driver_options(None, "test", {key: "EPSG:32617"})
            with self.assertRaises(ops.SDKError):
                ops.validate_driver_options(None, "test", {"SRSOrigin": "1,2,3"}, spatial=True)

    def test_input_paths_and_freeze(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            d = root / "dataset"
            d.mkdir()
            (d / "p01.jpg").write_bytes(b"test fixture, no decoder")
            args = {"name": "project", "blocks": [{"name": "block", "image_dir": "dataset"}]}
            recipe, hashes = ops._recipe(args, root)
            self.assertEqual(recipe["blocks"][0]["photos"], ["dataset/p01.jpg"])
            self.assertEqual(len(hashes["dataset/p01.jpg"]), 64)
            (d / "p02.jpg").write_bytes(b"added later")
            self.assertEqual((recipe, hashes), ops._recipe(recipe, root))
            for bad in ("..", "../escape", str(d), "dataset/p01.jpg:stream", "dataset/..", "dataset/unsafe."):
                with self.assertRaises(ops.SDKError):
                    ops._source(root, bad)


class ManagedTests(unittest.TestCase):
    """Use an explicitly simulated native writer to exercise the real index and archive."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name).resolve()
        self.photo = self.data / "p.jpg"
        self.photo.write_bytes(b"fixture")
        self.root = self.data / "isolated"

        def create(m, dest, data, recipe):
            dest.parent.mkdir()
            dest.write_bytes(b"fake")
            (dest.parent / "private").mkdir()
            (dest.parent / "private" / "JobQueue.db").write_bytes(b"excluded")
            return {"survey": [], "at_settings": []}

        for mock in (patch("sdk_ops._create_native", side_effect=create),
                     patch("sdk_ops._inspect_native", return_value={"blocks": []})):
            mock.start()
            self.addCleanup(mock.stop)
        self.args = dict(request_id="managed1", name="sample", blocks=[dict(name="input", photos=["p.jpg"])])
        self.p = self.op("create", **self.args)
        self.pid = self.p["project_id"]

    def op(self, action, **args):
        class Fake:
            @staticmethod
            def version():
                return "simulated"
        return ops.project_operation(Fake, "cc3_project_" + action, args, self.root, self.data)

    def test_edit_conflict_and_idempotency(self):
        self.assertTrue(self.op("create", **self.args)["duplicate"])
        with self.assertRaises(ops.SDKError) as err:
            self.op("create", **{**self.args, "name": "other"})
        self.assertEqual(err.exception.code, "IDEMPOTENCY_CONFLICT")
        edit = self.op("edit", project_id=self.pid, revision=1, request_id="edit1", name="new label")
        self.assertEqual(edit["revision"], 2)
        with self.assertRaises(ops.SDKError) as err:
            self.op("edit", project_id=self.pid, revision=1, request_id="edit2", name="stale")
        self.assertEqual(err.exception.code, "REVISION_CONFLICT")
        self.assertEqual(len(self.op("history", project_id=self.pid)["history"]), 2)
        self.assertEqual(self.op("info", project_id=self.pid, revision=1)["name"], "sample")

    def test_archive_restore_and_tamper(self):
        archive = self.op("archive", project_id=self.pid, revision=1)
        self.assertEqual(archive, self.op("archive", project_id=self.pid, revision=1))
        with zipfile.ZipFile(archive["path"]) as package:
            self.assertEqual(set(package.namelist()), {"manifest.json", "native/project.ccmx"})
        restored = self.op("restore", request_id="back1", archive_id=archive["archive_id"])
        self.assertNotEqual(restored["project_id"], self.pid)
        self.photo.write_bytes(b"changed input")
        with self.assertRaises(ops.SDKError) as err:
            self.op("restore", request_id="back2", archive_id=archive["archive_id"])
        self.assertEqual(err.exception.code, "INPUT_CHANGED")
        Path(archive["path"]).write_bytes(b"broken")
        with self.assertRaises(ops.SDKError) as err:
            self.op("restore", request_id="back3", archive_id=archive["archive_id"])
        self.assertEqual(err.exception.code, "ARCHIVE_INVALID")

    def test_corrupted_project_never_opened(self):
        next(self.root.glob("*/project.ccmx")).write_bytes(b"changed")
        with self.assertRaises(ops.SDKError) as err:
            self.op("info", project_id=self.pid)
        self.assertEqual(err.exception.code, "PROJECT_CHANGED")

    def test_rollback_does_not_publish_a_half_written_revision(self):
        with patch("sdk_ops._inspect_native", side_effect=ops.SDKError("SDK_REJECTED", "simulated failure")):
            with self.assertRaises(ops.SDKError):
                self.op("edit", project_id=self.pid, revision=1, request_id="edit3", name="new")
        self.assertEqual(self.op("info", project_id=self.pid)["revision"], 1)


if __name__ == "__main__":
    unittest.main()
