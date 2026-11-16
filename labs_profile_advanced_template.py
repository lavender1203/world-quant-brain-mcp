"""Focused advanced diagnostics. Shared v5 definitions are prepended by the local emitter."""


def cell(v):
    if v is None: return 'NA'
    if isinstance(v, (list, tuple)): return '/'.join(cell(x) for x in v)
    if isinstance(v, str): return v.replace('\n', ' ').replace('\r', ' ')
    if np.isnan(v): return 'NaN'
    if np.isinf(v): return '+Inf' if v > 0 else '-Inf'
    return str(v) if isinstance(v, (int, np.integer)) else format(float(v), '.4g')


def advanced_stats(a, pool, same_group=None):
    finite = np.isfinite(a) & pool
    adjacent = finite[1:] & finite[:-1]
    if same_group is not None: adjacent &= same_group
    values = a[finite]
    count = int(pool.sum())
    return dict(cells=count, members=q(pool.sum(axis=1)), finite=int(finite.sum()),
                coverage=100 * finite.sum() / count if count else None,
                zero=int(((a == 0) & pool).sum()), nan=int((np.isnan(a) & pool).sum()),
                inf=int((np.isinf(a) & pool).sum()), values=q(values),
                tails=list(np.quantile(values, [.01, .99], method='nearest')) if len(values) else [None, None],
                adjacent=int(adjacent.sum()), changed=int((adjacent & (a[1:] != a[:-1])).sum()))


def advanced_transform(a, pool, plan):
    # A diagnostic copy only. No writes to the raw array or research expression.
    b = a.copy()
    op, params = plan['operation'], plan.get('parameters', {})
    if op in {'zero_to_nan', 'zero_to_nan_ffill', 'value_to_nan'}:
        b[pool & (b == params.get('value', 0))] = np.nan
    ages = []
    if op in {'ffill', 'zero_to_nan_ffill'}:
        last = np.full(b.shape[1], np.nan)
        age = np.zeros(b.shape[1], dtype=int)
        for i in range(len(b)):
            reset = ~pool[i] | np.isinf(b[i])
            last[reset] = np.nan
            age += 1
            seen = pool[i] & np.isfinite(b[i])
            last[seen], age[seen] = b[i, seen], 0
            fill = pool[i] & np.isnan(b[i]) & np.isfinite(last) & (age <= params['max_age_observations'])
            b[i, fill] = last[fill]
            ages.extend(age[fill].tolist())
    if op == 'winsorize_cross_section':
        for i in range(len(b)):
            eligible = pool[i] & np.isfinite(b[i])
            if eligible.any():
                lo, hi = np.quantile(b[i, eligible], [params['lower'], params['upper']], method='nearest')
                b[i, eligible] = np.clip(b[i, eligible], lo, hi)
    old, new = np.isfinite(a) & pool, np.isfinite(b) & pool
    result = dict(before=advanced_stats(a, pool), after=advanced_stats(b, pool),
                  newly_finite=int((new & ~old).sum()), removed_finite=int((old & ~new).sum()),
                  changed_finite=int((old & new & (a != b)).sum()),
                  imputed=len(ages), imputed_age=q(ages))
    return b, result


def advanced_groups(group_frame, arrays, pool):
    tokens = evidence_labels(group_frame)
    codes, labels = pd.factorize(tokens.ravel(), sort=False)
    codes = codes.reshape(pool.shape)
    frequency = np.bincount(codes[pool & (codes >= 0)], minlength=len(labels))
    ordered = sorted((i for i in range(len(labels)) if frequency[i]), key=lambda i: (-frequency[i], i))
    selected = ordered[:8]
    buckets = [(str(labels[i][0]) + ':' + str(labels[i][1]), codes == i) for i in selected]
    if len(ordered) > 8: buckets.append(('OTHER(' + str(len(ordered) - 8) + ')', (codes >= 0) & ~np.isin(codes, selected)))
    if ((codes < 0) & pool).any(): buckets.append(('UNASSIGNED', codes < 0))
    same = (codes[1:] == codes[:-1]) & (codes[1:] >= 0)
    rows = []
    for label, mask in buckets:
        rows.append(dict(label=label, fields={fid: advanced_stats(a, pool & mask, same) for fid, a in arrays.items()}))
    return dict(rows=rows, groups=len(ordered), switches=int((pool[1:] & pool[:-1] &
                (codes[1:] >= 0) & (codes[:-1] >= 0) & (codes[1:] != codes[:-1])).sum())), tokens


