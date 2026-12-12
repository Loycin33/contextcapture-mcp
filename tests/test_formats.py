"""Real decoders on generated local fixtures, no production or queue calls."""

import json
import struct
import tempfile
import unittest
from pathlib import Path

import laspy
import numpy as np
import tifffile
from PIL import Image
from pyproj import CRS

from delivery import audit_export, local_ref


def padded(data, alignment=4, prefix=0):
    raw = json.dumps(data, separators=(",", ":")).encode()
    return raw + b" " * ((-(len(raw) + prefix)) % alignment)


def glb(invalid=False):
    binary = struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, float("nan") if invalid else 0)
    header = padded(
        {
            "asset": {"version": "2.0"},
            "scene": 0,
            "scenes": [{"nodes": [0]}],
            "nodes": [{"mesh": 0}],
            "buffers": [{"byteLength": len(binary)}],
            "bufferViews": [{"buffer": 0, "byteLength": len(binary)}],
            "accessors": [
                {
                    "bufferView": 0,
                    "componentType": 5126,
                    "count": 3,
                    "type": "VEC3",
                    "min": [0, 0, 0],
                    "max": [1, 1, 0],
                }
            ],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
        }
    )
    return (
        struct.pack("<4sIII4s", b"glTF", 2, 28 + len(header) + len(binary), len(header), b"JSON")
        + header
        + struct.pack("<I4s", len(binary), b"BIN\0")
        + binary
    )


def tile(ref):
    return json.dumps(
        {
            "asset": {"version": "1.1"},
            "geometricError": 1,
            "root": {
                "geometricError": 0,
                "boundingVolume": {"sphere": [0, 0, 0, 2]},
                "content": {"uri": ref},
            },
        }
    )


