"""Enhanced field profile v5.0: behavior, strict aggregation, and source-backed evidence."""
print('执行中。。任务ID：' + '__REQUEST_ID__', flush=True)
import gc
import math
import re
import textwrap
import time
import numpy as np
import pandas as pd
from brain import Brain
try:
    from brain import get_missing_value
except ImportError:
    get_missing_value = None

# __CONFIG__

SDK_MIN_REQUEST_START_GAP_SECONDS = 1.0
_last_sdk_request_started = None


def paced_sdk_call(method, *args, **kwargs):
    """Space SDK requests without changing their arguments or retrying failures."""
    global _last_sdk_request_started
    if _last_sdk_request_started is not None:
        remaining = SDK_MIN_REQUEST_START_GAP_SECONDS - (time.monotonic() - _last_sdk_request_started)
        if remaining > 0:
            time.sleep(remaining)
    _last_sdk_request_started = time.monotonic()
    return method(*args, **kwargs)

marker_cache = {}


def error_detail(exc):
    message = str(exc)
    if message in {'SDK_SCOPE_MISMATCH', 'INVALID_AXES', 'DATE_SCOPE_MISMATCH', 'FIELD_AXES_MISMATCH', 'MASK_AXES', 'MASK_DOMAIN', 'METADATA_TYPE_MISMATCH', 'METADATA_ID_MISMATCH', 'METADATA_SCOPE_MISMATCH'}:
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
    v = np.sort(v[np.isfinite(v)])
    if not v.size: return [None, None, None]
    mid = len(v) // 2
    median = float(v[mid]) if len(v) % 2 else float(v[mid - 1] / 2 + v[mid] / 2)
    return [float(v[0]), median, float(v[-1])]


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
    counts["_vector_lengths"] = np.full(raw.shape, np.nan)
    counts["aggregate_nonfinite"] = 0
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
        counts["_vector_lengths"].flat[i] = len(v)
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
        counts["aggregate_nonfinite"] += int(not np.isfinite(result[i]))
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
    vector_lengths = c.pop("_vector_lengths", None)
    m["diagnostics"] = field_diagnostics(a, frame, vector_lengths)
    return m, a


def quantiles(values):
    values = np.asarray(values, dtype=float)
    values = values[np.isfinite(values)]
    probabilities = [0, .01, .05, .25, .5, .75, .95, .99, 1]
    # Nearest observations avoid interpolation overflow for opposite huge finite values.
    ordered = np.sort(values)
    return {label: (float(ordered[int(round(p * (len(ordered) - 1)))]) if len(ordered) else None)
            for label, p in zip(['min', 'p01', 'p05', 'p25', 'p50', 'p75', 'p95', 'p99', 'max'], probabilities)}


def runs(mask):
    edges = np.diff(np.r_[False, np.asarray(mask, dtype=bool), False].astype(np.int8))
    return list(zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)))


# Labs startup's credential-refresh thread uses a global named `interval`.
# Keep this helper distinct so executing the cell cannot replace that timer.
def profile_date_interval(index, start, end):
    return {'start': str(index[start].date()), 'end': str(index[end - 1].date()),
            'observations': int(end - start),
            'calendar_days_inclusive': int((index[end - 1] - index[start]).days + 1),
            'left_censored': bool(start == 0), 'right_censored': bool(end == len(index))}


def dated_runs(mask, index, limit=3):
    spans = runs(mask)
    ranked = sorted(spans, key=lambda x: (-(x[1] - x[0]), x[0]))
    return {'count': len(spans), 'top': [profile_date_interval(index, s, e) for s, e in ranked[:limit]],
            'omitted_count': max(0, len(spans) - limit)}


