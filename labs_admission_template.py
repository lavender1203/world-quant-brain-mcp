"""Fixed four-part admission measurement; CONFIG is supplied by the local validator."""
print('执行中。。任务ID：' + '__REQUEST_ID__', flush=True)
import gc
import json
import math
import re
from pathlib import Path
import textwrap
import numpy as np
import pandas as pd
from brain import Brain
try:
    from brain import get_missing_value
except ImportError:
    get_missing_value = None

# __CONFIG__

marker_cache = {}


def error_detail(exc):
    message = str(exc)
    if message in {'SDK_SCOPE_MISMATCH', 'INVALID_AXES', 'DATE_SCOPE_MISMATCH', 'FIELD_AXES_MISMATCH', 'MASK_AXES', 'MASK_DOMAIN'}:
        return message
    status = re.search(r'\b(400|401|403|404|408|429|500|502|503|504)\b', message)
    return 'HTTP_' + status.group(1) if status else 'detail omitted; no URLs or credentials logged'


def marker_mask(v, c):
    dtype = str(v.dtype)
    if dtype not in marker_cache:
        try:
            if get_missing_value is None: raise ValueError('SDK marker helper unavailable')
            marker_cache[dtype] = get_missing_value(v.dtype.type)
        except Exception:
            marker_cache[dtype] = None
    marker = marker_cache[dtype]
    c['sdk_markers'][dtype] = 'unresolved' if marker is None else 'NaN' if np.isnan(marker) else str(marker)
    if marker is None:
        return np.zeros(v.shape, dtype=bool)
    try:
        found = np.isnan(v) if np.isnan(marker) else v == marker
    except TypeError:
        return np.zeros(v.shape, dtype=bool)
    c['sdk_marker_elements'] += int(found.sum())
    return found


def domain_bad(v, domain):
    if domain == 'binary': return (v != 0) & (v != 1)
    if domain == 'probability': return (v < 0) | (v > 1)
    if domain == 'log_probability': return v > 0
    if domain == 'nonnegative': return v < 0
    if domain == 'nonnegative_count': return (v < 0) | (v != np.floor(v))
    return np.zeros(v.shape, dtype=bool)


def q(v):
    v = np.asarray(v, dtype=float)
    v = v[np.isfinite(v)]
    return [None, None, None] if not v.size else [float(x) for x in np.quantile(v, [0, .5, 1])]


def breadth(v):
    v = np.asarray(v)
    return [None, None, None] if not v.size else [float(np.quantile(v, .1)), float(np.median(v)), int(v[-1])]