def advanced_cases(arrays, first, pool, settings, treated=None):
    index, columns = first
    labels = list(map(str, columns))
    if len(set(labels)) != len(labels): raise ValueError('AMBIGUOUS_SECURITY_LABELS')
    a = next(iter(arrays.values()))
    requested = settings.get('instruments', [])
    if any(name not in labels for name in requested): raise ValueError('UNKNOWN_SECURITY_LABEL')
    anchor = None
    if settings.get('anchor_date'):
        anchor = int(index.searchsorted(pd.Timestamp(settings['anchor_date'])))
        if anchor >= len(index): raise ValueError('ANCHOR_AFTER_OBSERVED_DATA')
    choices = []
    candidates = [labels.index(x) for x in requested] if requested else list(range(a.shape[1]))
    # Largest bounded adjacent movement, deterministic first tie. No return-based selection.
    support = pool[1:] & pool[:-1] & np.isfinite(a[1:]) & np.isfinite(a[:-1])
    scale = np.maximum(np.abs(a[1:]), np.abs(a[:-1]))
    with np.errstate(divide='ignore', invalid='ignore'):
        x, y = a[1:] / scale, a[:-1] / scale
        movement = np.abs(x - y) / (np.abs(x) + np.abs(y))
    movement = np.where(support & np.isfinite(movement), movement, -1)
    if requested:
        for col in candidates:
            pos = anchor if anchor is not None else int(np.argmax(movement[:, col])) + 1 if len(a) > 1 and (movement[:, col] >= 0).any() else 0
            choices.append((pos, col, 'REQUESTED_DATE' if anchor is not None else 'MAX_ADJACENT_MOVE_OR_FIRST_ROW'))
    elif anchor is not None:
        cols = np.flatnonzero(pool[anchor] & np.isfinite(a[anchor]))
        for col in (cols[:2] if len(cols) else np.arange(min(2, a.shape[1]))): choices.append((anchor, int(col), 'REQUESTED_DATE'))
    else:
        if movement.size and (movement >= 0).any():
            row, col = np.unravel_index(np.argmax(movement), movement.shape)
            choices.append((int(row) + 1, int(col), 'MAX_ADJACENT_MOVE'))
        # Longest NaN gap bounded by finite values and uninterrupted membership.
        best = None
        for col in candidates:
            start = None
            for row in range(len(a)):
                if not pool[row, col] or np.isinf(a[row, col]): start = None; continue
                if np.isnan(a[row, col]):
                    if start is None and row > 0 and pool[row - 1, col] and np.isfinite(a[row - 1, col]): start = row
                elif start is not None:
                    if best is None or row - start > best[0]: best = (row - start, start, col)
                    start = None
        if best is not None: choices.append((best[1], best[2], 'LONGEST_INTERIOR_GAP=' + str(best[0]) + 'obs'))
        if not choices:
            finite = np.argwhere(pool & np.isfinite(a))
            row, col = finite[0] if finite.size else (0, 0)
            choices.append((int(row), int(col), 'FIRST_FINITE_OR_EMPTY'))
    result = []
    for anchor, col, reason in choices[:2]:
        rows = []
        for i in range(max(0, anchor - 3), min(len(index), anchor + 4)):
            rows.append(dict(date=str(index[i].date()), member=int(pool[i, col]),
                             values=[a[i, col] for a in arrays.values()],
                             treated=None if treated is None else treated[i, col]))
        result.append(dict(instrument=labels[col], anchor=str(index[anchor].date()), reason=reason, rows=rows))
    return result


scope, plan = CONFIG['requested_scope'], CONFIG['advanced_plan']
out = dict(measurement_version='field-profile-advanced/1.0', fields={}, errors=[], module_errors=[],
           group=None, treatment=None, cases=[], pair=None, semantic_evidence=None, sdk_comparison={})