def field_diagnostics(a, frame, vector_lengths=None):
    finite = np.isfinite(a)
    adjacent = finite[1:] & finite[:-1]
    changed = adjacent & (a[1:] != a[:-1])
    daily = finite.sum(axis=1)
    idx, rows, cols = frame.index, *a.shape
    entries = ~finite[:-1] & finite[1:]
    exits = finite[:-1] & ~finite[1:]
    # Normalized symmetric movement: no epsilon and no overflow in x-y or |x|+|y|.
    x, y = a[1:][changed], a[:-1][changed]
    scale = np.maximum(np.abs(x), np.abs(y))
    normalized = np.abs(x / scale - y / scale) / (np.abs(x / scale) + np.abs(y / scale))
    finite_runs, constant_runs, missing_runs, longest_missing = [], [], [], []
    interior_missing = []
    age_left_censored = 0
    last_age_days, last_age_rows = [], []
    calendar = idx.to_numpy(dtype='datetime64[D]').astype('int64')
    # Inter-change gaps are counted only within an uninterrupted finite segment.
    within_segment_gaps = []
    for col in range(cols):
        spans = runs(finite[:, col])
        for start, end in spans:
            finite_runs.append(end - start)
            changes = np.flatnonzero(a[start + 1:end, col] != a[start:end - 1, col]) + start + 1
            bounds = np.r_[start, changes, end]
            constant_runs.extend(np.diff(bounds).tolist())
            within_segment_gaps.extend(np.diff(calendar[changes]).tolist())
        for start, end in runs(~finite[:, col]):
            missing_runs.append(end - start)
            candidate = dict(profile_date_interval(idx, start, end), instrument=str(frame.columns[col]), column=col)
            longest_missing.append(candidate)
            # Bound memory: keep only the largest three intervals globally.
            longest_missing.sort(key=lambda z: (-z['observations'], z['column'], z['start']))
            del longest_missing[3:]
            if start > 0 and end < rows:
                interior_missing.append(candidate)
                interior_missing.sort(key=lambda z: (-z["observations"], z["column"], z["start"]))
                del interior_missing[3:]
        if finite[-1, col]:
            start, end = spans[-1]
            changes = np.flatnonzero(a[start + 1:end, col] != a[start:end - 1, col]) + start + 1
            anchor = int(changes[-1]) if len(changes) else start
            age_left_censored += int(start == 0 and not len(changes))
            last_age_rows.append(rows - 1 - anchor)
            last_age_days.append(int(calendar[-1] - calendar[anchor]))
    year_rows = []
    for year in np.unique(idx.year):
        select = idx.year == year
        # Assign transitions to their destination date; the first row has no observed predecessor.
        transition = select[1:]
        year_rows.append({'year': int(year), 'observations': int(select.sum()), 'loaded_columns': cols,
                          'finite_fraction': float(finite[select].mean()),
                          'zero_breadth_dates': int((daily[select] == 0).sum()),
                          'daily_finite_p10_median_final': breadth(daily[select]),
                          'adjacent_pairs': int(adjacent[transition].sum()),
                          'changed_pairs': int(changed[transition].sum()),
                          'missing_to_finite': int(entries[transition].sum()),
                          'finite_to_missing': int(exits[transition].sum())})
    result = {
        'denominator': 'all loaded cells; no universe or industry membership verified',
        'value_quantiles_nearest': quantiles(a[finite]),
        'observed_domain': {'noninteger': int((a[finite] != np.floor(a[finite])).sum()),
                            'outside_zero_one': int(((a[finite] < 0) | (a[finite] > 1)).sum()),
                            'interpretation': 'descriptive only; no probability, score direction or invalid-domain claim'},
        'finite_fraction': float(finite.mean()), 'ever_finite_columns': int(finite.any(axis=0).sum()),
        'never_finite_columns': int((~finite.any(axis=0)).sum()),
        'columns_with_adjacent_pairs_but_no_change': int((adjacent.any(axis=0) & ~changed.any(axis=0)).sum()),
        'first_finite_date': str(idx[np.flatnonzero(daily)[0]].date()) if daily.any() else None,
        'last_finite_date': str(idx[np.flatnonzero(daily)[-1]].date()) if daily.any() else None,
        'zero_breadth_dates': int((daily == 0).sum()), 'zero_breadth_intervals': dated_runs(daily == 0, idx),
        'daily_finite_fraction_p10_median_final': [float(np.quantile(daily / cols, .1)), float(np.median(daily / cols)), float(daily[-1] / cols)],
        'finite_to_missing': int(exits.sum()), 'missing_to_finite': int(entries.sum()),
        'finite_run_observations': quantiles(finite_runs), 'constant_run_observations': quantiles(constant_runs),
        'missing_run_observations': quantiles(missing_runs), 'longest_missing_examples': longest_missing,
        'interior_missing_examples': interior_missing, 'final_age_left_censored_columns': age_left_censored,
        'final_state_age_observations': quantiles(last_age_rows), 'final_state_age_calendar_days': quantiles(last_age_days),
        'age_definition': 'since last observed change or finite-segment entry; reset at missing; not publication age; boundary censored',
        'within_finite_segment_change_gap_calendar_days': quantiles(within_segment_gaps),
        'symmetric_absolute_movement': quantiles(normalized),
        'sign_flips': int((adjacent & (np.sign(a[1:]) != np.sign(a[:-1])) & (a[1:] != 0) & (a[:-1] != 0)).sum()),
        'yearly': year_rows,
        'run_definition': 'consecutive loaded observations, not consecutive calendar days; edge runs censored; unchanged does not mean stale',
        'vector_structure': None,
    }
    if vector_lengths is not None:
        known = np.isfinite(vector_lengths[1:]) & np.isfinite(vector_lengths[:-1])
        length_changed = known & (vector_lengths[1:] != vector_lengths[:-1])
        result['vector_structure'] = {
            'adjacent_known_lengths': int(known.sum()), 'length_changed': int(length_changed.sum()),
            'aggregate_adjacent_pairs': int(adjacent.sum()),
            'aggregate_changes_with_length_change': int((changed & length_changed).sum()),
            'aggregate_changes_with_same_length': int((changed & known & ~length_changed).sum()),
            'same_aggregate_with_length_change': int((adjacent & ~changed & length_changed).sum()),
            'element_identity_verified': False,
            'interpretation': 'co-occurrence only; equal length is not equal element identity; no element pairing',
        }
    return result


