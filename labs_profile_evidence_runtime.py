"""Embedded verbatim in the self-contained cell; uses its np/pd/Brain helpers.

No filesystem access, export, retries, guessed field IDs, or simulation calls.
"""


def evidence_member(brain, scope, first, config):
    binding = config.get('evidence_plan', {}).get('membership')
    if binding is None and (scope['region'], scope['universe']) == ('EUR', 'TOP2500'):
        binding = {'id': 'top2500', 'delay': 0, 'source': 'labs_20261003T142140+0800_news52_e4939ee7/report.md'}
    result = {'status': 'NO_SUPPORTED_ROUTE', 'source': None, 'pool': None}
    if binding is None:
        return result
    result.update(source=binding['source'], field=binding['id'], delay=binding['delay'])
    try:
        mask = paced_sdk_call(brain.get_data_frame, binding['id'], region=scope['region'], universe=scope['universe'],
            delay=binding['delay'], raw=False,
            dates=[('>=', config['requested_period']['start']), ('<=', config['requested_period']['end'])])
        if not mask.index.equals(first[0]) or not mask.columns.equals(first[1]):
            raise ValueError('MASK_AXES')
        values = mask.to_numpy(dtype=float)
        if not np.isfinite(values).all() or not np.isin(values, [0, 1]).all():
            raise ValueError('MASK_DOMAIN')
        pool = values == 1
        result.update(status='BINARY_ALIGNED', pool=pool, daily=q(pool.sum(axis=1)),
                      cells=int(pool.sum()), entries=int((pool[1:] & ~pool[:-1]).sum()),
                      exits=int((pool[:-1] & ~pool[1:]).sum()), simulation_equivalence='UNVERIFIED')
    except Exception as exc:
        result['status'] = error_detail(exc)
        if result['status'] in {'HTTP_401', 'HTTP_403', 'HTTP_429', 'HTTP_500', 'HTTP_502', 'HTTP_503', 'HTTP_504'}:
            raise  # Do not continue downloading under an auth/rate-limit/server failure.
    return result


def member_stats(a, pool):
    finite = np.isfinite(a) & pool
    changes = finite[1:] & finite[:-1] & (a[1:] != a[:-1])
    return {'finite': int(finite.sum()), 'coverage': float(finite.sum() / pool.sum()) if pool.any() else None,
            'daily_finite': breadth(finite.sum(axis=1)),
            'daily_changed': breadth(np.vstack([np.zeros((1, a.shape[1]), bool), changes]).sum(axis=1))}


def evidence_dates(frame, binding):
    """Decode explicit encodings; NaT and malformed values remain missing, never filled."""
    raw = frame.to_numpy()
    flat = raw.ravel()
    values = np.full(flat.size, np.nan)
    missing = pd.isna(flat)
    # Numeric SDK sentinels are removed using each original column dtype.
    for col in range(frame.shape[1]):
        arr = frame.iloc[:, col].to_numpy()
        if arr.dtype.kind in 'iuf':
            c = {'sdk_marker_elements': 0, 'sdk_markers': {}}
            missing.reshape(raw.shape)[:, col] |= marker_mask(arr, c)
    encoding = binding['encoding']
    candidates = np.flatnonzero(~missing)
    if encoding == 'yyyymmdd':
        strings = []
        for pos in candidates:
            val = flat[pos]
            if isinstance(val, (int, float, np.number)) and np.isfinite(val) and float(val).is_integer():
                val = str(int(val))
            strings.append(val if isinstance(val, str) and re.fullmatch(r'[0-9]{8}', val) else '')
        parsed = pd.to_datetime(strings, format='%Y%m%d', errors='coerce', utc=True)
    elif encoding in {'unix_s', 'unix_ms'}:
        numeric_values = pd.to_numeric(pd.Series(flat[candidates]), errors='coerce')
        parsed = pd.to_datetime(numeric_values, unit='s' if encoding == 'unix_s' else 'ms', errors='coerce', utc=True)
    else:
        # Parse individually so mixed offsets are explicit; no machine-local timezone inference.
        parsed = []
        for pos in candidates:
            try:
                if not isinstance(flat[pos], str):
                    raise ValueError('ISO timestamps must be strings')
                ts = pd.Timestamp(flat[pos])
                if ts.tzinfo is None:
                    ts = ts.tz_localize(binding['timezone'], ambiguous='raise', nonexistent='raise')
                parsed.append(ts.tz_convert('UTC'))
            except Exception:
                parsed.append(pd.NaT)
        parsed = pd.DatetimeIndex(parsed)
    parsed = pd.DatetimeIndex(parsed)
    valid = ~parsed.isna()
    # Use timestamps' integer nanoseconds explicitly, independent of pandas inferred resolution.
    values[candidates[valid]] = np.array([ts.value / 86400e9 for ts in parsed[valid]])
    return values.reshape(raw.shape), {'valid': int(valid.sum()), 'missing': int(missing.sum()),
                                       'invalid': int(len(candidates) - valid.sum())}


