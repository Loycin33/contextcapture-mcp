import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image
import shapely as sh

import osgb_audit as qa
import osgb_decode as decode
import osgb_geometry as geometry
import osgb_render as render


class TestFrame(unittest.TestCase):
    def test_incomplete_scene_blocks_the_workflow(self):
        import workflow
        from unittest.mock import Mock
        import geo_core as g
        with tempfile.TemporaryDirectory() as tmp:
            w = object.__new__(workflow.Supervisor)
            w.folder = Path(tmp)
            w.survey = w.folder / 'survey'
            w.a = {'driver': 'OSGB', 'output_dir': str(w.folder / 'model')}
            (w.folder / 'model/Data/Tile_1').mkdir(parents=True)
            w.s = {'layout': {'tile_names': ['Tile_1'], 'tiles': 1}, 'production_options': {}}
            w.boundary = Mock()
            w.trans = Mock()
            def stub(model, dest, **kw):
                dest.mkdir()
                return {'gate_passed': True, 'errors': []}
            with (patch.object(g, 'OUT', w.folder), patch.object(g, 'resources', return_value={}),
                  patch.object(workflow, 'check_resources'), patch.object(qa, 'audit', stub),
                  patch('osgb_report.write_html') as html,
                  patch('validate_scene.validate', side_effect=ValueError('Wrong preview resolution oblique.png'))):
                with self.assertRaises(g.Fault) as failure:
                    w.audit()
            self.assertEqual(failure.exception.code, 'OUTPUT_QUALITY_GATE')
            self.assertEqual(w.trans.call_args.kwargs['quality_state'], 'failed')
            report = g.obj(w.folder / 'qa/audit.json')
            self.assertFalse(report['gate_passed'])
            self.assertIn('oblique.png', report['errors'][0])
            html.assert_called_once()

    def test_exact_long_side_and_padding(self):
        for side in (3200, 4096):
            for shift in (-1000.1, -24.385398743644593, .01, 1122334.187):
                for span in ((59.9738, 46.51), (77.25, 77.25), (.0001, .0014), (0., 123.4)):
                    xy = np.array([[shift, shift], [shift + span[0], shift + span[1]]])
                    start, step, width, height = render._frame(xy, side)
                    self.assertEqual(max(width, height), side)
                    pixels = (xy - start) / step
                    self.assertTrue(np.all(pixels >= 32 - .001))
                    self.assertTrue(np.all(pixels <= np.array([width, height]) - 32 + .001))
        with self.assertRaises(ValueError):
            render._frame(np.zeros((2, 2)), 3200)


class TestDecoder(unittest.TestCase):
    def test_texture_original_and_truncation(self):
        buf = io.BytesIO()
        Image.new('RGB', (4, 2), 'red').save(buf, 'JPEG')
        jpeg = buf.getvalue()
        inline = struct.pack('<I', 5) + b't.jpg' + struct.pack('<III', 2, 1, len(jpeg)) + jpeg
        self.assertEqual(decode._texture(inline, 't.jpg'), (jpeg, [4, 2]))
        with self.assertRaises(ValueError):
            decode._texture(inline[:-1], 't.jpg')
        with self.assertRaises(ValueError):
            decode._texture(inline, 'missing.jpg')

    def test_pager_is_paired_with_its_fallback(self):
        block = (b'PagedLOD { RangeMode PIXEL_SIZE_ON_SCREEN RangeList 2 {0 1 1 2} '
                 b'FileNameList 2 { "" finer.osgb } Geode {num_drawables 1 Geometry {a} } }')
        direct = b'Geode {num_drawables 1 Geometry {b} }'
        parts = decode._node_parts(b'Group {' + block + direct + b'}')
        self.assertEqual([child for child, _ in parts], ['finer.osgb', None])
        for invalid in (b'../finer.osgb', b'C:/finer.osgb', b'http://x/finer.osgb'):
            with self.assertRaises(ValueError):
                decode._node_parts(block.replace(b'finer.osgb', invalid))
        with self.assertRaises(ValueError):
            decode._node_parts(b'MatrixTransform {' + block + b'}')

    def test_cycle_missing_page_orphan_and_empty(self):
        name = 'Tile_1_2'
        root = name + '.osgb'
        part = {'child': 'detail.osgb', 'bounds': [[0]*3, [1]*3]}
        pages = {root: {'parts': [part]}, 'other.osgb': {'parts': []}}
        errors = []
        tile = decode.trace_tile(name, pages, errors)
        self.assertFalse(tile['leaf'])
        self.assertEqual(len(errors), 2)
        self.assertIn('missing', errors[0])
        self.assertIn('unreachable', errors[1])
        errors.clear()
        pages['detail.osgb'] = {'parts': [{**part, 'child': root}]}
        decode.trace_tile(name, pages, errors)
        self.assertIn('cycle', errors[0])
        errors.clear()
        self.assertTrue(decode.trace_tile(name, {root: {'parts': []}}, errors)['empty'])
        self.assertFalse(errors)

    def test_indices_and_uv_must_match(self):
        block = (b'PrimitiveSets 1 { DrawElementsUInt TRIANGLES 3 {0 1 2} } '
                 b'VertexArray Vec3Array 3 {0 0 0 1 0 0 0 1 0} '
                 b'TexCoordArray 0 Vec2Array 3 {0 0 1 0 0 1} file "a.jpg"')
        self.assertEqual(decode._geometry(block)[2].tolist(), [[0, 1, 2]])
        for bad in (block.replace(b'0 1 2', b'0 1 3'), block.replace(b'0 0 1 0 0 1}', b'0 0}'),
                    block.replace(b'0 0 0 1', b'0 nan 0 1')):
            with self.assertRaises(ValueError):
                decode._geometry(bad)