def pair_diagnostics(n, d, index, kind):
    fn, fd = np.isfinite(n), np.isfinite(d)
    common = fn & fd
    bad = common & ((n < 0) | (d < 0) | (n > d)) if kind == 'subset' else np.zeros(n.shape, dtype=bool)
    eligible = common & ~bad & ((d > 0) if kind == 'subset' else (d != 0))
    ratio = np.full(n.shape, np.nan)
    if kind != 'co_observed':
        with np.errstate(over='ignore', invalid='ignore', divide='ignore'):
            np.divide(n, d, out=ratio, where=eligible)
    nr = fn[1:] & fn[:-1]
    dr = fd[1:] & fd[:-1]
    both_adjacent = nr & dr
    nc = n[1:] != n[:-1]
    dc = d[1:] != d[:-1]
    both_positive = common & (n > 0) & (d > 0)
    both_nonzero = common & (n != 0) & (d != 0)
    return {
        'numerator_only_finite': int((fn & ~fd).sum()), 'denominator_only_finite': int((fd & ~fn).sum()),
        'common_fraction_of_numerator_finite': float(common.sum() / fn.sum()) if fn.any() else None,
        'common_fraction_of_denominator_finite': float(common.sum() / fd.sum()) if fd.any() else None,
        'both_positive': int(both_positive.sum()), 'both_nonzero': int(both_nonzero.sum()),
        'both_positive_daily_p10_median_final': breadth(both_positive.sum(axis=1)),
        'both_nonzero_daily_p10_median_final': breadth(both_nonzero.sum(axis=1)),
        'negative_denominator': int((common & (d < 0)).sum()),
        'absolute_denominator_quantiles_nearest': quantiles(np.abs(d[common])),
        'ratio_eligible': int(eligible.sum()) if kind != 'co_observed' else None,
        'ratio_eligible_daily_p10_median_final': breadth(eligible.sum(axis=1)) if kind != 'co_observed' else None,
        'ratio_finite_daily_p10_median_final': breadth(np.isfinite(ratio).sum(axis=1)) if kind != 'co_observed' else None,
        'ratio_quantiles_nearest': quantiles(ratio) if kind != 'co_observed' else None,
        'adjacent_common': int(both_adjacent.sum()),
        'both_changed': int((both_adjacent & nc & dc).sum()),
        'only_numerator_changed': int((both_adjacent & nc & ~dc).sum()),
        'only_denominator_changed': int((both_adjacent & ~nc & dc).sum()),
        'neither_changed': int((both_adjacent & ~nc & ~dc).sum()),
        'joint_zero_breadth_intervals': dated_runs(common.sum(axis=1) == 0, index),
        'semantic_verification': {'same_fiscal_period': 'UNKNOWN', 'same_currency_and_units': 'UNKNOWN',
                                  'same_entity_perimeter': 'UNKNOWN', 'same_version': 'UNKNOWN',
                                  'element_identity': 'UNKNOWN', 'publication_and_pit': 'UNKNOWN'},
        'interpretation': 'synchronous numeric updates and common axes do not establish semantic pairing or timing order',
    }


# __EVIDENCE_RUNTIME__
# __V5_RUNTIME__