frames, arrays, metadata, representations = {}, {}, {}, {}
first, pool, treated, semantic = None, None, None, None
member = dict(status='NOT_RUN', pool=None, source=None)
network_halted = False
critical = {'HTTP_401', 'HTTP_403', 'HTTP_429', 'HTTP_500', 'HTTP_502', 'HTTP_503', 'HTTP_504'}
try:
    brain = Brain(region=scope['region'], universe=scope['universe'], delay=scope['delay'])
    if any(getattr(brain, k, None) != scope[k] for k in ('region', 'universe', 'delay')): raise ValueError('SDK_SCOPE_MISMATCH')
    if getattr(brain, 'instrument_type', getattr(brain, 'instrumentType', 'EQUITY')) != 'EQUITY': raise ValueError('SDK_SCOPE_MISMATCH')
    for spec in CONFIG['fields']:
        fid = spec['id']
        metadata[fid] = metadata_check(brain, spec, scope, CONFIG)
        frame = brain.get_data_frame(fid, region=scope['region'], universe=scope['universe'], delay=scope['delay'], raw=False,
            dates=[('>=', CONFIG['requested_period']['start']), ('<=', CONFIG['requested_period']['end'])])
        if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.hasnans or not all(frame.shape) or not frame.index.is_unique or not frame.columns.is_unique or not frame.index.is_monotonic_increasing:
            raise ValueError('INVALID_AXES')
        if frame.index.min() < pd.Timestamp(CONFIG['requested_period']['start']) or frame.index.max() > pd.Timestamp(CONFIG['requested_period']['end']): raise ValueError('DATE_SCOPE_MISMATCH')
        if first is None:
            first = (frame.index.copy(), frame.columns.copy())
            member = evidence_member(brain, scope, first, CONFIG)
            pool = np.ones(frame.shape, bool) if member['pool'] is None else member['pool']
        if not frame.index.equals(first[0]) or not frame.columns.equals(first[1]): raise ValueError('FIELD_AXES_MISMATCH')
        a, representation, _ = numeric(frame, spec)
        representation.pop('_vector_lengths', None)
        arrays[fid], frames[fid], representations[fid] = a, frame, representation
        out['fields'][fid] = advanced_stats(a, pool)
except Exception as exc:
    out['errors'].append(type(exc).__name__ + ': ' + error_detail(exc))

if not out['errors']:
    if 'sdk_comparison' in plan['modules']:
        for spec in CONFIG['fields']:
            if spec['type'] != 'VECTOR': continue
            fid = spec['id']
            result = sdk_aggregate_comparison(frames[fid], spec, arrays[fid])
            out['sdk_comparison'][fid] = result
            if result['status'] != 'SDK_MEASURED':
                out['module_errors'].append('sdk_comparison ' + fid + ' ' + result['status'])
    # Fixed order: local treatment, optional group download, local cases, optional evidence.
    # A server/auth/rate-limit error stops later network calls, but local results remain visible.
    if 'treatment' in plan['modules']:
        try:
            treated, out['treatment'] = advanced_transform(arrays[plan['treatment']['field']], pool, plan['treatment'])
        except Exception as exc: out['module_errors'].append('treatment ' + type(exc).__name__ + ': ' + error_detail(exc))
    if 'groups' in plan['modules']:
        try:
            binding = plan['group']
            group_scope = dict(scope, delay=binding['delay'])
            group_meta = metadata_check(brain, binding, group_scope, {})
            gf = brain.get_data_frame(binding['id'], region=scope['region'], universe=scope['universe'], delay=binding['delay'], raw=False,
                dates=[('>=', CONFIG['requested_period']['start']), ('<=', CONFIG['requested_period']['end'])])
            if not gf.index.equals(first[0]) or not gf.columns.equals(first[1]): raise ValueError('FIELD_AXES_MISMATCH')
            out['group'], _ = advanced_groups(gf, arrays, pool)
            out['group']['metadata'] = group_meta
        except Exception as exc:
            detail = error_detail(exc)
            network_halted = detail in critical
            out['module_errors'].append('groups ' + type(exc).__name__ + ': ' + detail)
    if 'cases' in plan['modules']:
        try: out['cases'] = advanced_cases(arrays, first, pool, plan.get('cases', {}), treated)
        except Exception as exc:
            safe = str(exc) if str(exc) in {'AMBIGUOUS_SECURITY_LABELS', 'UNKNOWN_SECURITY_LABEL', 'ANCHOR_AFTER_OBSERVED_DATA'} else error_detail(exc)
            out['module_errors'].append('cases ' + type(exc).__name__ + ': ' + safe)
    if 'evidence' in plan['modules']:
        if network_halted: out['module_errors'].append('evidence SKIPPED_AFTER_NETWORK_FAILURE')
        else:
            try:
                semantic = semantic_evidence(brain, CONFIG, first, frames, arrays)
                out['semantic_evidence'] = semantic
                if semantic['failures']: out['module_errors'].append('evidence AUXILIARY_FAILURES_SEE_BELOW')
            except Exception as exc: out['module_errors'].append('evidence ' + type(exc).__name__ + ': ' + error_detail(exc))
    if CONFIG.get('pair_check'):
        pair = CONFIG['pair_check']
        n, d = arrays[pair['numerator']], arrays[pair['denominator']]
        common = pool & np.isfinite(n) & np.isfinite(d)
        bad = common & ((n < 0) | (d < 0) | (n > d)) if pair['kind'] == 'subset' else np.zeros(pool.shape, bool)
        eligible = common & ~bad & (d > 0 if pair['kind'] == 'subset' else d != 0)
        ratio = np.full(pool.shape, np.nan)
        if pair['kind'] != 'co_observed':
            with np.errstate(over='ignore', invalid='ignore', divide='ignore'): np.divide(n, d, out=ratio, where=eligible)
        out['pair'] = dict(common=int(common.sum()), den0=int((common & (d == 0)).sum()), bad=int(bad.sum()) if pair['kind'] == 'subset' else None,
                           ratio=q(ratio[eligible]) if pair['kind'] != 'co_observed' else None,
                           overflow=int((eligible & ~np.isfinite(ratio)).sum()) if pair['kind'] != 'co_observed' else None)