def identity_token(value):
    if value is None or not pd.api.types.is_scalar(value) or pd.isna(value):
        return None
    if isinstance(value, (float, np.floating)):
        if not np.isfinite(value) or abs(value) > 2**53:
            return None  # Do not invent an identity after floating-point precision loss.
    if isinstance(value, (str, np.str_)):
        return ('str', str(value)) if str(value).strip() else None
    if isinstance(value, (int, np.integer)):
        return ('number', int(value))
    if isinstance(value, (float, np.floating)):
        return ('number', float(value))
    return None


def evidence_labels(frame):
    raw = frame.to_numpy()
    tokens = np.empty(raw.shape, dtype=object)
    for j in range(raw.shape[1]):
        arr = frame.iloc[:, j].to_numpy()
        c = {'sdk_marker_elements': 0, 'sdk_markers': {}}
        markers = marker_mask(arr, c) if arr.dtype.kind in 'iuf' else np.zeros(len(arr), bool)
        for i, val in enumerate(arr):
            tokens[i, j] = None if markers[i] else identity_token(val)
    return tokens


def vector_identity(values, identities):
    result = dict(valid_cells=0, missing_or_bad=0, length_mismatch=0, duplicate_id_cells=0,
                  missing_id_cells=0, adjacent=0, reorder=0, added=0, removed=0,
                  same_length_replaced=0, shared_ids=0, shared_value_changes=0)
    for j in range(values.shape[1]):
        previous = None
        for i in range(values.shape[0]):
            try:
                v, ids = np.asarray(values.iat[i, j]), np.asarray(identities.iat[i, j])
                if v.ndim != 1 or ids.ndim != 1 or len(v) == 0:
                    raise ValueError('missing/empty vector')
                if len(v) != len(ids):
                    result['length_mismatch'] += 1; previous = None; continue
                c = {'sdk_marker_elements': 0, 'sdk_markers': {}}
                markers = marker_mask(ids, c) if ids.dtype.kind in 'iuf' else np.zeros(len(ids), bool)
                keys = [None if markers[k] else identity_token(x) for k, x in enumerate(ids)]
                if any(key is None for key in keys):
                    result['missing_id_cells'] += 1; previous = None; continue
                if len(set(keys)) != len(keys):
                    result['duplicate_id_cells'] += 1; previous = None; continue
                numeric_values = np.asarray(v, dtype=float)
                vc = {'sdk_marker_elements': 0, 'sdk_markers': {}}
                value_markers = marker_mask(v, vc) if v.dtype.kind in 'iuf' else np.zeros(len(v), bool)
                current = {k: (float(x) if np.isfinite(x) and not value_markers[p] else None)
                           for p, (k, x) in enumerate(zip(keys, numeric_values))}
                result['valid_cells'] += 1
                if previous is not None:
                    old_keys, old = previous
                    now_set, old_set = set(keys), set(old_keys)
                    result['adjacent'] += 1
                    result['added'] += len(now_set - old_set); result['removed'] += len(old_set - now_set)
                    result['reorder'] += int(now_set == old_set and keys != old_keys)
                    result['same_length_replaced'] += int(len(keys) == len(old_keys) and now_set != old_set)
                    for key in now_set & old_set:
                        if current[key] is not None and old[key] is not None:
                            result['shared_ids'] += 1
                            result['shared_value_changes'] += int(current[key] != old[key])
                previous = (keys, current)
            except (ValueError, TypeError, OverflowError):
                result['missing_or_bad'] += 1
                previous = None
    return result