scope = CONFIG['requested_scope']
out = {'schema_version': 'labs-admission/v2', 'measurement_version': 'field-profile-enhanced/5.0', 'request_id': CONFIG.get('request_id'),
       'requested_scope': scope, 'observed_scope': None, 'period': None, 'shape': None,
       'mask_verified': False, 'mask_error': None, 'denominator': 'loaded panel; daily universe unverified',
       'fields': [], 'pair': None, 'errors': [], 'output_mode': 'screenshots_only',
       'not_established': ['daily universe membership', 'industry membership', 'publication/availability/PIT',
                           'fiscal period/currency/version alignment', 'VECTOR element identity',
                           'model direction/target/training vintage', 'FastExpr aggregate equivalence']}
pair_config = CONFIG.get('pair_check')
pair_ids = set() if pair_config is None else {pair_config['numerator'], pair_config['denominator']}
pair_arrays = {}
semantic_frames = {}
semantic_arrays = {}
semantic_ids = set(CONFIG.get('evidence_plan', {}).get('fields', {}))
aux_ids = {b['id'] for cfg in CONFIG.get('evidence_plan', {}).get('fields', {}).values()
           for b in cfg.get('bindings', {}).values() if 'id' in b}
member = {'status': 'NOT_RUN', 'pool': None, 'source': None}
semantic = None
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
            meta = metadata_check(brain, spec, scope, CONFIG)
            frame = paced_sdk_call(brain.get_data_frame, spec['id'], region=scope['region'], universe=scope['universe'],
                delay=scope['delay'], raw=False,
                dates=[('>=', CONFIG['requested_period']['start']), ('<=', CONFIG['requested_period']['end'])])
            if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.hasnans or not frame.shape[1]:
                raise ValueError("INVALID_AXES")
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
                member = evidence_member(brain, scope, first, CONFIG)
            if not frame.index.equals(first[0]) or not frame.columns.equals(first[1]): raise ValueError('FIELD_AXES_MISMATCH')
            measured, a = measure(frame, spec, pool)
            measured['metadata'] = meta
            measured['top_values'] = top_values(a)
            measured['trace'] = coverage_trace(a, pool if member['pool'] is None else member['pool'], frame.index)
            measured['trace_scope'] = 'PANEL' if member['pool'] is None else 'MEM'
            measured['example'] = value_neighborhood(a, frame.index, frame.columns)
            if spec['type'] == 'VECTOR':
                measured['element_values'] = element_values(frame)
            if member['pool'] is not None:
                measured['membership'] = member_stats(a, member['pool'])
            out['fields'].append(measured)
            if spec['id'] in pair_ids: pair_arrays[spec['id']] = a
            if spec['id'] in semantic_ids or spec['id'] in pair_ids: semantic_arrays[spec['id']] = a
            if spec['id'] in aux_ids or (spec['id'] in semantic_ids and spec['type'] == 'VECTOR'):
                semantic_frames[spec['id']] = frame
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
                       'common_daily_p10_median_final': breadth(common.sum(axis=1)), 'relation_violations': int(bad.sum()) if pair_config['kind'] == 'subset' else None,
                       'zero_denominator': int((common & (d == 0)).sum()),
                       'ratio_finite': int(np.isfinite(ratio).sum()) if pair_config['kind'] != 'co_observed' else None,
                       'ratio_min_median_max': q(ratio[eligible]) if pair_config['kind'] != 'co_observed' else None,
                       'ratio_overflow': int((eligible & ~np.isfinite(ratio)).sum()) if pair_config['kind'] != 'co_observed' else None,
                       'element_pairing_verified': False,
                       'diagnostics': pair_diagnostics(n, d, first[0], pair_config['kind'])}
        out['pair']['example'] = pair_neighborhood(n, d, first[0], first[1])
        if member['pool'] is not None:
            mp = member['pool']
            out['pair']['member_common_daily'] = breadth((common & mp).sum(axis=1))
    if first is not None and not out['errors']:
        semantic = semantic_evidence(brain, CONFIG, first, semantic_frames, semantic_arrays)
        out['semantic_evidence'] = semantic
except Exception as exc:
    out['errors'].append({'field': None, 'error': type(exc).__name__, 'detail': error_detail(exc)})


def cell(v):
    if v is None: return 'NA'
    if isinstance(v, (list, tuple)): return '/'.join(cell(x) for x in v)
    if isinstance(v, str): return v
    if not np.isfinite(v): return 'NA'
    return str(v) if isinstance(v, (int, np.integer)) else format(float(v), '.4g')


