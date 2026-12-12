"""Exercise independent report validation with synthetic serialization fragments.

These in-memory examples check consistency rules. Only the separate real-output
validation command exercises the installed Bentley writer and full imagery.
"""

from __future__ import annotations

import hashlib
import json
import struct
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

from validate_scene import validate


class TestSceneEvidence(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.qa, self.output = root / "qa", root / "fixture"
        self.name = "Tile_+000_+000"
        self.tile = self.output / "Data" / self.name
        self.tile.mkdir(parents=True)
        (self.qa / "mesh").mkdir(parents=True)
        self.meta = self.output / "metadata.xml"
        self.meta.write_bytes(b"<ModelMetadata><Texture/></ModelMetadata>")
        xyzuv = np.array(
            [[0, 0, 0, 0, 0], [1, 0, 0, 1, 0], [1, 1, 0, 1, 1], [0, 1, 0, 0, 1]],
            dtype="<f4",
        )
        indices = np.array([0, 1, 2, 0, 2, 3], dtype="<u4")
        records, levels = {}, []
        bounds = [[0, 0, 0], [1, 1, 0]]
        self.pages = {self.name: records}
        for i in range(2):
            file = "child.osgb" if i else self.name + ".osgb"
            mesh, texture = f"mesh/{i}-0.bin", f"mesh/{i}-0.jpg"
            Image.new("RGB", (10, 10), (80 * i, 10, 20)).save(self.qa / texture, "JPEG")
            image = (self.qa / texture).read_bytes()
            (self.qa / mesh).write_bytes(xyzuv.tobytes() + indices.tobytes())
            raw = bytes.fromhex("a10e916c4545fb1a")
            if not i:
                raw += b"osg::PagedLOD" + struct.pack("<I", 10) + b"child.osgb"
            raw += (
                b"osg::Geometry"
                + struct.pack("<III", 2, 1, len(image))
                + image
                + struct.pack("<II", 4, 6)
                + indices.tobytes()
                + struct.pack("<II", 16, 4)
                + xyzuv[:, :3].tobytes()
                + struct.pack("<II", 15, 4)
                + xyzuv[:, 3:].tobytes()
            )
            (self.tile / file).write_bytes(raw)
            p = {
                "mesh": mesh,
                "texture": texture,
                "texture_size": [10, 10],
                "vertices": 4,
                "faces": 2,
                "source": file,
                "child": None if i else "child.osgb",
                "bounds": bounds,
                "uv_outside": 0,
                "depth": i,
            }
            levels.append([p])
            records[file] = {
                "parts": [p],
                "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        self.save("pages", self.pages)
        self.scene = {
            "schema": "cc_mcp.mesh/1",
            "srs": None,
            "origin": None,
            "bounds": bounds,
            "tiles": [
                {
                    "tile": self.name,
                    "pages": 2,
                    "reachable_pages": 2,
                    "empty": False,
                    "bounds": bounds,
                    "root": levels[0],
                    "medium": levels[1],
                    "leaf": levels[1],
                }
            ],
        }
        self.save("scene", self.scene)
        counts = {"faces": 2, "vertices": 4, "textures": 1}
        stats = {**counts, "tile_metrics": [dict(tile=self.name, **counts)]}
        self.audit = dict(
            schema="cc_mcp.osgb/1",
            model="fixture",
            files=2,
            tiles=1,
            geometry_tiles=1,
            total_bytes=sum(e["bytes"] for e in records.values()),
            decoded_pages=2,
            reachable_pages=2,
            decoded_textures=2,
            leaf_pages=1,
            empty_tiles=[],
            failed_tiles=[],
            review_required=True,
            gate_passed=True,
            warnings=["local"],
            errors=[],
            bounds=bounds,
            coordinate_check={"gate_passed": False, "status": "unverified_local"},
            horizontal_units="model units",
            output_crs=None,
            output_origin=None,
            coarse=dict(level="root", **stats),
            level="leaf",
            **stats,
            preview={"size": [4096, 64]},
            holes=[],
            hole_count=0,
            hole_area=0.0,
            raw_void_count=0,
            sliver_area_cutoff=1e-14,
            covered_bounds=[0, 0, 1, 1],
            projected_area=1.0,
        )
        self.save("audit", self.audit)
        self.save(
            "coverage",
            {
                "frame": "model-local XY",
                "origin": None,
                "srs": None,
                "holes": {},
                "coverage": {
                    "type": "Polygon",
                    "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
                },
            },
        )
        html = '<a href="audit.json">details</a>'
        for f, side in [("preview", 4096), ("issues", 2304), ("oblique", 3200)]:
            img = Image.new("RGB", (side, 64), "grey")
            img.putpixel((1, 1), (210, 20, 0))
            img.save(self.qa / (f + ".png"))
            html += '<img src="' + f + '.png">'
        (self.qa / "report.html").write_text(html, encoding="utf-8")

    def save(self, kind, obj):
        (self.qa / (kind + ".json")).write_text(json.dumps(obj), encoding="utf-8")

    def test_minimal_pager_and_local_frame(self):
        result = validate(self.qa, self.output)
        self.assertEqual(result["faces"], 2)
        self.assertEqual(result["levels"]["medium"]["vertices"], 4)
        self.assertTrue(result["native_cache_consistent"])
        json.dumps(result, allow_nan=False)

    def test_native_mutation(self):
        page = self.tile / "child.osgb"
        page.write_bytes(page.read_bytes() + b"x")
        with self.assertRaisesRegex(ValueError, "hash"):
            validate(self.qa, self.output)

    def test_consistent_report_cannot_hide_changed_native_reference(self):
        page = self.tile / (self.name + ".osgb")
        page.write_bytes(page.read_bytes().replace(b"child.osgb", b"other.osgb"))
        self.pages[self.name][page.name]["sha256"] = hashlib.sha256(
            page.read_bytes()
        ).hexdigest()
        self.save("pages", self.pages)
        with self.assertRaisesRegex(ValueError, "child"):
            validate(self.qa, self.output)

    def test_cannot_substitute_coarse_for_detail(self):
        self.scene["tiles"][0]["leaf"] = self.scene["tiles"][0]["root"]
        self.save("scene", self.scene)
        with self.assertRaisesRegex(ValueError, "leaf"):
            validate(self.qa, self.output)

    def test_headerless_mesh_and_native_arrays(self):
        mesh = self.qa / "mesh/1-0.bin"
        data = bytearray(mesh.read_bytes())
        for offset, label in ((0, "XYZ"), (12, "UV"), (80, "Triangles")):
            damaged = data.copy()
            damaged[offset] ^= 1
            mesh.write_bytes(damaged)
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, label):
                validate(self.qa, self.output)
        mesh.write_bytes(data[:-1])
        with self.assertRaisesRegex(ValueError, "length"):
            validate(self.qa, self.output)

    def test_missing_preview_and_undecodable_texture(self):
        (self.qa / "oblique.png").unlink()
        with self.assertRaises(ValueError):
            validate(self.qa, self.output)
        (self.qa / "mesh/1-0.jpg").write_bytes(b"broken")
        with self.assertRaisesRegex(ValueError, "Texture"):
            validate(self.qa, self.output)

    def test_false_metrics_and_misleading_coordinates(self):
        self.audit["coarse"]["faces"] += 1
        self.save("audit", self.audit)
        with self.assertRaisesRegex(ValueError, "root"):
            validate(self.qa, self.output)
        self.audit["horizontal_units"] = "metres"
        self.save("audit", self.audit)
        with self.assertRaisesRegex(ValueError, "Local geometry"):
            validate(self.qa, self.output)

    def test_explicit_and_implicit_local_units(self):
        footprint = json.loads((self.qa / "coverage.json").read_text(encoding="utf-8"))
        for srs in (None, "local", "LOCAL"):
            self.meta.write_text(
                f"<ModelMetadata><SRS>{srs or ''}</SRS></ModelMetadata>",
                encoding="utf-8",
            )
            footprint["srs"] = self.scene["srs"] = self.audit["output_crs"] = srs
            self.save("coverage", footprint)
            self.save("scene", self.scene)
            self.save("audit", self.audit)
            self.assertEqual(
                validate(self.qa, self.output)["coordinate_status"], "unverified_local"
            )
            for mutation in (
                {"horizontal_units": "metres"},
                {"horizontal_units": "feet"},
                {"absolute_accuracy": "verified"},
                {"vertical_reference": "verified"},
                {"absolute_bounds": self.scene["bounds"]},
                {
                    "coordinate_check": {
                        "gate_passed": True,
                        "status": "unverified_local",
                    }
                },
            ):
                self.save("audit", self.audit | mutation)
                with (
                    self.subTest(srs=srs, mutation=mutation),
                    self.assertRaisesRegex(ValueError, "Local geometry"),
                ):
                    validate(self.qa, self.output)

    def add_hole(self):
        ring = [[0.25, 0.25], [0.75, 0.25], [0.75, 0.75], [0.25, 0.75], [0.25, 0.25]]
        footprint = json.loads((self.qa / "coverage.json").read_text(encoding="utf-8"))
        footprint["coverage"]["coordinates"].append(ring)
        footprint["holes"] = {"H0001": {"type": "Polygon", "coordinates": [ring]}}
        self.save("coverage", footprint)
        hole = {
            "id": "H0001",
            "xy": [0.5, 0.5],
            "bounds": [0.25, 0.25, 0.75, 0.75],
            "area": 0.25,
        }
        self.audit.update(
            holes=[hole],
            hole_count=1,
            hole_area=0.25,
            raw_void_count=1,
            projected_area=0.75,
        )
        self.save("audit", self.audit)
        return footprint, hole

    def test_hole_location_and_id(self):
        _, hole = self.add_hole()
        self.assertEqual(validate(self.qa, self.output)["hole_count"], 1)
        for mutation in (
            {"id": "H0002"},
            {"area": 0.24},
            {"xy": [0.4, 0.4]},
            {"xy": [0.9, 0.9]},
            {"xy": [0.5, 0.5, 0]},
            {"bounds": [0.25, 0.25, 0.75, 0.8]},
            {"offset_xy": [0.5, 0.5]},
        ):
            self.save("audit", dict(self.audit, holes=[hole | mutation]))
            with (
                self.subTest(mutation=mutation),
                self.assertRaisesRegex(ValueError, "Hole"),
            ):
                validate(self.qa, self.output)

    def test_hole_origin_offset(self):
        footprint, hole = self.add_hole()
        self.meta.write_bytes(
            b"<ModelMetadata><SRSOrigin>100,222,10</SRSOrigin></ModelMetadata>"
        )
        footprint["origin"] = self.scene["origin"] = self.audit["output_origin"] = [
            100,
            222,
            10,
        ]
        hole["offset_xy"] = [100.5, 222.5]
        self.save("coverage", footprint)
        self.save("scene", self.scene)
        self.save("audit", self.audit)
        self.assertEqual(validate(self.qa, self.output)["hole_count"], 1)
        hole["offset_xy"][0] += 1
        self.save("audit", self.audit)
        with self.assertRaisesRegex(ValueError, "origin offset"):
            validate(self.qa, self.output)

    def test_equal_area_shift_or_jointly_missing_hole(self):
        footprint, hole = self.add_hole()
        ring = footprint["holes"]["H0001"]["coordinates"][0]
        footprint["holes"]["H0001"]["coordinates"] = [[[x + 0.125, y] for x, y in ring]]
        hole.update(xy=[0.625, 0.5], bounds=[0.375, 0.25, 0.875, 0.75])
        self.save("coverage", footprint)
        self.save("audit", self.audit)
        with self.assertRaisesRegex(ValueError, "uncovered region"):
            validate(self.qa, self.output)
        footprint["holes"].clear()
        self.audit.update(holes=[], hole_count=0, hole_area=0, raw_void_count=0)
        self.save("coverage", footprint)
        self.save("audit", self.audit)
        with self.assertRaisesRegex(ValueError, "Hole count"):
            validate(self.qa, self.output)

    def test_resource_traversal_and_extra_page(self):
        (self.tile / "orphan.osgb").write_bytes(b"orphan")
        with self.assertRaisesRegex(ValueError, "inventory"):
            validate(self.qa, self.output)
        (self.tile / "orphan.osgb").unlink()
        self.pages[self.name]["child.osgb"]["parts"][0]["mesh"] = "mesh/../unsafe.bin"
        self.save("pages", self.pages)
        with self.assertRaisesRegex(ValueError, "cache path"):
            validate(self.qa, self.output)
