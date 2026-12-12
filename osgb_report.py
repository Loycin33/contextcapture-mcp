"""Offline Chinese inspection report. Never load content from the source model."""
from html import escape


def _table(headers, rows):
    head = ''.join(f'<th>{escape(str(x))}</th>' for x in headers)
    body = ''.join('<tr>' + ''.join(f'<td>{escape(str(v))}</td>' for v in row) + '</tr>'
                   for row in rows)
    return f'<div><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def _details(r):
    metric = r['horizontal_units'] == 'metres'
    unit, area = ('m', 'm²') if metric else ('模型单位', '平方模型单位')
    coarse = r['coarse']
    overview = _table(
        ['层级', '三角面', '纹理块', '投影面积 / ' + area, '封闭空白', '面积 ≥ 1 ' + area, '空白面积 / ' + area],
        [(label, f"{c['faces']:,}", c['textures'], f"{c['projected_area']:,.2f}",
          c['hole_count'], c['holes_ge_one_square_unit'], f"{c['hole_area']:,.2f}")
         for label, c in [('根层', coarse), ('末层', r)]])
    holes = _table(['编号', '面积 / ' + area, '模型 X', '模型 Y', '相邻瓦片'],
                   [(h['id'], f"{h['area']:.3f}", *(f'{v:.3f}' for v in h['xy']),
                     ' / '.join(h['tiles'])) for h in r['holes']])
    number = lambda x: '—' if x is None else f'{x:.3f}'
    seams = _table(['瓦片对', '根层距离', '末层距离', '重叠面积', '取样点', '高度差中位数', '高度差 P95'],
                   [(' / '.join(p['tiles']), number(q['xy_distance']), number(p['xy_distance']),
                     number(p['overlap_area']), p['z_samples'], number(p.get('z_abs_median')),
                     number(p.get('z_abs_p95')))
                    for p, q in zip(r['adjacent_tiles'], coarse['adjacent_tiles'])])
    tiles = _table(['非空瓦片', '三角面', '纹理块', '退化面', '非流形边', '投影面积 / ' + area],
                   [(t['tile'], f"{t['faces']:,}", t['textures'], t['degenerate_faces'],
                     t['nonmanifold_edges'], number(t['projected_area'])) for t in r['tile_metrics']])
    check = r['coordinate_check']
    step = r['preview']['xy_step']
    covered = sum(h['uncovered_on_leaf'] <= coarse['sliver_area_cutoff'] for h in coarse['holes'])
    return f"""
    <h2>层级与覆盖范围</h2>
    <p>从 {r['tiles']} 个瓦片根递归遍历 {r['reachable_pages']} 个文件，
    全层级解码 {r['decoded_textures']} 个纹理块，末层使用 {r['leaf_pages']} 个文件。
    空瓦片为 {escape('、'.join(r['empty_tiles']) or '无')}。</p>{overview}
    <p>根层的 {coarse['hole_count']} 处封闭空白中，有 {covered} 处在末层得到完全覆盖。
    空白按三角面 XY 投影并集的封闭补集统计，过滤小于等于 {r['sliver_area_cutoff']:.2g} {area} 的数值碎片。
    投影空白不能单独证明三维网格破损。地物遮挡、采集边界和模型裁剪均需复查。</p>
    <h2>问题定位</h2><p>青线为瓦片外缘，橙色为封闭投影空白，红线为不相邻投影的最近连线。
    紫点标出高度差触发复核的瓦片对中差值最大的采样点。EMPTY* 为按相邻瓦片推算的空根位置。</p>
    <a href="issues.png"><img src="issues.png" alt="末层问题定位图"></a>
    <h2>空间参考</h2><p>原生标识 {escape(str(r['output_crs'] or '未指定'))}，
    原点 {escape(str(r['output_origin'] or '未指定'))}。坐标检查状态 {escape(check['status'])}。
    参与独立复核的瓦片中心数为 {check.get('decoded_centers', 0)}。高程基准和测量绝对精度未验证。</p>
    <h2>相邻瓦片</h2><p>距离取投影多边形的最近距离，单位为 {unit}。投影相交时距离为零。
    重叠区以 {step:.4f} {unit} 的间距对比同一 XY 位置的最高可见三角面。
    高度差 P95 大于三个采样间距时提示复核。该筛查规则不构成工程允许误差。</p>{seams}
    <h2>末层封闭空白</h2>{holes}
    <h2>瓦片几何</h2><p>跨瓦片按完整坐标、忽略绕序比较，发现 {r['duplicate_faces']} 个重复三角面。
    瓦片内部按完全相同的 XYZ 合并顶点后记录 {r['nonmanifold_edges']} 条有三个及以上邻面的边。
    本次共发现 {r['degenerate_faces']} 个零面积三角面。</p>{tiles}
    <h2>真实纹理预览</h2>
    <a href="preview.png"><img src="preview.png" alt="俯视"></a>
    <a href="oblique.png"><img src="oblique.png" alt="斜视"></a>
    """


def write_html(path, r):
    status = '检查失败' if r['errors'] else ('需复核' if r['warnings'] else '结构检查通过')
    notes = ''.join(f'<li>{escape(message)}</li>' for message in r['errors'] + r['warnings'])
    details = _details(r) if 'coarse' in r else '<p>未完成全部层级检查，不能出具完整几何结论。</p>'
    html = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>CC-MCP · OSGB 质量检查</title><style>
    body{{max-width:1100px;margin:auto;padding:28px;color:#182b36;line-height:1.72;
    font:16px/1.7 system-ui,"Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}}
    h1,h2{{line-height:1.3;margin:1.6em 0 .55em}} h1{{font-size:30px}} h2{{font-size:21px}}
    b,a{{color:#006e6c}} div{{overflow:auto}} table{{width:100%;border-collapse:collapse}}
    td,th{{padding:8px 10px;text-align:right;border-bottom:1px solid #cdd9dc;white-space:nowrap}}
    td:first-child,th:first-child{{text-align:left}} th{{background:#eaf4f4}}
    img{{display:block;width:100%;max-height:90vh;object-fit:contain;background:#101922;margin-top:12px}}
    @media print{{body{{font-size:10pt}}td,th{{padding:3px}}h2{{break-after:avoid}}img{{max-height:75vh}}}}
    </style><body><b>CC_MCP &nbsp; / &nbsp; OSGB</b>
    <h1>{escape(r['model'])} · {status}</h1><ul>{notes}</ul>
    <p>本次仅核验结构完整性与已提供的坐标要求。几何指标需结合交付范围和实测检查点判读。
    <a href="audit.json">查看原始检查记录</a></p>{details}</body></html>"""
    path.write_text(html, encoding='utf-8')