lines = ['PROFILE enhanced/5.0 compact ' + CONFIG['dataset_id'] + ' ' + scope['region'] + '/' + scope['universe'] + '/D' + str(scope['delay']),
         'Period/shape ' + str(out['period']) + ' ' + str(out['shape']) + ' | main=loaded panel; MEM rows separate; raw=False']


def dq(m, name, keys):
    return [m['diagnostics'][name][key] for key in keys]


def short_dates(m):
    d = m['diagnostics']
    return '/'.join(str(d[k]).replace('-', '') if d[k] else 'NA'
                    for k in ('first_finite_date', 'last_finite_date'))


metrics = [
    ('Metadata scope/type', lambda m: m['metadata']['status']),
    ('Finite/missing', lambda m: [m['finite'], m['missing']]),
    ('Zero/negative/Inf', lambda m: [m['zero'], m['negative'], m['inf']]),
    ('SDK marker/unknown', lambda m: [m['representation']['sdk_marker_elements'], sum(x == 'unresolved' for x in m['representation']['sdk_markers'].values())]),
    ('Value min/md/max', lambda m: m['value_min_median_max']),
    ('Value p01/p99', lambda m: dq(m, 'value_quantiles_nearest', ('p01', 'p99'))),
    ('Daily fin p10/md/end', lambda m: m['daily_finite_p10_median_final']),
    ('Daily nz p10/md/end', lambda m: m['daily_nonzero_p10_median_final']),
    ('Daily chg p10/md/end', lambda m: m['daily_change_p10_median_final']),
    ('Missing->fin breadth', lambda m: m['daily_missing_to_finite_p10_median_final']),
    ('Zero->nonzero breadth', lambda m: m['daily_zero_to_nonzero_p10_median_final']),
    ('Adjacent/changed', lambda m: [m['adjacent_pairs'], m['changed_pairs']]),
    ('Gap allMd/segMd/max d', lambda m: [m['change_gap_calendar_days_min_median_max'][1]] + dq(m, 'within_finite_segment_change_gap_calendar_days', ('p50', 'max'))),
    ('Const md/max;miss max', lambda m: dq(m, 'constant_run_observations', ('p50', 'max')) + dq(m, 'missing_run_observations', ('max',))),
    ('Age md/max d;censor', lambda m: dq(m, 'final_state_age_calendar_days', ('p50', 'max')) + [m['diagnostics']['final_age_left_censored_columns']]),
    ('Cols ever/never/static', lambda m: [m['diagnostics'][k] for k in ('ever_finite_columns', 'never_finite_columns', 'columns_with_adjacent_pairs_but_no_change')]),
    ('ZeroDays/finite exits', lambda m: [m['diagnostics']['zero_breadth_dates'], m['diagnostics']['finite_to_missing']]),
    ('Finite first/last', short_dates),
    ('Move md/p95;signflip', lambda m: dq(m, 'symmetric_absolute_movement', ('p50', 'p95')) + [m['diagnostics']['sign_flips']]),
    ('Top3 sample value:%', lambda m: 'no repeats in sample' if m['top_values']['n'] > 20 and m['top_values']['unique'] == m['top_values']['n'] else ' '.join(cell(v) + ':' + format(p, '.3g') for v, p in m['top_values']['top'])),
    ('Sample n/unique', lambda m: [m['top_values']['n'], m['top_values']['unique']]),
    ('Trace finite/zero', lambda m: m['trace_scope'][0] + ' ' + m['trace']['finite'] + '/' + m['trace']['zero']),
    ('Trace NaN;low fin%', lambda m: m['trace']['nan'] + ';' + cell(m['trace']['low_percent'])),
    ('Low finite date', lambda m: m['trace']['low_date']),
]


profile_tables = []


def append_table(label, fn, columns):
    profile_tables[-1]['rows'].append((label, [cell(fn(m)) for m in columns]))