def numeric(frame, spec):
    raw = frame.to_numpy()
    counts = dict(none=0, scalar_nan=0, empty=0, arrays=0, scalar=0, invalid=0,
                  finite_elements=0, nan_elements=0, inf_elements=0, negative_elements=0,
                  zero_elements=0, noninteger_elements=0, nonbinary_elements=0,
                  domain_violations=0, partial_arrays=0, all_zero_arrays=0, all_nan_arrays=0,
                  sdk_marker_elements=0, sdk_markers={})
    if spec['type'] == 'MATRIX':
        a = frame.apply(pd.to_numeric, errors='coerce').to_numpy(dtype=float)
        counts['invalid'] = int((frame.notna().to_numpy() & np.isnan(a)).sum())
        for j in range(frame.shape[1]):
            original = frame.iloc[:, j].to_numpy()
            if original.dtype.kind in 'iuf':
                a[marker_mask(original, counts), j] = np.nan
            else:
                counts['sdk_markers'][str(original.dtype)] = 'unresolved'
        values = a[np.isfinite(a)]
        counts['domain_violations'] = int(domain_bad(values, spec.get('expected_domain', 'numeric')).sum())
        return a, counts, None
    result = np.full(raw.size, np.nan)
    lengths = []
    for i, value in enumerate(raw.flat):
        if value is None:
            counts['none'] += 1
            continue
        if isinstance(value, np.ndarray) and value.ndim == 0:
            if pd.isna(value.item()): counts['scalar_nan'] += 1
            else: counts['scalar'] += 1
            continue
        if pd.api.types.is_scalar(value):
            if pd.isna(value): counts['scalar_nan'] += 1
            else: counts['scalar'] += 1
            continue
        try:
            original = np.asarray(value)
            v = np.asarray(value, dtype=float)
            if v.ndim != 1: raise ValueError('not a 1D numeric array')
        except (TypeError, ValueError):
            counts['invalid'] += 1
            continue
        if not v.size:
            counts['empty'] += 1
            continue
        counts['arrays'] += 1
        lengths.append(len(v))
        marker = marker_mask(original, counts) if original.dtype.kind in 'iuf' else np.zeros(v.shape, dtype=bool)
        if original.dtype.kind not in 'iuf': counts['sdk_markers'][str(original.dtype)] = 'unresolved'
        if v.size == 1:
            x = float(v[0])
            ok = math.isfinite(x) and not bool(marker[0])
            counts['finite_elements'] += int(ok)
            counts['nan_elements'] += int(math.isnan(x))
            counts['inf_elements'] += int(math.isinf(x))
            counts['all_nan_arrays'] += int(math.isnan(x))
            counts['partial_arrays'] += int(not ok)
            if ok:
                counts['negative_elements'] += int(x < 0)
                counts['zero_elements'] += int(x == 0)
                counts['all_zero_arrays'] += int(x == 0)
                counts['noninteger_elements'] += int(not x.is_integer())
                counts['nonbinary_elements'] += int(x != 0 and x != 1)
                counts['domain_violations'] += int(domain_bad(v, spec.get('expected_domain', 'numeric')).sum())
                result[i] = x  # All three planned aggregates equal the sole finite element.
            continue
        finite = np.isfinite(v) & ~marker
        valid = v[finite]
        counts['finite_elements'] += int(finite.sum())
        counts['nan_elements'] += int(np.isnan(v).sum())
        counts['inf_elements'] += int(np.isinf(v).sum())
        counts['negative_elements'] += int((valid < 0).sum())
        counts['zero_elements'] += int((valid == 0).sum())
        counts['noninteger_elements'] += int((valid != np.floor(valid)).sum())
        counts['nonbinary_elements'] += int(((valid != 0) & (valid != 1)).sum())
        counts['domain_violations'] += int(domain_bad(valid, spec.get('expected_domain', 'numeric')).sum())
        counts['all_zero_arrays'] += int(finite.all() and (v == 0).all())
        counts['all_nan_arrays'] += int(np.isnan(v).all())
        if not finite.all():
            counts['partial_arrays'] += 1
            continue  # Empty/partial/missing arrays are never silently filled or nan-aggregated.
        with np.errstate(over='ignore', invalid='ignore'):
            result[i] = {'mean': np.mean, 'sum': np.sum, 'max': np.max}[spec['aggregate']](v)
    return result.reshape(raw.shape), counts, q(lengths)


def measure(frame, spec, pool):
    a, c, lengths = numeric(frame, spec)
    finite = np.isfinite(a) & pool
    adjacent = finite[1:] & finite[:-1]
    changes = adjacent & (a[1:] != a[:-1])
    events = np.vstack([np.zeros((1, a.shape[1]), dtype=bool), changes])
    entries = np.vstack([np.zeros((1, a.shape[1]), dtype=bool), pool[1:] & pool[:-1] & np.isfinite(a[1:]) & ~np.isfinite(a[:-1])])
    onsets = np.vstack([np.zeros((1, a.shape[1]), dtype=bool), adjacent & (a[:-1] == 0) & (a[1:] != 0)])
    gaps = []
    calendar = frame.index.to_numpy(dtype='datetime64[D]').astype('int64')
    for j in np.flatnonzero(events.sum(axis=0) > 1):
        gaps.extend(np.diff(calendar[events[:, j]]).tolist())
    selected = a[finite]
    fatal = []
    if c['invalid']: fatal.append('NONNUMERIC')
    if c['scalar']: fatal.append('VECTOR_SCALAR')
    if c['inf_elements'] or (pool & np.isinf(a)).any(): fatal.append('INF')
    if not selected.size: fatal.append('NO_FINITE')
    if spec.get('domain_basis') == 'official' and c['domain_violations']: fatal.append('DOMAIN')
    m = {'id': spec['id'], 'type': spec['type'], 'aggregate': spec.get('aggregate'), 'raw': False,
         'shape': list(frame.shape), 'dtype': sorted(set(frame.dtypes.astype(str))),
         'finite': int(finite.sum()), 'missing': int((pool & np.isnan(a)).sum()),
         'zero': int((finite & (a == 0)).sum()), 'negative': int((finite & (a < 0)).sum()),
         'inf': int((pool & np.isinf(a)).sum()), 'representation': c, 'length_min_median_max': lengths,
         'value_min_median_max': q(selected), 'adjacent_pairs': int(adjacent.sum()), 'changed_pairs': int(changes.sum()),
         'change_fraction': float(changes.sum() / adjacent.sum()) if adjacent.any() else None,
         'change_gap_calendar_days_min_median_max': q(gaps),
         'daily_finite_p10_median_final': breadth(finite.sum(axis=1)),
         'daily_nonzero_p10_median_final': breadth((finite & (a != 0)).sum(axis=1)),
         'daily_change_p10_median_final': breadth(events.sum(axis=1)),
         'daily_missing_to_finite_p10_median_final': breadth(entries.sum(axis=1)),
         'daily_zero_to_nonzero_p10_median_final': breadth(onsets.sum(axis=1)),
         'timing_note': spec.get('timing_note'), 'timing_source_ref': spec.get('timing_source_ref'),
         'domain_basis': spec.get('domain_basis', 'unknown'), 'domain_source_ref': spec.get('domain_source_ref'),
         'fatal_codes': fatal}
    return m, a


