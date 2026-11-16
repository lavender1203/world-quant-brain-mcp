"""Embedded v5 diagnostics. Only in-memory analysis and documented SDK metadata/aggregation."""


def metadata_check(brain, spec, scope, config):
    cached = config.get('metadata_cache', {}).get(spec['id'])
    if cached and cached.get('scope') == scope:
        age = (pd.Timestamp.now(tz='UTC') - pd.Timestamp(cached['observed_at'])).total_seconds()
        if 0 <= age <= 168 * 3600:
            if cached['type'] != spec['type']: raise ValueError('METADATA_TYPE_MISMATCH')
            return {'status': 'CACHED_SCOPE_TYPE', 'type': cached['type'], 'source': cached['source'], 'observed_at': cached['observed_at']}
    if not hasattr(brain, 'get_data_field'):
        return {'status': 'API_UNAVAILABLE', 'type': None}
    try:
        obj = paced_sdk_call(brain.get_data_field, spec['id'])
        meta = obj.to_dict()
        if meta.get('id') is not None and meta['id'] != spec['id']: raise ValueError('METADATA_ID_MISMATCH')
        kind = meta.get('type')
        if kind is not None and kind != spec['type']: raise ValueError('METADATA_TYPE_MISMATCH')
        rows = getattr(obj, 'data', meta.get('data', [])) or []
        rows = [r if isinstance(r, dict) else r.to_dict() for r in rows]
        rows = [r for r in rows if all(k in r for k in ('region', 'universe', 'delay'))]
        matched = any(all(str(r[k]) == str(scope[k]) for k in ('region', 'universe', 'delay')) for r in rows)
        if rows and not matched: raise ValueError('METADATA_SCOPE_MISMATCH')
        return {'status': 'SDK_SCOPE_TYPE' if matched and kind is not None else 'SDK_INCOMPLETE', 'type': kind}
    except Exception as exc:
        detail = error_detail(exc)
        if detail.startswith('METADATA_') or detail in {'HTTP_401', 'HTTP_403', 'HTTP_429', 'HTTP_500', 'HTTP_502', 'HTTP_503', 'HTTP_504'}:
            raise
        return {'status': detail, 'type': None}


def top_values(values, cap=100000):
    values = np.asarray(values, dtype=float)
    values = values[np.isfinite(values)]
    total = len(values)
    if total > cap:
        values = values[np.linspace(0, total - 1, cap, dtype=int)]
    if not len(values): return {'n': 0, 'total': total, 'unique': 0, 'top': []}
    keys, counts = np.unique(values, return_counts=True)
    order = np.lexsort((keys, -counts))[:3]
    return {'n': len(values), 'total': total, 'unique': len(keys),
            'top': [(float(keys[i]), 100. * int(counts[i]) / len(values)) for i in order]}


def element_values(frame):
    """Deterministic cell/element sample; never described as full-panel frequencies."""
    raw = frame.to_numpy(copy=False)
    selected = np.linspace(0, raw.size - 1, min(raw.size, 2048), dtype=int)
    pieces = []
    for pos in selected:
        try:
            original = np.asarray(raw.flat[pos])
            if original.ndim != 1 or not original.size: continue
            take = np.linspace(0, len(original) - 1, min(len(original), 48), dtype=int)
            original = original[take]
            values = np.asarray(original, dtype=float)
            c = {'sdk_marker_elements': 0, 'sdk_markers': {}}
            markers = marker_mask(original, c) if original.dtype.kind in 'iuf' else np.zeros(values.shape, bool)
            pieces.append(values[np.isfinite(values) & ~markers])
        except (ValueError, TypeError):
            continue
    result = top_values(np.concatenate(pieces) if pieces else [])
    result['cells_sampled'] = len(selected)
    return result


def coverage_trace(a, pool, index):
    denominators = pool.sum(axis=1)
    finite = (pool & np.isfinite(a)).sum(axis=1)
    zero = (pool & (a == 0)).sum(axis=1)
    missing = (pool & np.isnan(a)).sum(axis=1)
    blocks = np.array_split(np.arange(len(a)), min(12, len(a)))
    def trace(counts):
        result = ''
        for block in blocks:
            n = int(denominators[block].sum())
            result += '.' if not n else str(min(9, int(10 * counts[block].sum() / n)))
        return result
    daily = np.divide(finite * 100., denominators, out=np.full(len(a), np.nan), where=denominators != 0)
    low = int(np.nanargmin(daily)) if np.isfinite(daily).any() else None
    den = int(denominators.sum())
    return {'finite': trace(finite), 'zero': trace(zero), 'nan': trace(missing),
            'zero_percent': 100. * zero.sum() / den if den else None,
            'nan_percent': 100. * missing.sum() / den if den else None,
            'low_date': str(index[low].date()) if low is not None else None,
            'low_percent': float(daily[low]) if low is not None else None}