for start in range(0, len(CONFIG['fields']), 5):
    if start:
        lines.append('-------')
    for i, spec in enumerate(CONFIG['fields'][start:start + 5], start + 1):
        lines.extend(textwrap.wrap(str(i) + ' ' + spec['id'] + ' ' + spec['type'] + (('/' + spec['aggregate']) if spec.get('aggregate') else ''), 176))
    columns = out['fields'][start:start + 5]
    if not columns: continue
    lines.append('__PROFILE_TABLE_' + str(len(profile_tables)))
    profile_tables.append({'headers': ['#' + str(start + i + 1) for i in range(len(columns))], 'rows': []})
    for label, fn in metrics:
        append_table(label, fn, columns)
    if member['pool'] is not None:
        append_table('MEM fin% p10/md/end', lambda m: [100 * m['membership']['coverage'] if m['membership']['coverage'] is not None else None] + m['membership']['daily_finite'], columns)
        append_table('MEM chg p10/md/end', lambda m: m['membership']['daily_changed'], columns)
        append_table('MEM zero%/NaN%', lambda m: [m['trace']['zero_percent'], m['trace']['nan_percent']], columns)
    years = sorted({y['year'] for m in columns for y in m['diagnostics']['yearly']})
    for pos in range(0, len(years), 4):
        group_years = years[pos:pos + 4]
        append_table('Year fin% ' + '/'.join(str(y)[-2:] for y in group_years),
                     lambda m: [next((100 * y['finite_fraction'] for y in m['diagnostics']['yearly'] if y['year'] == year), None) for year in group_years], columns)
    if any(m['type'] == 'VECTOR' for m in columns):
        vector_metrics = [
            ('Vec None/NaN/empty', lambda m: [m['representation'][k] for k in ('none', 'scalar_nan', 'empty')]),
            ('Vec length min/md/max', lambda m: m['length_min_median_max']),
            ('Vec all0/allNaN/part', lambda m: [m['representation'][k] for k in ('all_zero_arrays', 'all_nan_arrays', 'partial_arrays')]),
            ('Elem finite/NaN/Inf', lambda m: [m['representation'][k] for k in ('finite_elements', 'nan_elements', 'inf_elements')]),
            ('Elem 0/neg/nonbinary', lambda m: [m['representation'][k] for k in ('zero_elements', 'negative_elements', 'nonbinary_elements')]),
            ('Vec arrays/lenCh/coCh', lambda m: [m['representation']['arrays']] + [m['diagnostics']['vector_structure'][k] for k in ('length_changed', 'aggregate_changes_with_length_change')]),
            ('Vec sameLenCh/sameAgg', lambda m: [m['diagnostics']['vector_structure'][k] for k in ('aggregate_changes_with_same_length', 'same_aggregate_with_length_change')]),
        ]
        for label, fn in vector_metrics:
            append_table(label, lambda m, fn=fn: fn(m) if m['type'] == 'VECTOR' else None, columns)
    if any(m['representation']['invalid'] or m['representation']['scalar'] or m['representation'].get('aggregate_nonfinite', 0) for m in columns):
        append_table('Bad/scalar/aggOverflow', lambda m: [m['representation']['invalid'], m['representation']['scalar'], m['representation'].get('aggregate_nonfinite', 0)], columns)
    append_table('Numeric flags', lambda m: ','.join(m['fatal_codes']) or 'NONE', columns)
    for number, m in enumerate(columns, start + 1):
        if m['metadata'].get('source'):
            lines.append('META #' + str(number) + ' ' + m['metadata']['observed_at'] + ' ' + m['metadata']['source'])
        if m['type'] == 'VECTOR':
            sample = m['element_values']
            lines.append('ELEMENT #' + str(number) + ' sample cells/n/unique=' + cell([sample['cells_sampled'], sample['n'], sample['unique']]) +
                         ' top3 value:%=' + ' '.join(cell(v) + ':' + format(p, '.3g') for v, p in sample['top']))
            lines.append('AGG #' + str(number) + ' main=STRICT; SDK comparison=NOT_MEASURED (advanced sdk_comparison only)')
        ex = m['example']
        if ex:
            lines.append('VALUES #' + str(number) + ' ' + ex['reason'] + ' ' + ex['instrument'] + ': ' + ' -> '.join(date + '=' + cell(value) for date, value in ex['points']))
    # Only date-localize a complete panel outage or a >=20-observation interior gap.
    # The threshold controls display length, never admission or statistical significance.
    notices = {}
    for number, m in enumerate(columns, start + 1):
        diag = m['diagnostics']
        spans = diag['zero_breadth_intervals']['top']
        if spans:
            span = spans[0]
            note = 'ALL-MISSING ' + span['start'] + '..' + span['end'] + ' obs=' + str(span['observations']) + ' spans=' + str(diag['zero_breadth_intervals']['count'])
        elif diag['interior_missing_examples'] and diag['interior_missing_examples'][0]['observations'] >= 20:
            span = diag['interior_missing_examples'][0]
            note = 'INTERIOR GAP col=' + str(span['column']) + ' ' + span['start'] + '..' + span['end'] + ' obs=' + str(span['observations'])
        else:
            continue
        notices.setdefault(note, []).append(number)
    for note, numbers in notices.items():
        lines.append('NOTE fields ' + ','.join(map(str, numbers)) + ': ' + note)