scope = CONFIG['requested_scope']
out = {'schema_version': 'labs-admission/v2', 'request_id': CONFIG.get('request_id'),
       'requested_scope': scope, 'observed_scope': None, 'period': None, 'shape': None,
       'mask_verified': False, 'mask_error': None, 'denominator': 'loaded panel; daily universe unverified',
       'fields': [], 'pair': None, 'errors': [], 'json_saved': False}
pair_config = CONFIG.get('pair_check')
pair_ids = set() if pair_config is None else {pair_config['numerator'], pair_config['denominator']}
pair_arrays = {}
first = None
pool = None
try:
    brain = Brain(region=scope['region'], universe=scope['universe'], delay=scope['delay'])
    actual = {k: getattr(brain, k, None) for k in ('region', 'universe', 'delay')}
    instrument_type = getattr(brain, 'instrument_type', getattr(brain, 'instrumentType', None))
    if instrument_type is not None and instrument_type != 'EQUITY': raise ValueError('SDK_SCOPE_MISMATCH')
    out['observed_scope'] = dict(actual, instrument_type=instrument_type, universe=None)
    out['scope_proof'] = 'SDK region/universe/delay attributes; source type from request; instrument type unknown if SDK omits it'
    out['sdk_requested_universe'] = actual['universe']
    if actual != {k: scope[k] for k in actual}: raise ValueError('SDK_SCOPE_MISMATCH')
    for spec in CONFIG['fields']:
        try:
            frame = brain.get_data_frame(spec['id'], region=scope['region'], universe=scope['universe'],
                delay=scope['delay'], raw=False,
                dates=[('>=', CONFIG['requested_period']['start']), ('<=', CONFIG['requested_period']['end'])])
            if not len(frame) or not frame.index.is_unique or not frame.columns.is_unique or not frame.index.is_monotonic_increasing:
                raise ValueError('INVALID_AXES')
            if frame.index.min() < pd.Timestamp(CONFIG['requested_period']['start']) or frame.index.max() > pd.Timestamp(CONFIG['requested_period']['end']):
                raise ValueError('DATE_SCOPE_MISMATCH')
            if first is None:
                first = (frame.index.copy(), frame.columns.copy())
                out['shape'] = list(frame.shape)
                out['period'] = [str(frame.index.min().date()), str(frame.index.max().date())]
                out['index_gap_calendar_days_min_median_max'] = q(np.diff(frame.index.to_numpy(dtype='datetime64[D]').astype('int64')))
                pool = np.ones(frame.shape, dtype=bool)
                if CONFIG.get('membership_cache'):
                    try:
                        cache = CONFIG['membership_cache']
                        mask = pd.read_pickle(cache['path'])
                        if not mask.index.equals(frame.index) or not mask.columns.equals(frame.columns): raise ValueError('MASK_AXES')
                        mv = mask.to_numpy(dtype=float)
                        if not np.isfinite(mv).all() or not np.isin(mv, [0, 1]).all(): raise ValueError('MASK_DOMAIN')
                        pool = mv == 1
                        out['mask_verified'] = True
                        out['observed_scope']['universe'] = scope['universe']
                        out['mask_scope_evidence_ref'] = cache['scope_evidence_ref']
                        out['denominator'] = 'dated members; cached scope provenance supplied'
                        del mask, mv
                    except Exception as exc:
                        out['mask_error'] = type(exc).__name__ + ': ' + error_detail(exc)
            if not frame.index.equals(first[0]) or not frame.columns.equals(first[1]): raise ValueError('FIELD_AXES_MISMATCH')
            measured, a = measure(frame, spec, pool)
            out['fields'].append(measured)
            if spec['id'] in pair_ids: pair_arrays[spec['id']] = a
            del frame, a
            gc.collect()
        except Exception as exc:
            out['errors'].append({'field': spec['id'], 'error': type(exc).__name__, 'detail': error_detail(exc)})
            break  # No retries, alternate representation or extra downloads in this admission run.
    if pair_config and pair_ids <= pair_arrays.keys():
        n, d = pair_arrays[pair_config['numerator']], pair_arrays[pair_config['denominator']]
        fn, fd = np.isfinite(n) & pool, np.isfinite(d) & pool
        common = fn & fd
        bad = common & ((n < 0) | (d < 0) | (n > d)) if pair_config['kind'] == 'subset' else np.zeros(n.shape, dtype=bool)
        eligible = common & ~bad & (d > 0 if pair_config['kind'] == 'subset' else d != 0)
        ratio = np.full(n.shape, np.nan)
        if pair_config['kind'] != 'co_observed':
            with np.errstate(over='ignore', invalid='ignore', divide='ignore'):
                np.divide(n, d, out=ratio, where=eligible)
        out['pair'] = {'kind': pair_config['kind'], 'numerator': pair_config['numerator'], 'denominator': pair_config['denominator'],
                       'axis_aligned': True, 'common': int(common.sum()), 'mask_disagreement': int((fn ^ fd).sum()),
                       'common_daily_p10_median_final': breadth(common.sum(axis=1)), 'relation_violations': int(bad.sum()),
                       'zero_denominator': int((common & (d == 0)).sum()),
                       'ratio_finite': int(np.isfinite(ratio).sum()) if pair_config['kind'] != 'co_observed' else None,
                       'ratio_min_median_max': q(ratio[eligible]) if pair_config['kind'] != 'co_observed' else None,
                       'ratio_overflow': int((eligible & ~np.isfinite(ratio)).sum()) if pair_config['kind'] != 'co_observed' else None,
                       'element_pairing_verified': False}