def vector_pair_identity(left_values, left_ids, right_values, right_ids):
    """Join two source-backed vector mappings by ID, never by array position."""
    def record(values, ids):
        values, ids = np.asarray(values), np.asarray(ids)
        if values.ndim != 1 or ids.ndim != 1 or not len(ids) or len(values) != len(ids): return None
        counts = {'sdk_marker_elements': 0, 'sdk_markers': {}}
        missing = marker_mask(ids, counts) if ids.dtype.kind in 'iuf' else np.zeros(len(ids), bool)
        keys = [None if missing[k] else identity_token(x) for k, x in enumerate(ids)]
        if any(k is None for k in keys) or len(set(keys)) != len(keys): return None
        vm = marker_mask(values, counts) if values.dtype.kind in 'iuf' else np.zeros(len(values), bool)
        numbers = np.asarray(values, dtype=float)
        return keys, {k: (float(v) if np.isfinite(v) and not vm[p] else None) for p, (k, v) in enumerate(zip(keys, numbers))}
    result = dict(valid_cells=0, unusable_cells=0, shared_ids=0, left_only=0, right_only=0,
                  same_ids_different_order=0, shared_finite_pairs=0, shared_zero_denominator=0)
    lv, li, rv, ri = (frame.to_numpy(copy=False) for frame in (left_values, left_ids, right_values, right_ids))
    for pos in range(left_values.size):
        try:
            l = record(lv.flat[pos], li.flat[pos])
            r = record(rv.flat[pos], ri.flat[pos])
            if l is None or r is None:
                result['unusable_cells'] += 1; continue
            lk, lm = l; rk, rm = r; common = set(lk) & set(rk)
            result['valid_cells'] += 1
            result['shared_ids'] += len(common)
            result['left_only'] += len(set(lk) - set(rk)); result['right_only'] += len(set(rk) - set(lk))
            result['same_ids_different_order'] += int(set(lk) == set(rk) and lk != rk)
            for key in common:
                if lm[key] is not None and rm[key] is not None:
                    result['shared_finite_pairs'] += 1
                    result['shared_zero_denominator'] += int(rm[key] == 0)
        except (ValueError, TypeError, OverflowError):
            result['unusable_cells'] += 1
    return result


def compare_labels(left, right, support):
    if left.dtype.kind in 'fiu' and right.dtype.kind in 'fiu':
        known = support & np.isfinite(left) & np.isfinite(right)
        same = known & (left == right)
        return {'same': int(same.sum()), 'different': int((known & ~same).sum()),
                'missing': int((support & ~known).sum())}, same
    known = np.zeros(support.shape, bool); same = np.zeros(support.shape, bool)
    for i in np.flatnonzero(support):
        a, b = left.flat[i], right.flat[i]
        if a is not None and b is not None:
            known.flat[i] = True; same.flat[i] = a == b
    return {'same': int((known & same).sum()), 'different': int((known & ~same).sum()),
            'missing': int((support & ~known).sum())}, known & same