lines = ['PROFILE advanced/1.0 ' + CONFIG['dataset_id'] + ' ' + scope['region'] + '/' + scope['universe'] + '/D' + str(scope['delay']),
         'QUESTION ' + plan['question'], 'BASELINE ' + plan['baseline_ref'],
         'MODULES ' + ','.join(plan['modules']) + '; raw=False; numeric baseline=STRICT; VECTOR uses declared aggregation',
         'DENOMINATOR ' + ('SDK_MEMBERS' if member['pool'] is not None else 'LOADED_PANEL (membership unverified)') + '; MEM ' + member['status']]
if first is not None:
    lines.append('OBSERVED ' + str(first[0][0].date()) + '..' + str(first[0][-1].date()) + '; shape=' + cell([len(first[0]), len(first[1])]))
if member['source']: lines.append('MEM source=' + member['source'] + '; simulation-universe equivalence=UNVERIFIED')
if member['pool'] is not None: lines.append('MEM daily min/md/max=' + cell(member['daily']) + ' entries/exits=' + cell([member['entries'], member['exits']]))
for i, spec in enumerate(CONFIG['fields'], 1):
    fid = spec['id']
    lines.append(str(i) + ' ' + fid + ' ' + spec['type'] + ('/' + spec['aggregate'] if spec.get('aggregate') else ''))
    if fid in metadata:
        meta = metadata[fid]
        lines.append('META #' + str(i) + ' ' + meta['status'] + (' ' + str(meta.get('observed_at')) + ' ' + meta['source'] if meta.get('source') else ''))
    if fid in out['fields']:
        s, r = out['fields'][fid], representations[fid]
        lines.append('BASE #' + str(i) + ' cells/finite/zero/NaN/Inf=' + cell([s[k] for k in ('cells', 'finite', 'zero', 'nan', 'inf')]) +
                     ' fin%=' + cell(s['coverage']) + ' p01/p99=' + cell(s['tails']) + ' adjacent/changed=' + cell([s['adjacent'], s['changed']]))
        lines.append('REP #' + str(i) + ' bad/scalar/marker/unknown=' + cell([r['invalid'], r['scalar'], r['sdk_marker_elements'], sum(v == 'unresolved' for v in r['sdk_markers'].values())]))
for fid, compare in out['sdk_comparison'].items():
    lines.append('SDK AGG ' + fid + ' full loaded panel; main=STRICT; operation=' + next(f['aggregate'] for f in CONFIG['fields'] if f['id'] == fid) + '; exclude_nan=True; ' + compare['status'])
    if compare['status'] == 'SDK_MEASURED':
        lines.append('strict/sdk/SDKonly/strictOnly/diff/SDKinf=' + cell([compare[k] for k in ('strict_finite', 'sdk_finite', 'sdk_only_finite', 'strict_only_finite', 'different_common', 'sdk_inf')]))
        lines.append('SDK absDelta p99/max=' + cell(compare['absolute_error_p99_max']) + '; SDK relDelta99/max/n=' + cell(compare['relative_error_p99_max'] + [compare['relative_error_gt_1ppm']]))
        if compare.get('example'):
            ex = compare['example']
            lines.append('AGG EXAMPLE ' + fid + ' ' + ex['date'] + '/' + ex['instrument'] + ' rawFirst5=' + cell(ex['raw_head']) + ' len=' + str(ex['length']) + ' strict/SDK=' + cell([ex['strict'], ex['sdk']]))