except Exception as exc:
    out['errors'].append({'field': None, 'error': type(exc).__name__, 'detail': error_detail(exc)})


def cell(v):
    if v is None: return 'NA'
    if isinstance(v, (list, tuple)): return '/'.join(cell(x) for x in v)
    if isinstance(v, str): return v
    if not np.isfinite(v): return 'NA'
    return str(v) if isinstance(v, (int, np.integer)) else format(float(v), '.4g')


lines = ['ADMISSION ' + CONFIG['dataset_id'] + ' ' + scope['region'] + ' ' + scope['universe'] + ' D' + str(scope['delay']),
         'Actual period/shape ' + str(out['period']) + ' ' + str(out['shape']),
         'MASK=' + str(int(out['mask_verified'])) + ' denominator=' + out['denominator']]
lines.append('Denominator daily p10/md/end ' + cell(breadth(pool.sum(axis=1))) if pool is not None else 'Denominator unavailable')
metrics = [
    ('Finite/missing', lambda m: [m['finite'], m['missing']]),
    ('Zero/negative/Inf', lambda m: [m['zero'], m['negative'], m['inf']]),
    ('Vec None/NaN/empty', lambda m: [m['representation'][k] for k in ('none', 'scalar_nan', 'empty')] if m['type'] == 'VECTOR' else None),
    ('Vec arrays/scalar/bad', lambda m: [m['representation'][k] for k in ('arrays', 'scalar', 'invalid')] if m['type'] == 'VECTOR' else [None, None, m['representation']['invalid']]),
    ('Vec length min/md/max', lambda m: m['length_min_median_max']),
    ('Vec all0/allNaN', lambda m: [m['representation']['all_zero_arrays'], m['representation']['all_nan_arrays']] if m['type'] == 'VECTOR' else None),
    ('Elem finite/NaN/Inf', lambda m: [m['representation'][k] for k in ('finite_elements', 'nan_elements', 'inf_elements')] if m['type'] == 'VECTOR' else None),
    ('Elem neg/0/noninteger', lambda m: [m['representation'][k] for k in ('negative_elements', 'zero_elements', 'noninteger_elements')] if m['type'] == 'VECTOR' else None),
    ('Nonbinary/partialVec', lambda m: [m['representation']['nonbinary_elements'], m['representation']['partial_arrays']] if m['type'] == 'VECTOR' else None),
    ('Domain violations', lambda m: m['representation']['domain_violations']),
    ('SDK marker/unknown', lambda m: [m['representation']['sdk_marker_elements'], sum(x == 'unresolved' for x in m['representation']['sdk_markers'].values())]),
    ('Value min/md/max', lambda m: m['value_min_median_max']),
    ('Adj pairs/changes', lambda m: [m['adjacent_pairs'], m['changed_pairs']]),
    ('Changed fraction', lambda m: m['change_fraction']),
    ('Update gap days', lambda m: m['change_gap_calendar_days_min_median_max']),
    ('Daily fin p10/md/end', lambda m: m['daily_finite_p10_median_final']),
    ('Daily nz p10/md/end', lambda m: m['daily_nonzero_p10_median_final']),
    ('Daily chg p10/md/end', lambda m: m['daily_change_p10_median_final']),
    ('Missing->fin breadth', lambda m: m['daily_missing_to_finite_p10_median_final']),
    ('Zero->nonzero breadth', lambda m: m['daily_zero_to_nonzero_p10_median_final']),
    ('Fatal numeric codes', lambda m: ','.join(m['fatal_codes']) or 'NONE'),
]
for start in range(0, len(CONFIG['fields']), 5):
    if start:
        lines.append('-------')
    for i, spec in enumerate(CONFIG['fields'][start:start + 5], start + 1):
        lines.extend(textwrap.wrap(str(i) + ' ' + spec['id'] + ' ' + spec['type'] + ' raw=False agg=' + str(spec.get('aggregate')), 176))
    columns = out['fields'][start:start + 5]
    lines.append('metric'.ljust(24) + ' '.join(str(start + i + 1).rjust(28) for i in range(len(columns))))
    for label, fn in metrics:
        parts = [textwrap.wrap(cell(fn(m)), 28, break_long_words=True, break_on_hyphens=False) or [''] for m in columns]
        for row in range(max([len(x) for x in parts] or [1])):
            lines.append((label if row == 0 else '').ljust(24) + ' '.join((x[row] if row < len(x) else '').rjust(28) for x in parts))