class Formats(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "outputs"
        self.root.mkdir()
        self.seq = 0

    def audit(self, driver, *, ok=True, crs=None, opts=None):
        self.seq += 1
        dest = self.base / str(self.seq)
        spec = {
            "driver": driver,
            "driver_options": opts or {},
            "srs": crs or "local",
            "output_crs_policy": "require_layout_crs" if crs else "report_actual",
        }
        result = audit_export(self.root, dest, spec)
        self.assertEqual(result["gate_passed"], ok, result)
        self.assertTrue(result["review_required"])
        self.assertEqual(json.loads((dest / "audit.json").read_bytes()), result)
        return result["observations"][0] if ok else result["errors"]

    def test_las_laz_and_compression(self):
        for ext in ("las", "laz"):
            path = self.root / ("cloud." + ext)
            cloud = laspy.create(file_version="1.2", point_format=3)
            cloud.header.add_crs(CRS.from_epsg(32617))
            cloud.x = [411000.05, 411001.25]
            cloud.y = [4389000.0, 4389001.0]
            cloud.z = [3.0, 4.0]
            cloud.write(path)
            compressed = ext == "laz"
            result = self.audit(
                "LAS", crs="EPSG:32617", opts={"CompressionMethod": "LAZ" if compressed else "None"}
            )
            self.assertEqual(result["points"], 2)
            self.assertEqual(result["compressed"], compressed)
            self.audit("LAS", crs="EPSG:32618", ok=False)
            self.audit("LAS", opts={"CompressionMethod": "None" if compressed else "LAZ"}, ok=False)
            path.write_bytes(path.read_bytes()[:180])
            self.audit("LAS", ok=False)
            path.unlink()

    def test_tiff_payload_and_geotransform(self):
        path = self.root / "elevation.tif"
        tags = [
            (33550, "d", 3, (0.1, 0.1, 0), False),
            (33922, "d", 6, (0, 0, 0, 412000, 4389000, 0), False),
            (34735, "H", 12, (1, 1, 0, 2, 1024, 0, 1, 1, 3072, 0, 1, 32617), False),
        ]
        data = np.arange(32 * 16, dtype="float32").reshape(32, 16)
        tifffile.imwrite(path, data, rowsperstrip=8, extratags=tags)
        result = self.audit("Orthophoto/DSM", crs="EPSG:32617")
        self.assertEqual(result["segments"], 4)
        self.assertTrue(result["transform_present"])
        self.audit("Orthophoto/DSM", crs="EPSG:32618", ok=False)
        path.write_bytes(path.read_bytes()[:-5])
        self.audit("Orthophoto/DSM", ok=False)
        tifffile.imwrite(path, np.full((4, 4), np.inf, dtype="float32"))
        self.audit("Orthophoto/DSM", ok=False)
        tifffile.imwrite(path, np.ones((3, 4, 3), dtype="uint8"), photometric="rgb")
        self.audit("Orthophoto/DSM")
        self.audit("Orthophoto/DSM", crs="EPSG:32617", ok=False)
        self.audit("Orthophoto/DSM", opts={"DSM.Format": "ASC"}, ok=False)

    def test_obj_texture_indices_and_external_references(self):
        path = self.root / "mesh.obj"
        texture = self.root / "texture.png"
        material = self.root / "surface.mtl"
        Image.new("RGB", (2, 2), "red").save(texture)
        material.write_text("newmtl red\nmap_Kd texture.png\n")
        src = (
            "mtllib surface.mtl\nusemtl red\nv 0 0 0\nv 1 0 0\nv 0 1 0\n"
            "vt 0 0\nvt 1 0\nvt 0 1\nvn 0 0 1\nf -3/1/1 -2/2/1 -1/3/1\n"
        )
        path.write_text(src)
        self.assertEqual(self.audit("OBJ")["textures"], 1)
        for bad in ("-1/4/1", "-1/3/2", "-2/3/1", "-4/3/1"):
            path.write_text(src.replace("-1/3/1", bad))
            self.audit("OBJ", ok=False)
        path.write_text(src)
        texture.write_bytes(b"invalid")
        self.audit("OBJ", ok=False)
        material.write_text("newmtl red\nmap_Kd https://example.invalid/texture.png\n")
        self.audit("OBJ", ok=False)

    def test_ambiguous_or_outside_paths(self):
        (self.base / "other").write_bytes(b"x")
        for ref in (
            "../other",
            "%2e%2e/other",
            "/other",
            r"\\host\item",
            "C:/other",
            "file:other",
            "//host/other",
            "test?x=1",
            "%5c%5chost/x",
        ):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                local_ref(self.root, self.root, ref)

    def test_ply_ascii_and_binary(self):
        path = self.root / "points.ply"
        for encoding, symbol in (("ascii", None), ("binary_big_endian", ">"), ("binary_little_endian", "<")):
            header = (
                f"ply\nformat {encoding} 1.0\nelement vertex 2\nproperty float x\nproperty float y\n"
                "property float z\nproperty uchar red\nend_header\n"
            ).encode()
            data = (
                struct.pack(symbol + "3fB3fB", 1, 2, 3, 255, 4, 5, 6, 128)
                if symbol
                else b"1 2 3 255\n4 5 6 128\n"
            )
            path.write_bytes(header + data)
            self.assertEqual(self.audit("PLY")["points"], 2)
            self.audit("PLY", crs="EPSG:32617", ok=False)
            path.write_bytes(header + data[:-5])
            self.audit("PLY", ok=False)
            path.write_bytes(
                header + (struct.pack(symbol + "f", float("nan")) + data[4:] if symbol else b"nan" + data[1:])
            )
            self.audit("PLY", ok=False)

    def test_3mx_external_mesh_and_missing_resource(self):
        (self.root / "scene.3mx").write_bytes(
            padded({"3mxVersion": 1, "layers": [{"id": "mesh0", "type": "meshPyramid", "root": "root.3mxb"}]})
        )
        (self.root / "mesh.obj").write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
        node = {
            "id": "node0",
            "children": [],
            "resources": ["g"],
            "bbMin": [0, 0, 0],
            "bbMax": [1, 1, 0],
            "maxScreenDiameter": 1,
        }
        resource = {"id": "g", "type": "geometryFile", "format": "obj", "file": "mesh.obj"}
        path = self.root / "root.3mxb"

        def save():
            header = padded({"version": 1, "nodes": [node], "resources": [resource]})
            path.write_bytes(b"3MXBO" + struct.pack("<I", len(header)) + header)

        save()
        self.assertEqual(self.audit("3MX")["geometry_refs"], 1)
        node["resources"] = ["missing"]
        save()
        self.audit("3MX", ok=False)
        node["resources"] = ["g"]
        node["children"] = ["root.3mxb"]
        save()
        self.audit("3MX", ok=False)
        node["children"] = []
        resource.update(type="geometryBuffer", format="ctm")
        save()
        self.assertIn("OpenCTM", str(self.audit("3MX", ok=False)))
        path.write_bytes(b"3MXBO")
        self.audit("3MX", ok=False)

    def test_tiles_glb_b3dm_cycles_and_truncation(self):
        top = self.root / "tileset.json"
        top.write_text(tile("sub.json"))
        inner = self.root / "sub.json"
        inner.write_text(tile("mesh.glb"))
        content = self.root / "mesh.glb"
        content.write_bytes(glb())
        self.assertEqual(self.audit("Cesium 3D Tiles")["referenced_tiles"], 1)
        for bad in (glb(True), b"glTF", glb()[:-2]):
            content.write_bytes(bad)
            self.audit("Cesium 3D Tiles", ok=False)
        content.unlink()
        feature = padded({"BATCH_LENGTH": 0}, 8, 28)
        inner.write_text(tile("mesh.b3dm"))
        payload = glb()
        content = self.root / "mesh.b3dm"
        content.write_bytes(
            struct.pack("<4s6I", b"b3dm", 1, 28 + len(feature) + len(payload), len(feature), 0, 0, 0)
            + feature
            + payload
        )
        self.audit("Cesium 3D Tiles")
        content.write_bytes(content.read_bytes()[:-8])
        self.audit("Cesium 3D Tiles", ok=False)
        inner.write_text(tile("tileset.json"))
        self.audit("Cesium 3D Tiles", ok=False)

    def test_unsupported_driver_cannot_pass(self):
        (self.root / "arbitrary.ply").write_bytes(b"ply")
        for driver in ("GS", "Internal", "ESRI i3s"):
            self.audit(driver, ok=False)


if __name__ == "__main__":
    unittest.main()
