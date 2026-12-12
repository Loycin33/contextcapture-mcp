"""Read-only inspection of Bentley per-tile OSGB, independent of a running SDK or Engine."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import shutil
import tempfile
import time

import numpy as np
import shapely as sh

from osgb_decode import decode
from osgb_geometry import analyze, compare_cuts
from osgb_render import render
from osgb_report import write_html
from survey_spatial import describe_crs, read_xml, verify_coordinates, write_report


def _coordinates(model, dest, scene, result, spec, layout, photos, options):
    path = model / 'metadata.xml'
    target = options.get('production_srs') or spec.get('srs') or layout.get('srs')
    projected = (spec.get('output_crs_policy') == 'require_layout_crs'
                 or bool(options.get('production_srs')))
    expected = options.get('production_origin')
    if path.resolve() != path:
        raise ValueError('Redirected model metadata')
    md = read_xml(path, 'ModelMetadata')
    if len(md.findall('SRS')) > 1 or len(md.findall('SRSOrigin')) > 1:
        raise ValueError('Ambiguous model metadata')
    srs = (md.findtext('SRS') or '').strip()
    value = (md.findtext('SRSOrigin') or '').strip()
    origin = [float(v) for v in value.split(',')] if value else None
    if origin is not None and (len(origin) != 3 or not all(map(math.isfinite, origin))):
        raise ValueError('Invalid SRSOrigin')
    if projected and (not srs or origin is None or not target or expected is None):
        result['errors'].append('Missing projected output CRS or origin evidence')
    result.update(output_crs=srs or None, output_origin=origin, horizontal_units='model units',
                  vertical_reference='unverified', absolute_accuracy='unverified')
    scene.update(srs=srs or None, origin=origin)
    centers = [np.mean(t['bounds'], axis=0).tolist() for t in scene['tiles'] if t['leaf']]
    local = (target == 'local' or not srs or srs.lower() == 'local') and not projected
    if local:
        result['coordinate_check'] = {'status': 'unverified_local', 'gate_passed': False}
        result['warnings'].append('局部坐标未验证单位、比例尺和绝对位置。')
        return
    try:
        info = describe_crs(srs)
    except ValueError:
        if projected or spec.get('use_gps'):
            raise
        result['coordinate_check'] = {'status': 'unrecognized_srs', 'gate_passed': False}
        result['warnings'].append('未识别原生空间参考，面积与距离保留模型单位。')
        return
    if info['metric_grid']:
        result['horizontal_units'] = 'metres'
    if origin is None:
        result['errors'].append('Projected geometry lacks SRSOrigin')
    else:
        result['absolute_bounds'] = (np.array(scene['bounds']) + origin).tolist()
    if photos is None:
        result['coordinate_check'] = {'status': 'metadata_only', 'gate_passed': False}
        if projected or spec.get('use_gps'):
            result['errors'].append('Missing EXIF verification input')
        else:
            result['warnings'].append('仅有坐标元数据，缺少航片位置证据。')
        return
    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        if isinstance(photos, (list, dict)):
            photo_detail = Path(tmp) / 'photos.json'
            write_report(photo_detail, photos)
        else:
            photo_detail = Path(photos)
        checked = verify_coordinates(path, photo_detail, target or srs, expected,
                                     local_centers=centers)
    result['coordinate_check'] = checked
    if not checked['gate_passed']:
        result['errors'].extend(checked['errors'] or ['Coordinate check failed'])


def _diagnose_empty(scene, layout):
    """Locate blank cells from repeated full-width grid extents when evidence permits."""
    size = float(layout.get('tile_size') or 0)
    tiles = {}
    offsets = [[], []]
    for tile in scene['tiles']:
        match = re.fullmatch(r'Tile_([+-]?\d+)_([+-]?\d+)', tile['tile'])
        if not match:
            continue
        index = tuple(map(int, match.groups()))
        tiles[index] = tile
        if tile['bounds'] and size > 0:
            lo, hi = tile['bounds']
            for axis in (0, 1):
                if size <= hi[axis]-lo[axis] <= 1.1 * size:
                    offsets[axis].append((hi[axis]+lo[axis]) / 2 - index[axis]*size)
    grid = size > 0 and all(len(values) >= 2 and np.ptp(values) < size*.01 for values in offsets)
    details = []
    for key, tile in tiles.items():
        if not tile['empty']:
            continue
        sides = [(key[0]+dx, key[1]+dy) for dx, dy in ((1,0), (0,1), (-1,0), (0,-1))]
        item = {'tile': tile['tile'], 'evidence': 'explicit empty Node, no references or extra pages',
                'neighbors': [tiles[n]['tile'] for n in sides if n in tiles and tiles[n]['leaf']],
                'reason': 'No drawable in the source root. Reconstruction cause unverified.'}
        if grid:
            center = [float(np.median(offsets[i])) + key[i]*size for i in (0, 1)]
            item['estimated_xy'] = center
            item['nominal_size'] = size
            tile['estimated_xy'] = center
        details.append(item)
    return details


def _inspection(model, dest, result, layout, spec, photos, options):
    if not model.is_dir():
        raise ValueError('Model directory does not exist')
    errors, warnings = result['errors'], result['warnings']
    files = list(model.rglob('*.osgb'))
    if not files or any(not f.is_file() or f.resolve() != f for f in files):
        raise ValueError('Missing OSGB files or redirected model path')
    total = sum(f.stat().st_size for f in files)
    result.update(files=len(files), total_bytes=total, layout_crs=layout.get('srs'),
                  planned_tiles=layout.get('tiles'))
    if shutil.disk_usage(dest).free < 3 * total + 512 * 1024**2:
        raise ValueError('RESOURCE_LOW: insufficient space for scene cache and previews')
    start = time.monotonic()
    scene, pages = decode(model, dest, errors)
    result['decode_seconds'] = round(time.monotonic()-start, 3)
    write_report(dest / 'pages.json', pages)
    tiles = scene['tiles']
    uv_issues = [
        {'tile': tile, 'page': name, 'count': part['uv_outside'], 'depth': part.get('depth')}
        for tile, group in pages.items() for name, page in group.items()
        for part in page.get('parts', []) if part['uv_outside']
    ]
    result.update(uv_issues=uv_issues, uv_outside_all_levels=sum(p['count'] for p in uv_issues))
    if uv_issues:
        warnings.append('存在超出纹理范围的 UV，详见全层级纹理记录。')
    result.update(tiles=len(tiles), geometry_tiles=sum(bool(t['leaf']) for t in tiles),
                  empty_tiles=[t['tile'] for t in tiles if t['empty']],
                  failed_tiles=[t['tile'] for t in tiles if not t['leaf'] and not t['empty']],
                  empty_diagnostics=_diagnose_empty(scene, layout),
                  reachable_pages=sum(t['reachable_pages'] for t in tiles),
                  decoded_pages=sum('error' not in p for g in pages.values() for p in g.values()),
                  decoded_textures=sum(len(p.get('parts', [])) for g in pages.values() for p in g.values()),
                  leaf_pages=sum(len({p['source'] for p in t['leaf']}) for t in tiles),
                  bounds=scene['bounds'])
    if layout.get('tiles') is not None and len(tiles) != layout['tiles']:
        errors.append('Tile count differs from the submitted layout')
    if 'tile_names' in layout:
        expected, found = set(layout['tile_names']), set(pages)
        if expected != found:
            result['missing_tiles'] = sorted(expected - found)
            result['unexpected_tiles'] = sorted(found - expected)
            errors.append('OSGB tile names differ from the submitted layout')
    if result['geometry_tiles'] < spec.get('min_tiles', 1):
        errors.append('Insufficient non-empty textured tiles')
    if result['empty_tiles']:
        warnings.append('存在无几何、无子页的空根。需结合重建范围与引擎记录核实原因。')
    if errors:
        return
    _coordinates(model, dest, scene, result, spec, layout, photos, options)
    write_report(dest / 'scene.json', scene)
    # A failed cut must never be quietly replaced by a coarser one.
    start = time.monotonic()
    coarse, leaf = (analyze(scene, dest, level) for level in ('root', 'leaf'))
    compare_cuts(coarse, leaf)
    result['geometry_seconds'] = round(time.monotonic()-start, 3)
    start = time.monotonic()
    leaf[0]['empty_diagnostics'] = result['empty_diagnostics']
    render(scene, dest, leaf)
    result['render_seconds'] = round(time.monotonic()-start, 3)
    for cut in (coarse, leaf):
        stats = cut[0]
        stats['holes_ge_one_square_unit'] = sum(h['area'] >= 1 for h in stats['holes'])
        stats['tile_metrics'] = stats.pop('tiles')
        if result['output_origin']:
            for hole in stats['holes']:
                hole['offset_xy'] = [a + b for a, b in zip(hole['xy'], result['output_origin'])]
    result.update(coarse=coarse[0], **leaf[0])
    write_report(dest / 'coverage.json', {
        'frame': 'model-local XY', 'srs': result['output_crs'], 'origin': result['output_origin'],
        'coverage': sh.geometry.mapping(leaf[1]),
        'holes': {h['id']: sh.geometry.mapping(poly) for h, poly in zip(result['holes'], leaf[3])}
    })
    if result['hole_count']:
        warnings.append('高细节网格存在封闭投影空白。需对照航片、地物遮挡与交付边界复核。')
    if any(p['xy_distance'] > 0 for p in result['adjacent_tiles']):
        warnings.append('有索引相邻的瓦片投影不相接。最近距离不能直接视为规则接缝宽度。')
    if any(p['flag_for_visual_review'] and p['z_samples'] for p in result['adjacent_tiles']):
        warnings.append('重叠区表面高度差触发筛查。植被、悬挑和边缘重叠均可能影响结果。')
    if result['duplicate_faces'] or result['degenerate_faces'] or result['nonmanifold_edges']:
        warnings.append('存在重复面、退化面或非流形边。已保留原始几何。')
    unsampled = [pair for pair in result['adjacent_tiles']
                 if pair['xy_distance'] == 0 and pair['z_samples'] == 0]
    for pair in unsampled:
        pair.update(flag_for_visual_review=True, z_status='unsampled')
    if unsampled:
        warnings.append(f'有 {len(unsampled)} 对相交瓦片未取得共同像素样本，重叠区高差未验证。')
    if not result['adjacent_tiles'] and result['geometry_tiles'] > 1:
        warnings.append('无法从瓦片名称识别邻接关系，接缝未验证。')


def audit(model: Path, dest: Path, *, layout=None, spec=None, photos=None,
          production_options=None) -> dict:
    """Build a new local report. Accept SDK photo records or a photo-detail JSON path."""
    model, dest = Path(model).resolve(), Path(dest).resolve()
    if dest.is_relative_to(model) or model.is_relative_to(dest):
        raise ValueError('Audit and model directories must be separate')
    dest.mkdir(parents=True, exist_ok=True)
    if any(dest.iterdir()):
        raise FileExistsError('Use a fresh audit directory')
    # Prevent concurrent audit attempts from sharing a destination.
    with (dest / 'started.txt').open('x', encoding='utf-8') as fp:
        fp.write(datetime.now(timezone.utc).isoformat())
    start = time.monotonic()
    result = {'schema': 'cc_mcp.osgb/1', 'driver': 'OSGB', 'model': model.name,
              'errors': [], 'warnings': [],
              'gate_passed': False, 'scope': 'Structural integrity and supplied coordinate policy. '
              'Geometry findings require review against the delivery boundary and survey controls.'}
    try:
        _inspection(model, dest, result, layout or {}, spec or {}, photos, production_options or {})
    except Exception as exc:
        result['errors'].append(f'{type(exc).__name__}: {exc}'[:900])
    result.update(gate_passed=not result['errors'],
                  review_required=bool(result['errors'] or result['warnings']),
                  elapsed_seconds=round(time.monotonic()-start, 3))
    write_html(dest / 'report.html', result)
    write_report(dest / 'audit.json', result)
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('model', type=Path)
    ap.add_argument('dest', type=Path)
    ap.add_argument('--photos', type=Path)
    ap.add_argument('--layout', type=Path, help='JSON object with tiles, tile_size, srs')
    ap.add_argument('--production-options', type=Path)
    args = ap.parse_args()
    config = lambda path: json.loads(path.read_text(encoding='utf-8-sig')) if path else {}
    result = audit(args.model, args.dest, photos=args.photos, layout=config(args.layout),
                   production_options=config(args.production_options))
    print(json.dumps({k: result.get(k) for k in (
        'gate_passed', 'review_required', 'files', 'geometry_tiles', 'faces',
        'hole_count', 'elapsed_seconds', 'warnings', 'errors')}))
    return 0 if result['gate_passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