if out['pair']:
    p = out['pair']
    lines.append('PAIR ' + p['kind'] + ' common/maskDiff/relationBad/den0 ' + cell([p[k] for k in ('common', 'mask_disagreement', 'relation_violations', 'zero_denominator')]))
    lines.append('PAIR daily p10/md/end ' + cell(p['common_daily_p10_median_final']) + ' ratio min/md/max ' + cell(p['ratio_min_median_max']))
lines.append('TIME index/value changes are observed; publication/availability/PIT need supplied source. Unknown is not auto-fatal.')
lines.append('VECTOR aggregate only; no slot pairing/additivity/FastExpr equivalence proved. Domain interpretation needs official source.')
lines.append('Representation/domain counts=loaded panel; aggregate/change/breadth counts=stated denominator.')
lines.append('CLOCK/domain sources belong in the report; measurement does not establish admission.')
for error in out['errors']:
    lines.extend(textwrap.wrap('ERROR ' + str(error['field']) + ' ' + error['error'] + ' ' + error['detail'], 176))
out['screen_lines'] = lines
try:
    out['json_saved'] = True
    Path(CONFIG['output']).write_text(json.dumps(out, ensure_ascii=False, allow_nan=False), encoding='utf-8')
except Exception as exc:
    out['json_saved'] = False
    lines.append('JSON_SAVE_ERROR ' + type(exc).__name__ + '; screenshot remains usable, no export loop')
print('\n'.join(lines), flush=True)
print('测量失败' if out['errors'] else '执行完成', flush=True)