def semantic_evidence(brain, config, first, frames, arrays):
    plan = config.get('evidence_plan', {})
    pair_ids = set() if not config.get('pair_check') else {config['pair_check']['numerator'], config['pair_check']['denominator']}
    cache = dict(frames); failures = {}; halted = False
    details = {}; decoded = {}; sources = {}
    def source_ref(text):
        if text not in sources: sources[text] = 'S' + str(len(sources) + 1)
        return sources[text]
    def load(binding):
        nonlocal halted
        fid = binding['id']
        if fid in cache: return cache[fid]
        if fid in failures or halted: return None
        try:
            f = paced_sdk_call(brain.get_data_frame, fid, region=config['requested_scope']['region'],
                universe=config['requested_scope']['universe'], delay=config['requested_scope']['delay'], raw=False,
                dates=[('>=', config['requested_period']['start']), ('<=', config['requested_period']['end'])])
            if not f.index.equals(first[0]) or not f.columns.equals(first[1]): raise ValueError('FIELD_AXES_MISMATCH')
            cache[fid] = f
            return f
        except Exception as exc:
            failures[fid] = error_detail(exc)
            halted = failures[fid] in {'HTTP_401', 'HTTP_403', 'HTTP_429', 'HTTP_500', 'HTTP_502', 'HTTP_503', 'HTTP_504'}
            return None
    for spec in config['fields']:
        fid = spec['id']; cfg = plan.get('fields', {}).get(fid, {})
        bindings = cfg.get('bindings', {}); role_data = {}; clocks = {}; labels = {}
        item = {'bindings': [], 'clock': {}, 'vector': None, 'policies': [], 'missing': []}
        for policy in ('pit_policy', 'revision_policy'):
            p = cfg.get(policy)
            if p: item['policies'].append(policy + '=SOURCE_CLAIM(' + p['source_kind'] + ',' + source_ref(p['source']) + '):' + p['value'])
        for role, binding in bindings.items():
            ref = source_ref(binding['source_kind'] + ': ' + binding['source'])
            item['bindings'].append(role + '=' + binding.get('id', repr(binding.get('value'))) + '@' + ref)
            if 'value' in binding:
                lab = np.empty((len(first[0]), len(first[1])), object)
                lab.fill(identity_token(binding['value'])); labels[role] = lab
                continue
            f = load(binding)
            if f is None:
                item['missing'].append(role + ':' + failures.get(binding['id'], 'NOT_RUN_AFTER_SERVICE_ERROR'))
                continue
            if role in {'publication_time', 'available_time', 'period_start', 'period_end'}:
                try:
                    days, stats = evidence_dates(f, binding)
                except Exception:
                    item['missing'].append(role + ':DATE_DECODE_FAILED')
                    continue
                clocks[role] = days; item['clock'][role] = stats
                labels[role] = days
            elif role == 'vector_id':
                item['bindings'].append('slot-correspondence@' + source_ref(binding['alignment_source']))
                if fid in frames:
                    item['vector'] = vector_identity(frames[fid], f)
            else:
                labels[role] = evidence_labels(f)
        a = arrays.get(fid)
        if a is not None:
            finite = np.isfinite(a)
            obs_day = first[0].to_numpy(dtype='datetime64[D]').astype('int64')[:, None]
            changes = finite[1:] & finite[:-1] & (a[1:] != a[:-1])
            for role, days in clocks.items():
                known = np.isfinite(days) & finite
                # Only a future calendar date is flagged: daily index provides no intraday cutoff.
                item['clock'][role].update(on_value=int(known.sum()),
                    future_day=int((known & (np.floor(days) > obs_day)).sum()))
                future = np.argwhere(known & (np.floor(days) > obs_day))
                if len(future):
                    i, j = future[0]
                    item['clock'][role]['example'] = str(first[0][i].date()) + '/' + str(first[1][j]) + ' storedUTC=' + str(pd.Timestamp(days[i, j], unit='D', tz='UTC'))
                if role in {'publication_time', 'available_time'}:
                    observed_changes = changes & np.isfinite(days[1:])
                    item['clock'][role]['change_lag_days'] = q((obs_day[1:] - np.floor(days[1:]))[observed_changes])
                    item['clock'][role]['value_changed_clock_same'] = int((changes & np.isfinite(days[1:]) & np.isfinite(days[:-1]) & (days[1:] == days[:-1])).sum())
            if 'publication_time' in clocks and 'available_time' in clocks:
                p, av = clocks['publication_time'], clocks['available_time']
                both = finite & np.isfinite(p) & np.isfinite(av)
                item['available_before_publication'] = int((both & (av < p)).sum())
            if 'period_start' in clocks and 'period_end' in clocks:
                s, e = clocks['period_start'], clocks['period_end']; both = finite & np.isfinite(s) & np.isfinite(e)
                item['period_reversed'] = int((both & (s > e)).sum())
                item['period_days'] = q((e - s + 1)[both])
            if 'period_end' in clocks and 'publication_time' in clocks:
                e, p = clocks['period_end'], clocks['publication_time']; both = finite & np.isfinite(e) & np.isfinite(p)
                item['publication_before_period_end'] = int((both & (p < e)).sum())
            if 'report_id' in labels and 'period_end' in labels:
                same_report = compare_labels(labels['report_id'][1:], labels['report_id'][:-1], changes)[1]
                same_period = compare_labels(labels['period_end'][1:], labels['period_end'][:-1], changes)[1]
                item['same_report_period_value_changes'] = int((same_report & same_period).sum())
        required = {'publication_time', 'available_time', 'unit', 'entity_id'}
        if cfg.get('kind') == 'financial': required |= {'period_start', 'period_end', 'period_type', 'report_id', 'revision_id', 'currency'}
        if spec['type'] == 'VECTOR': required.add('vector_id')
        item['missing'] += sorted(required - set(bindings))
        if 'pit_policy' not in cfg: item['missing'].append('pit_policy/source')
        if 'revision_policy' not in cfg: item['missing'].append('revision_policy/source')
        item['missing'].append('historical_asof_vintages:NOT_TESTED')
        if cfg.get('kind', 'generic') == 'generic': item['missing'].append('field_kind/applicability:UNCLASSIFIED')
        details[fid] = item
        if fid in pair_ids: decoded[fid] = labels
    pair_result = None; pair = config.get('pair_check')
    if pair and pair['numerator'] in arrays and pair['denominator'] in arrays:
        n, d = pair['numerator'], pair['denominator']; support = np.isfinite(arrays[n]) & np.isfinite(arrays[d])
        pair_result = {'roles': {}, 'missing_roles': [], 'namespace_unverified': [], 'fully_key_matched': None}
        full = support.copy()
        for role in ('period_start', 'period_end', 'period_type', 'currency', 'unit', 'entity_id', 'report_id', 'revision_id'):
            if role not in decoded.get(n, {}) or role not in decoded.get(d, {}):
                pair_result['missing_roles'].append(role); continue
            stats, match = compare_labels(decoded[n][role], decoded[d][role], support)
            pair_result['roles'][role] = stats; full &= match
            # First mismatch only, not a selected-return example or a full raw dump.
            if stats['different']:
                left, right = decoded[n][role], decoded[d][role]
                for pos in np.flatnonzero(support & ~match):
                    x, y = left.flat[pos], right.flat[pos]
                    if x is None or y is None: continue
                    if isinstance(x, (float, np.floating)) and not np.isfinite(x): continue
                    if isinstance(y, (float, np.floating)) and not np.isfinite(y): continue
                    i, j = np.unravel_index(pos, support.shape)
                    if role in {'period_start', 'period_end'}:
                        x, y = str(pd.Timestamp(x, unit='D').date()), str(pd.Timestamp(y, unit='D').date())
                    stats['example'] = str(first[0][i].date()) + '/' + str(first[1][j]) + ' ' + str(x)[:50] + ' != ' + str(y)[:50]
                    break
            if role in {'entity_id', 'report_id', 'revision_id'}:
                nb = plan.get('fields', {}).get(n, {}).get('bindings', {}).get(role, {})
                db = plan.get('fields', {}).get(d, {}).get('bindings', {}).get(role, {})
                if not nb.get('namespace') or nb.get('namespace') != db.get('namespace'):
                    pair_result['namespace_unverified'].append(role)
        if not pair_result['missing_roles'] and not pair_result['namespace_unverified']:
            pair_result['fully_key_matched'] = int(full.sum())
            pair_result['matched_daily'] = breadth(full.sum(axis=1))
        nb = plan.get('fields', {}).get(n, {}).get('bindings', {}).get('vector_id')
        db = plan.get('fields', {}).get(d, {}).get('bindings', {}).get('vector_id')
        if nb and db:
            pair_result['vector_status'] = 'NAMESPACE_UNVERIFIED'
            if nb.get('namespace') and nb.get('namespace') == db.get('namespace'):
                if n in frames and d in frames and nb['id'] in cache and db['id'] in cache:
                    pair_result['vector_status'] = 'ID_JOIN_MEASURED'
                    pair_result['vector_identity'] = vector_pair_identity(frames[n], cache[nb['id']], frames[d], cache[db['id']])
                else:
                    pair_result['vector_status'] = 'AUXILIARY_UNAVAILABLE'
    return {'fields': details, 'pair': pair_result, 'failures': failures, 'sources': sources, 'halted': halted}
