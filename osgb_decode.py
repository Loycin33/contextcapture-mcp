"""Read Bentley tiled OSGB through OpenSceneGraph, keeping the original UVs.

The scene cache contains indexed triangles in *model-local*, Z-up coordinates.
It is derived data. Neither osgconv nor this module writes to the model tree.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile

import numpy as np
from PIL import Image


def converter():
    config = Path(__file__).resolve().parent / 'config' / 'viewer.local.json'
    if config.is_file():
        path = json.loads(config.read_text(encoding='utf-8-sig')).get('osgconv')
    else:
        path = os.getenv('CC_MCP_OSGCONV')
    if not path or not Path(path).is_absolute() or not Path(path).is_file():
        raise FileNotFoundError('Set CC_MCP_OSGCONV or config/viewer.local.json to osgconv')
    return Path(path).resolve()


def _texture(raw, name):
    """Recover the original inline JPEG instead of re-encoding through the OBJ writer."""
    key = name.encode('ascii')
    tag = struct.pack('<I', len(key)) + key
    offset = raw.find(tag)
    if offset < 0:
        raise ValueError(f'No inline texture record for {name}')
    if raw.find(tag, offset + 1) >= 0:
        raise ValueError(f'Ambiguous repeated texture record {name}')
    offset += len(tag)
    if offset + 12 > len(raw):
        raise ValueError(f'Truncated texture header {name}')
    hint, mode, length = struct.unpack_from('<III', raw, offset)
    data = raw[offset + 12:offset + 12 + length]
    if (hint, mode) != (2, 1) or len(data) != length or not data.endswith(b'\xff\xd9'):
        raise ValueError(f'Unsupported or truncated inline texture {name}')
    with Image.open(io.BytesIO(data), formats=['JPEG']) as image:
        if image.width * image.height > 64 * 1024**2:
            raise ValueError(f'Excessive texture dimensions for {name}')
        image.load()
        return data, list(image.size)


def _array(block, declaration, width, dtype):
    match = re.search(declaration + rb'\s+(\d+)\s*\{([^{}]*)\}', block)
    if not match:
        raise ValueError('Unsupported or missing array ' + declaration.decode())
    values = np.fromstring(match[2], dtype=dtype, sep=' ')
    if not values.size or values.size != int(match[1]) * width or not np.isfinite(values).all():
        raise ValueError(f'Invalid array {declaration.decode()}')
    return values.reshape(-1, width)


def _node_parts(text):
    """Pair each fallback with *its own* external page. No filename LOD guesses."""
    if re.search(rb'\b(?:\w*Transform|LOD|ProxyNode|Switch|Billboard)\s*\{', text):
        raise ValueError('Unsupported transform or LOD node')
    masks = re.findall(rb'\bnodeMask\s+(\S+)', text)
    if len(masks) != text.count(b'nodeMask') or any(int(m, 0) != 0xffffffff for m in masks):
        raise ValueError('Unsupported node visibility mask')
    switches = re.findall(rb'\bDisableExternalChildrenPaging\s+(\S+)', text)
    if (len(switches) != text.count(b'DisableExternalChildrenPaging')
            or any(s.upper() not in {b'0', b'FALSE'} for s in switches)):
        raise ValueError('Disabled or ambiguous external child paging')
    if re.match(rb'Node\s*\{', text) and b'Geometry' not in text:
        return []
    blocks = re.split(rb'\bGeometry\s*\{', text)
    if len(blocks) < 2:
        raise ValueError('No drawable and no explicit empty Node')
    parts = []
    for prefix, body in zip(blocks, blocks[1:]):
        # The Bentley writer uses one Geode and one drawable per branch.
        # Do not flatten unknown nested pagers, external transforms or shared states.
        names = re.findall(rb'FileNameList\s+2\s*\{\s*""\s*"?([^"\s{}]+)"?\s*\}', prefix)
        if (len(names) > 1 or prefix.count(b'PagedLOD {') != len(names)
                or prefix.count(b'FileNameList') != len(names)
                or not re.search(rb'num_drawables\s+1\s*$', prefix)):
            raise ValueError('Unsupported PagedLOD branch or drawable topology')
        child = names[0].decode('ascii') if names else None
        if child and not re.fullmatch(r'[\w.+-]+\.osgb', child, re.I | re.ASCII):
            raise ValueError(f'Invalid or nonlocal OSGB reference {child!r}')
        if child:
            ranges = re.findall(
                rb'\bRangeMode\s+PIXEL_SIZE_ON_SCREEN\s+RangeList\s+2\s*\{([^{}]*)\}', prefix)
            if (len(ranges) != 1 or prefix.count(b'RangeList') != 1
                    or prefix.count(b'RangeMode') != 1 or len(ranges[0].split()) != 4):
                raise ValueError('Unsupported PagedLOD range convention')
            limits = list(map(float, ranges[0].split()))
            lo, stop, start, hi = limits
            if not all(map(math.isfinite, limits)) or not lo == 0 < stop == start < hi:
                raise ValueError('Noncontiguous or inverted PagedLOD ranges')
        parts.append((child, body))
    if b'PagedLOD {' in blocks[-1]:
        raise ValueError('Pager with missing drawable')
    return parts


def _geometry(block):
    if (not re.search(rb'PrimitiveSets\s+1\s*\{', block)
            or block.count(b'VertexArray ') != 1 or block.count(b'TexCoordArray ') != 1):
        raise ValueError('Expected one indexed, textured triangle mesh')
    xyz = _array(block, rb'VertexArray Vec3Array', 3, '<f4')
    uv = _array(block, rb'TexCoordArray 0 Vec2Array', 2, '<f4')
    idx = _array(block, rb'DrawElementsU(?:Int|Short|Byte) TRIANGLES', 1, '<u4')
    if len(xyz) != len(uv) or idx.max() >= len(xyz) or idx.size % 3:
        raise ValueError('UV count mismatch or invalid triangle indices')
    maps = re.findall(rb'\bfile "([\w.+-]+\.jpe?g)"', block, re.I)
    if len(maps) != 1:
        raise ValueError('Expected one local JPEG texture per drawable')
    return xyz, uv, idx.reshape(-1, 3), maps[0].decode('ascii')


def _page(exe, src, cache, number):
    raw = src.read_bytes()
    if raw[:8] != bytes.fromhex('a10e916c4545fb1a'):
        raise ValueError('Missing OSGB magic number')
    with tempfile.TemporaryDirectory(dir=cache) as temp:
        # Give the reader just this page in an ASCII-named sandbox directory.
        # Do not enable OutputTextureFiles: embedded paths must not control writes.
        (Path(temp) / 'page.osgb').write_bytes(raw)
        env = {**os.environ, 'PATH': str(exe.parent) + os.pathsep + os.environ.get('PATH', ''),
               'TMP': temp, 'TEMP': temp, 'OSG_OPTIMIZER': 'OFF', 'OSG_FILE_PATH': ''}
        proc = subprocess.run([str(exe), '-O', 'precision 16', 'page.osgb', 'page.osg'],
                              cwd=temp, env=env, capture_output=True, timeout=120,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        path = Path(temp) / 'page.osg'
        if proc.returncode or not path.is_file():
            raise ValueError(f'osgconv exit {proc.returncode}: {proc.stderr[-250:]!r}')
        text = path.read_bytes()
    entries = _node_parts(text)
    if raw.count(b'osg::Geometry') != len(entries) or raw.count(b'osg::PagedLOD') != sum(
            bool(child) for child, _ in entries):
        raise ValueError('OSGB and decoded scene disagree on geometry or pager count')
    parts = []
    textures = set()
    for ordinal, (child, block) in enumerate(entries):
        xyz, uv, idx, name = _geometry(block)
        if name.casefold() in textures:
            raise ValueError(f'Ambiguous repeated drawable texture {name}')
        textures.add(name.casefold())
        texture, size = _texture(raw, name)
        base = cache / f'{number:06d}-{ordinal}'
        with base.with_suffix('.bin').open('xb') as target:
            np.column_stack((xyz, uv)).tofile(target)
            idx.tofile(target)
        with base.with_suffix('.jpg').open('xb') as target:
            target.write(texture)
        parts.append({
            'source': src.name, 'child': child, 'vertices': len(xyz), 'faces': len(idx),
            'bounds': [xyz.min(axis=0).tolist(), xyz.max(axis=0).tolist()],
            'mesh': f'mesh/{base.name}.bin', 'texture': f'mesh/{base.name}.jpg',
            'texture_size': size, 'uv_outside': int(np.any((uv < 0) | (uv > 1), axis=1).sum())
        })
    return {'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw), 'parts': parts}


def load_part(dest, part):
    dest = dest.resolve()
    path = dest / part['mesh']
    if not path.is_relative_to(dest) or path.resolve() != path or path.suffix != '.bin':
        raise ValueError('Invalid scene cache location')
    n, f = part['vertices'], part['faces']
    if (type(n) is not int or type(f) is not int or n <= 0 or f <= 0
            or path.stat().st_size != 20 * n + 12 * f):
        raise ValueError(f'Truncated cache {path.name}')
    with path.open('rb') as source:
        xyzuv = np.fromfile(source, '<f4', n * 5).reshape(-1, 5)
        indices = np.fromfile(source, '<u4', f * 3).reshape(-1, 3)
    if len(xyzuv) != n or len(indices) != f or indices.max() >= n or not np.isfinite(xyzuv).all():
        raise ValueError(f'Invalid cached vertices or indices {path.name}')
    return xyzuv, indices


def bounds(parts):
    boxes = np.array([item['bounds'] for item in parts if item['bounds'] is not None])
    if boxes.size:
        return [boxes[:, 0].min(axis=0).tolist(), boxes[:, 1].max(axis=0).tolist()]
    return None


def trace_tile(tile, pages, errors):
    used = set()
    result = {'tile': tile, 'root': [], 'medium': [], 'leaf': []}

    def visit(name, depth, ancestors):
        if name in ancestors:
            errors.append(f'{tile}: PagedLOD cycle at {name}')
            return
        if name in used:
            errors.append(f'{tile}: duplicate page reference {name}')
            return
        if name not in pages:
            errors.append(f'{tile}: missing OSGB page {name}')
            return
        if depth > 64:
            errors.append(f'{tile}: excessive PagedLOD depth at {name}')
            return
        used.add(name)
        page = pages[name]
        if 'error' in page:
            return
        if depth and not page['parts']:
            errors.append(f'{tile}: empty refinement {name}')
        for part in page['parts']:
            part['depth'] = depth
            if not depth:
                result['root'].append(part)
            if depth == 3 or (depth < 3 and not part['child']):
                result['medium'].append(part)
            if part['child']:
                visit(part['child'], depth + 1, ancestors | {name})
            else:
                result['leaf'].append(part)

    root = tile + '.osgb'
    visit(root, 0, set())
    orphaned = sorted(set(pages) - used)
    if orphaned:
        errors.append(f'{tile}: {len(orphaned)} unreachable pages, e.g. {orphaned[0]}')
    result.update(bounds=bounds(result['leaf']), pages=len(pages), reachable_pages=len(used),
                  empty=pages.get(root, {}).get('parts') == [] and len(pages) == 1)
    return result


def decode(model, dest, errors):
    exe = converter()
    cache = dest / 'mesh'
    cache.mkdir()
    groups = sorted(p for p in (model / 'Data').glob('Tile_*') if p.is_dir())
    if not groups:
        raise ValueError('Missing Data/Tile_* directories')
    pages = {group.name: {} for group in groups}
    files = sorted(model.rglob('*.osgb'))
    if any(not src.resolve().is_relative_to(model) or src.resolve() != src for src in files):
        raise ValueError('OSGB link points outside the expected model tree')

    def convert(item):
        number, src = item
        try:
            if src.stat().st_size > 128 * 1024**2:
                raise ValueError('OSGB page exceeds 128 MiB decoder budget')
            return src, _page(exe, src, cache, number)
        except (ValueError, OSError, struct.error, subprocess.TimeoutExpired,
                Image.DecompressionBombError) as exc:
            return src, {'error': str(exc)}

    with ThreadPoolExecutor(max_workers=3) as executor:
        for src, result in executor.map(convert, enumerate(files)):
            if 'error' in result:
                errors.append(f"{src.name}: {result['error']}")
            if src.parent not in groups:
                errors.append(f'Unexpected OSGB outside tile folders: {src.name}')
                continue
            pages[src.parent.name][src.name] = result
    tiles = [trace_tile(name, group, errors) for name, group in pages.items()]
    scene = {'schema': 'cc_mcp.mesh/1', 'tiles': tiles, 'bounds': bounds(tiles)}
    return scene, pages
