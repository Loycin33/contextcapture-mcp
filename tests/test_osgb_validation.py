"""Additional validation tests using synthetic pager text, cache files and a local-coordinate survey."""

import io
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

import osgb_audit as qa
import osgb_decode as decoder

PAGER = b"""PagedLOD {
 nodeMask 0xffffffff
 RangeMode PIXEL_SIZE_ON_SCREEN
 RangeList 2 { 0 15.7500 15.75 1.000000015e+30 }
 DisableExternalChildrenPaging 0
 FileNameList 2 { "" "child.osgb" }
 num_children 1
 Geode { nodeMask 0xffffffff num_drawables 1 Geometry {shape} }
}"""


class TestSpecificValidation(unittest.TestCase):
    def test_invalid_pager_limits_and_disabled_nodes(self):
        self.assertEqual(decoder._node_parts(PAGER)[0][0], "child.osgb")
        for limits in (
            b"0 2 1 3",
            b"0 1 2 3",
            b"1 2 2 5",
            b"0 1 1 1",
            b"0 2 2 1",
            b"0 -1 -1 2",
            b"0 1 1 inf",
            b"nan 1 1 2",
            b"0 2",
            b"0 1 1 2 3",
        ):
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                decoder._node_parts(
                    PAGER.replace(b"0 15.7500 15.75 1.000000015e+30", limits)
                )
        for bad in (
            PAGER.replace(b"0xffffffff", b"0x0", 1),
            PAGER.replace(b"Geode { nodeMask 0xffffffff", b"Geode { nodeMask 0x100"),
            PAGER.replace(b"Paging 0", b"Paging 1"),
            PAGER.replace(b"Paging 0", b"Paging TRUE"),
            PAGER.replace(b"PIXEL_SIZE_ON_SCREEN", b"DISTANCE_FROM_EYE_POINT"),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                decoder._node_parts(bad)

    def test_texture_records_must_be_unambiguous_and_complete(self):
        buf = io.BytesIO()
        Image.new("RGB", (4, 4), "green").save(buf, "JPEG")
        header = struct.pack("<I", 5) + b"1.jpg"
        data = header + struct.pack("<III", 2, 1, len(buf.getvalue())) + buf.getvalue()
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            decoder._texture(data + data, "1.jpg")
        with self.assertRaisesRegex(ValueError, "Truncated"):
            decoder._texture(header, "1.jpg")

    def test_out_of_bounds_cache_indices_and_paths(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "mesh").mkdir()
            idx = np.array([0, 1, 3], dtype="<u4")
            data = np.zeros((3, 5), dtype="<f4").tobytes() + idx.tobytes()
            (root / "mesh/a.bin").write_bytes(data)
            part = {"vertices": 3, "faces": 1, "mesh": "mesh/a.bin"}
            with self.assertRaisesRegex(ValueError, "indices"):
                decoder.load_part(root, part)
            with self.assertRaisesRegex(ValueError, "location"):
                decoder.load_part(root, {**part, "mesh": "../a.bin"})

    def test_local_survey_midlevel_uv_and_unsampled_boundary(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            model = root / "local"
            model.mkdir()
            (model / "metadata.xml").write_bytes(
                b'<ModelMetadata version="1"><Texture/></ModelMetadata>'
            )
            (model / "fixture.osgb").write_bytes(b"fixture")

            def fake_decoder(model, dest, errors):
                tiles, pages = [], {}
                for i in range(2):
                    tile = f"Tile_+00{i}_+000"
                    data = np.array(
                        [[i, 0, 0, 0, 0], [i + 1, 0, 0, 1, 0], [i, 1, 0, 0, 1]],
                        dtype="<f4",
                    )
                    (dest / f"{i}.bin").write_bytes(
                        data.tobytes() + np.array([0, 1, 2], "<u4").tobytes()
                    )
                    part = {
                        "vertices": 3,
                        "faces": 1,
                        "mesh": f"{i}.bin",
                        "depth": 0,
                        "source": "page.osgb",
                        "uv_outside": 0,
                    }
                    pages[tile] = {
                        "page.osgb": {"parts": [part]},
                        "middle.osgb": {
                            "parts": [{**part, "depth": 1, "uv_outside": i}]
                        },
                    }
                    tiles.append(
                        {
                            "tile": tile,
                            "empty": False,
                            "reachable_pages": 2,
                            "bounds": [[i, 0, 0], [i + 1, 1, 0]],
                            "root": [part],
                            "leaf": [part],
                        }
                    )
                return {"tiles": tiles, "bounds": [[0, 0, 0], [2, 1, 0]]}, pages

            def unsampled(scene, dest, leaf):
                leaf[0]["preview"] = {"xy_step": 0.5}
                leaf[0]["adjacent_tiles"][0]["z_samples"] = 0

            with (
                patch.object(qa, "decode", fake_decoder),
                patch.object(qa, "render", unsampled),
            ):
                result = qa.audit(model, root / "qa", spec={"srs": "local"})
            self.assertTrue(result["gate_passed"], result["errors"])
            self.assertTrue(result["review_required"])
            self.assertEqual(result["uv_outside_all_levels"], 1)
            self.assertEqual(result["uv_outside"], 0)
            self.assertEqual(result["uv_issues"][0]["page"], "middle.osgb")
            self.assertEqual(result["adjacent_tiles"][0]["z_status"], "unsampled")
            self.assertTrue(result["adjacent_tiles"][0]["flag_for_visual_review"])
            self.assertEqual(result["coordinate_check"]["status"], "unverified_local")
            self.assertTrue(any("未取得" in w for w in result["warnings"]))