if out['sdk_comparison']:
    lines.append('SDK delta: common finite cells; symmetric relative error, zero/zero=0; n=rel>1ppm; diff rtol=1e-12/atol=0. Diagnostic only; no FastExpr equivalence.')
if out['treatment']:
    t, s = plan['treatment'], out['treatment']
    params = ','.join(k + '=' + cell(v) for k, v in t.get('parameters', {}).items())
    lines.append('TREAT ' + t['field'] + ' ' + t['operation'] + '(' + params + '); basis=' + t['basis'] + '; source=' + t['source'])
    lines.append('stage          cells   finite%     zero      NaN      Inf        p01/p99          adjacent/changed')
    for stage in ('before', 'after'):
        m = s[stage]
        lines.append(stage.ljust(12) + ' '.join(cell(v).rjust(w) for v, w in [(m['cells'], 8), (m['coverage'], 9), (m['zero'], 8), (m['nan'], 8), (m['inf'], 8), (m['tails'], 20), ([m['adjacent'], m['changed']], 23)]))
    lines.append('DELTA newFinite/removedFinite/changedFinite=' + cell([s[k] for k in ('newly_finite', 'removed_finite', 'changed_finite')]) +
                 ' imputed=' + str(s['imputed']) + ' imputedAge min/md/max=' + cell(s['imputed_age']) + ' observations')
    lines.append('Fill uses past observations only; bounded age; resets at Inf/member exit. Local transform; no automatic expression change.')
if out['group']:
    g = out['group']
    lines.append('GROUP ' + plan['group']['id'] + '/D' + str(plan['group']['delay']) + ' meta=' + g['metadata']['status'] + ' source=' + plan['group']['source'])
    lines.append('GROUP daily labels; switches=' + str(g['switches']) + '; top8 by member-cells + OTHER + UNASSIGNED; changes require same known group')
    lines.append('group                         field      cells  fin%   zero%  NaN%    median    p01/p99           adjacent/changed')
    for row in g['rows']:
        for fid, s in row['fields'].items():
            number = list(arrays).index(fid) + 1
            # Long labels wrap rather than being truncated/merged.
            label = row['label']
            if len(label) > 28: lines.append('GROUP LABEL ' + label); label = '(label above)'
            pct = lambda n: 100 * n / s['cells'] if s['cells'] else None
            lines.append(label.ljust(28) + ' #' + str(number) + ' ' + ' '.join(cell(v).rjust(w) for v, w in [(s['cells'], 10), (s['coverage'], 5), (pct(s['zero']), 6), (pct(s['nan']), 5), (s['values'][1], 9), (s['tails'], 18), ([s['adjacent'], s['changed']], 20)]))
if out['cases']:
    lines.append('CASES retrospective neighborhoods; selection uses first field; all dates shown, no causal prediction claim')
    lines.append('date         ' + ('member' if member['pool'] is not None else 'panel ') + '  ' + ' '.join(('#' + str(i)).rjust(14) for i in range(1, len(arrays) + 1)) + ('        treated' if treated is not None else ''))
    for case in out['cases']:
        lines.append('CASE ' + case['instrument'] + ' anchor=' + case['anchor'] + ' ' + case['reason'])
        for row in case['rows']:
            lines.append(row['date'] + '   ' + str(row['member']) + '     ' + ' '.join(cell(x).rjust(14) for x in row['values']) + (cell(row['treated']).rjust(15) if treated is not None else ''))
if out['pair']:
    p = out['pair']
    lines.append('PAIR BASELINE ' + CONFIG['pair_check']['kind'] + ' common/den0/subsetBad=' + cell([p['common'], p['den0'], p['bad']]) + ' ratio min/md/max=' + cell(p['ratio']) + ' overflow=' + cell(p['overflow']))
# __SEMANTIC_RENDER__
lines.append('LIMITS: finite/changed counts are data diagnostics, not alpha performance or trading turnover. No parameter search or return download.')
lines.append('PIT=NOT_CERTIFIED: historical as-of vintages absent. Field bindings/source claims do not prove PIT; screenshot output only.')
for message in out['errors']: lines.append('ERROR ' + message)
for message in out['module_errors']: lines.append('MODULE ERROR ' + message)
out['membership_evidence'] = {k: v for k, v in member.items() if k != 'pool'}
out['screen_lines'] = [part for line in lines for part in (textwrap.wrap(line, 156, replace_whitespace=False, drop_whitespace=False) or [''])]
print('\n'.join(out['screen_lines']), flush=True)
print('测量失败' if out['errors'] or out['module_errors'] else '执行完成', flush=True)