def value_neighborhood(a, index, columns):
    finite = np.isfinite(a)
    adjacent = finite[1:] & finite[:-1]
    changed = adjacent & (a[1:] != a[:-1])
    if changed.any():
        # Overflow-safe magnitude, same definition as the existing movement diagnostic.
        scale = np.maximum(np.abs(a[1:]), np.abs(a[:-1]))
        with np.errstate(over='ignore', invalid='ignore', divide='ignore'):
            x = np.divide(a[1:], scale, out=np.zeros_like(scale), where=changed)
            y = np.divide(a[:-1], scale, out=np.zeros_like(scale), where=changed)
            score = np.divide(np.abs(x - y), np.abs(x) + np.abs(y), out=np.full_like(scale, -1), where=changed)
        i, j = np.unravel_index(np.argmax(score), score.shape); i += 1
        reason = 'MAX_MOVE'
    elif finite.any():
        i, j = np.argwhere(finite)[0]; reason = 'FIRST_FINITE'
    else:
        return None
    positions = list(range(max(0, i - 1), min(len(a), i + 2)))
    return {'reason': reason, 'instrument': str(columns[j]),
            'points': [(str(index[k].date()), float(a[k, j])) for k in positions]}


def pair_neighborhood(n, d, index, columns):
    common = np.isfinite(n) & np.isfinite(d)
    adjacent = common[1:] & common[:-1]
    asynchronous = adjacent & ((n[1:] != n[:-1]) ^ (d[1:] != d[:-1]))
    if asynchronous.any():
        i, j = np.argwhere(asynchronous)[0]; i += 1; reason = 'FIRST_ASYNC'
    elif common.any():
        i, j = np.argwhere(common)[0]; reason = 'FIRST_COMMON'
    else:
        return None
    return {'reason': reason, 'instrument': str(columns[j]),
            'points': [(str(index[k].date()), float(n[k, j]), float(d[k, j]))
                       for k in range(max(0, i - 1), min(len(n), i + 2))]}


def profile_text(lines, tables, width=112):
    """Narrow plain-text fallback; exact strings, no count rounding."""
    result = []
    for line in lines:
        if line.startswith('__PROFILE_TABLE_'):
            table = tables[int(line.split('_')[-1])]
            result.append('metric'.ljust(22) + ' '.join(x.lstrip('#').rjust(17) for x in table['headers']))
            for label, values in table['rows']:
                pieces = [textwrap.wrap(x, 17, break_on_hyphens=False) or [''] for x in values]
                for row in range(max(map(len, pieces))):
                    result.append((label if row == 0 else '').ljust(22) + ' '.join((v[row] if row < len(v) else '').rjust(17) for v in pieces))
        else:
            result.extend(textwrap.wrap(line, width, replace_whitespace=False, drop_whitespace=False) or [''])
    return result


def profile_html(lines, tables):
    """Render exact evidence in responsive tables, not a wide padded pre block."""
    import html
    esc = html.escape
    parts = ['<section class="labs-profile-v5"><style>'
             '.labs-profile-v5{font:11px/1.18 Consolas,monospace;color:#182b3a;background:white;max-width:100%;overflow-wrap:anywhere}'
             'section.labs-profile-v5 table{font:inherit;width:100%;table-layout:fixed;border-collapse:collapse;margin:3px 0 5px}'
             'section.labs-profile-v5 table th,section.labs-profile-v5 table td{font:inherit;padding:1px 4px;border-bottom:1px solid #e4e9ef;vertical-align:top;overflow-wrap:anywhere;white-space:normal}'
             'section.labs-profile-v5 table th{background:#eaf0f6;font-weight:600;text-align:right}'
             'section.labs-profile-v5 table th:first-child,section.labs-profile-v5 table td:first-child{width:21%;text-align:left}'
             'section.labs-profile-v5 table td{text-align:right;font-variant-numeric:tabular-nums}'
             '.labs-profile-v5 .evidence{white-space:pre-wrap;margin:0;padding:0;line-height:1.18}'
             '.labs-profile-v5 .finish{font-weight:700;margin-top:4px}'
             '</style>']
    for line in lines:
        if line.startswith('__PROFILE_TABLE_'):
            table = tables[int(line.split('_')[-1])]
            parts.append('<table><thead><tr><th>metric</th>' + ''.join('<th>' + esc(x) + '</th>' for x in table['headers']) + '</tr></thead><tbody>')
            for label, values in table['rows']:
                parts.append('<tr><td>' + esc(label) + '</td>' + ''.join('<td>' + esc(v) + '</td>' for v in values) + '</tr>')
            parts.append('</tbody></table>')
        else:
            parts.append('<div class="evidence">' + esc(line) + '</div>')
    parts.append('</section>')
    return ''.join(parts)


def display_profile(lines, tables):
    """One display only: HTML in a real IPython kernel, stdout elsewhere."""
    try:
        from IPython import get_ipython
        from IPython.display import HTML, display
        if get_ipython() is not None and getattr(get_ipython(), 'kernel', None) is not None:
            display(HTML(profile_html(lines, tables)))
            return
    except Exception:
        pass
    print('\n'.join(profile_text(lines, tables)), flush=True)