if out['pair']:
    p, pdg = out['pair'], out['pair']['diagnostics']
    ids = [f['id'] for f in CONFIG['fields']]
    lines.append('PAIR ' + p['kind'] + ' #' + str(ids.index(p['numerator']) + 1) + '/#' + str(ids.index(p['denominator']) + 1) +
                 ' common/nOnly/dOnly/positive/nonzero=' + cell([p['common'], pdg['numerator_only_finite'], pdg['denominator_only_finite'], pdg['both_positive'], pdg['both_nonzero']]))
    lines.append('PAIR daily p10/md/end: common=' + cell(p['common_daily_p10_median_final']) + ' positive=' + cell(pdg['both_positive_daily_p10_median_final']) + ' nonzero=' + cell(pdg['both_nonzero_daily_p10_median_final']))
    lines.append('PAIR adj/bothCh/nOnlyCh/dOnlyCh/neither=' + cell([pdg[k] for k in ('adjacent_common', 'both_changed', 'only_numerator_changed', 'only_denominator_changed', 'neither_changed')]))
    if 'member_common_daily' in p:
        lines.append('PAIR member common p10/md/end=' + cell(p['member_common_daily']))
    if p.get('example'):
        ex = p['example']
        lines.append('PAIR VALUES ' + ex['reason'] + ' ' + ex['instrument'] + ': ' + ' -> '.join(date + '=' + cell([n, d]) for date, n, d in ex['points']))
    if p['kind'] != 'co_observed':
        lines.append('PAIR den0/denNeg/relationBad=' + cell([p['zero_denominator'], pdg['negative_denominator'], p['relation_violations']]) +
                     ' ratio eligible/finite/overflow=' + cell([pdg['ratio_eligible'], p['ratio_finite'], p['ratio_overflow']]))
        lines.append('PAIR ratio finDaily=' + cell(pdg['ratio_finite_daily_p10_median_final']) + ' p01/md/p99=' + cell([pdg['ratio_quantiles_nearest'][k] for k in ('p01', 'p50', 'p99')]) +
                     ' absDen min/p01=' + cell([pdg['absolute_denominator_quantiles_nearest'][k] for k in ('min', 'p01')]))
    if pdg['joint_zero_breadth_intervals']['top']:
        span = pdg['joint_zero_breadth_intervals']['top'][0]
        lines.append('PAIR ALL-MISSING ' + span['start'] + '..' + span['end'] + ' obs=' + str(span['observations']))

lines.append('Units: runs=observations; gap/age=d(calendar). Age resets at missing; censor=count at left boundary. Move=|x-y|/(|x|+|y|).')
lines.append('Trace P=panel/M=members: <=12 equal observation blocks; 0=[0,10%)..9=[90,100%], .=no denominator. Top3: <=100k spaced finite values.')
if any(s['type'] == 'VECTOR' for s in CONFIG['fields']):
    lines.append('Elements: <=2048 spaced cells, <=48 spaced elements/cell; sample only. Strict aggregation only; official SDK comparison is optional advanced evidence.')
lines.append('CORE EVIDENCE (main table=loaded panel; MEM rows=SDK binary members; counts are diagnostic, not admission gates)')
lines.append('MEM ' + member['status'] + (' field=' + member['field'] + '/D' + str(member['delay']) if 'field' in member else ''))
if member['pool'] is not None:
    lines.append('MEM daily min/md/max=' + cell(member['daily']) + ' entries/exits=' + cell([member['entries'], member['exits']]) + '; simulation-universe equivalence=UNVERIFIED')
if member['source']:
    lines.append('MEM source=' + member['source'])