class TestCoverage(unittest.TestCase):
    def test_accelerated_union_matches_direct_union_with_islands_and_folds(self):
        # More than 3,000 faces exercises the polygonization fast path.
        n = 44
        xy = np.array([(x, y, 0) for y in range(n) for x in range(n)], dtype='<f4')
        ids = [i for i in range(n*(n-1)) if i % n < n-1 and not
               (10 <= i % n <= 20 and 10 <= i // n <= 20)]
        tri = [[i, i+1, i+n] for i in ids] + [[i+1, i+n, i+n+1] for i in ids]
        tri += [[12*n+12, 16*n+12, 12*n+16], [0, 20*n+10, 20], [1, 1, 2]]
        indices = np.array(tri, dtype='u4')
        result = geometry.footprint(xy, indices)
        direct = sh.union_all(sh.polygons(xy[indices[:-1], :2]))
        self.assertLess(direct.symmetric_difference(result).area, 1e-9)
        holes, _, _ = geometry._holes(result)
        self.assertAlmostEqual(sum(h.area for h in holes), result.convex_hull.area - result.area)

    def test_distance_between_shapes_not_bounding_boxes(self):
        parts = {'Tile_+000_+001': sh.Polygon([(0,0), (4,0), (0,4)]),
                 'Tile_+001_+001': sh.Polygon([(4,4), (4,2), (2,4)])}
        pair, = geometry.neighbors(parts)
        self.assertAlmostEqual(pair['xy_distance'], 2**.5)
        self.assertTrue(pair['flag_for_visual_review'])

    def test_duplicate_orientation_degeneracy_and_cache_length(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            vertices = np.array([[0,0,0,0,0], [2,0,0,1,0], [0,2,0,0,1]], dtype='<f4')
            faces = np.array([[0,1,2],[1,0,2],[2,2,1]], dtype='<u4')
            path = dest / 'test.bin'
            path.write_bytes(vertices.tobytes()+faces.tobytes())
            part = dict(mesh='test.bin', faces=3, vertices=3, depth=3, uv_outside=0)
            scene = {'tiles':[{'tile':'Tile_1_1', 'leaf':[part]}]}
            stats = geometry.analyze(scene, dest, 'leaf')[0]
            self.assertEqual(stats['duplicate_faces'], 1)
            self.assertEqual(stats['degenerate_faces'], 1)
            self.assertEqual(stats['projected_area'], 2)
            path.write_bytes(path.read_bytes()[:-1])
            with self.assertRaises(ValueError):
                decode.load_part(dest, part)

    def test_z_buffer_occlusion_and_bottom_left_uv(self):
        points = np.array([[0,0,9], [3,0,9], [0,3,9], [0,0,1], [3,0,1], [0,3,1]], dtype='f8')
        uv = np.array([[0,0]]*3 + [[1,1]]*3, dtype='f4')
        indices = np.array([[0,1,2],[3,4,5]], dtype='u4')
        tex = np.array([[[0,0,1]], [[1,0,0]]], dtype='u1')
        depth = np.full((4,4), -np.inf, 'f4')
        rgb = np.zeros((4,4,3), dtype='u1')
        render._raster(points, uv, indices, tex, depth, rgb)
        self.assertEqual(depth[1,1], 9)
        self.assertEqual(rgb[1,1].tolist(), [1,0,0])
        self.assertFalse(np.isfinite(depth[3,3]))


class TestAudit(unittest.TestCase):
    def test_report_guard_and_missing_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            model, dest = Path(tmp) / 'model', Path(tmp) / 'qa'
            model.mkdir()
            with self.assertRaises(ValueError):
                qa.audit(model, model / 'danger')
            r = qa.audit(model, dest)
            self.assertFalse(r['gate_passed'])
            self.assertTrue((dest / 'report.html').is_file())
            self.assertEqual(json.loads((dest / 'audit.json').read_text()), r)
            with self.assertRaises(FileExistsError):
                qa.audit(model, dest)

    def test_local_metadata_not_given_false_metric_or_gps_claims(self):
        with tempfile.TemporaryDirectory() as tmp:
            model = Path(tmp)
            (model / 'metadata.xml').write_text('<ModelMetadata/>')
            scene, r = {'tiles': []}, {'warnings': [], 'errors': []}
            qa._coordinates(model, model, scene, r, {'srs':'local'}, {}, [], {})
            self.assertFalse(r['coordinate_check']['gate_passed'])
            self.assertEqual(r['horizontal_units'], 'model units')
            self.assertIsNone(scene['origin'])
            self.assertFalse(r['errors'])

    def test_decoder_error_cannot_produce_passing_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            model = Path(tmp) / 'model'
            tile = model / 'Data' / 'Tile_0_0'
            tile.mkdir(parents=True)
            (tile / 'Tile_0_0.osgb').write_bytes(b'truncated')
            with patch.object(decode, 'converter', return_value=Path('unused')):
                result = qa.audit(model, Path(tmp) / 'qa')
            self.assertFalse(result['gate_passed'])
            self.assertTrue(any('magic number' in e for e in result['errors']))