if semantic:
    gaps = {}
    for number, spec in enumerate(CONFIG['fields'], 1):
        item = semantic['fields'][spec['id']]
        for binding in item['bindings']: lines.append('BIND #' + str(number) + ' ' + binding)
        for role, stats in item['clock'].items():
            lines.append('CLOCK #' + str(number) + ' ' + role + ' valid/missing/bad/onValue/futureDay=' + cell([stats.get(k) for k in ('valid', 'missing', 'invalid', 'on_value', 'future_day')]) +
                         (' chgLag min/md/max=' + cell(stats['change_lag_days']) + ' chgClockSame=' + cell(stats['value_changed_clock_same']) if 'change_lag_days' in stats else ''))
            if 'example' in stats: lines.append('EXAMPLE #' + str(number) + ' ' + role + ': ' + stats['example'])
        for name in ('available_before_publication', 'publication_before_period_end', 'period_reversed', 'period_days', 'same_report_period_value_changes'):
            if name in item: lines.append('RECORD #' + str(number) + ' ' + name + '=' + cell(item[name]))
        if item['vector']:
            v = item['vector']
            lines.append('IDENTITY #' + str(number) + ' valid/bad/lenMismatch/duplicate/missingID=' + cell([v[k] for k in ('valid_cells', 'missing_or_bad', 'length_mismatch', 'duplicate_id_cells', 'missing_id_cells')]))
            lines.append('IDENTITY #' + str(number) + ' adjacent/reorder/added/removed/sameLenReplace/shared/sharedChg=' + cell([v[k] for k in ('adjacent', 'reorder', 'added', 'removed', 'same_length_replaced', 'shared_ids', 'shared_value_changes')]))
        for policy in item['policies']: lines.append('SOURCE #' + str(number) + ' ' + policy)
        gaps.setdefault(','.join(item['missing']), []).append(number)
    if semantic['pair']:
        sp = semantic['pair']
        lines.append('PAIR KEYS same/different/missing: ' + '; '.join(role + '=' + cell([stats[k] for k in ('same', 'different', 'missing')]) for role, stats in sp['roles'].items()))
        lines.append('PAIR KEYS fullyMatched=' + cell(sp['fully_key_matched']) + ' untested=' + ','.join(sp['missing_roles']) + ' namespaceUnverified=' + ','.join(sp['namespace_unverified']))
        for role, stats in sp['roles'].items():
            if 'example' in stats: lines.append('PAIR EXAMPLE ' + role + ': ' + stats['example'])
        if 'vector_status' in sp:
            lines.append('PAIR VECTOR ' + sp['vector_status'])
        if 'vector_identity' in sp:
            vp = sp['vector_identity']
            lines.append('PAIR VECTOR valid/bad/shared/leftOnly/rightOnly/reorder/finite/den0=' + cell([vp[k] for k in ('valid_cells', 'unusable_cells', 'shared_ids', 'left_only', 'right_only', 'same_ids_different_order', 'shared_finite_pairs', 'shared_zero_denominator')]))
    for gap, numbers in gaps.items(): lines.append('NEED #' + ','.join(map(str, numbers)) + ': ' + gap)
    for source, ref in semantic['sources'].items(): lines.append(ref + ' ' + source)
    for fid, error in semantic['failures'].items(): lines.append('AUX ERROR ' + fid + ' ' + error)
lines.append('PIT=NOT_CERTIFIED: no historical as-of vintages. Clock dates use UTC; index timezone/intraday cutoff unverified.')
lines.append('Documented bindings/policies are source claims; same keys do not prove historical vintages. Screenshots only; no result file.')
out['membership_evidence'] = {k: v for k, v in member.items() if k != 'pool'}
for error in out['errors']:
    lines.extend(textwrap.wrap('ERROR ' + str(error['field']) + ' ' + error['error'] + ' ' + error['detail'], 176))
# Coalesce identical evidence rows across fields, preserving every source and count.
grouped, compact = {}, []
for line in lines:
    match = re.fullmatch(r'(BIND|CLOCK|RECORD|IDENTITY|SOURCE|EXAMPLE|META|ELEMENT|AGG|VALUES) #(\d+) (.*)', line)
    if match:
        key = (match[1], match[3])
        if key in grouped:
            grouped[key][1].append(match[2])
        else:
            grouped[key] = [len(compact), [match[2]]]
            compact.append(line)
    else:
        compact.append(line)
for (label, value), (position, numbers) in grouped.items():
    compact[position] = label + ' #' + ','.join(numbers) + ' ' + value
lines = compact
out['screen_lines'] = profile_text(lines, profile_tables)
out['screen_html'] = profile_html(lines, profile_tables)
out['screen_tables'] = profile_tables
display_profile(lines, profile_tables)
print('测量失败' if out['errors'] else '执行完成', flush=True)
