"""Prepare focused advanced Labs diagnostics after a v5 profile or an existing experiment.

Local generation/registration only. The resulting cell prints screenshot evidence only.
"""
from pathlib import Path
import importlib.util
import pprint
import sys
import json
import contextlib
import io
import math
import re
from datetime import date

HERE = Path(__file__).resolve().parent


def safe_text(value, label, maximum, admission):
    admission.text(value, label, maximum)
    if any(ord(c) < 32 for c in value) or re.search(r'(?i)(x-amz-|signature=|token=|credential=)', value):
        raise ValueError('Use single-line text without signed URLs or credentials: ' + label)


def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def validate_advanced(request, admission, enhanced):
    admission.validate_base({k: v for k, v in request.items() if k not in {'advanced_plan', 'evidence_plan'}})
    enhanced.evidence_module().validate_plan(request)
    if not 1 <= len(request['fields']) <= 3:
        raise ValueError('Advanced diagnosis focuses on 1..3 primary fields')
    plan = request.get('advanced_plan')
    admission.keys(plan, {'question', 'baseline_ref', 'modules', 'group', 'treatment', 'cases'}, 'advanced_plan')
    for key, maximum in (('question', 200), ('baseline_ref', 400)):
        safe_text(plan.get(key), key, maximum, admission)
    modules = plan.get('modules')
    allowed = {'groups', 'treatment', 'cases', 'evidence', 'sdk_comparison'}
    if not isinstance(modules, list) or not 1 <= len(modules) <= 2 or not all(isinstance(x, str) and x in allowed for x in modules) or len(set(modules)) != len(modules):
        raise ValueError('Choose one or two fixed advanced modules; no all-module sweep')
    ids = {f['id'] for f in request['fields']}
    if 'sdk_comparison' in modules and not any(f['type'] == 'VECTOR' for f in request['fields']):
        raise ValueError('SDK comparison requires at least one VECTOR primary field')
    if 'groups' in modules:
        group = plan.get('group')
        admission.keys(group, {'id', 'type', 'dataset_id', 'delay', 'source', 'source_kind'}, 'group')
        if not all(isinstance(group.get(k), str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', group[k]) for k in ('id', 'dataset_id')):
            raise ValueError('Group field requires exact documented ID/dataset')
        if group.get('type') != 'GROUP' or type(group.get('delay')) is not int or group['delay'] not in {0, 1}:
            raise ValueError('Group requires official GROUP type and explicit delay 0/1')
        safe_text(group.get('source'), 'group source', 500, admission)
        if group.get('source_kind') not in {'official_metadata', 'official_documentation', 'user_confirmed'}:
            raise ValueError('Group source_kind is required')
        if group['id'] in ids: raise ValueError('Group is context, not a primary numeric signal')
    elif 'group' in plan:
        raise ValueError('group supplied without groups module')
    if 'treatment' in modules:
        treatment = plan.get('treatment')
        admission.keys(treatment, {'field', 'operation', 'parameters', 'basis', 'source'}, 'treatment')
        if treatment.get('field') not in ids: raise ValueError('Treatment targets one requested primary field')
        if treatment.get('basis') not in {'hypothesis', 'documented'}: raise ValueError('Treatment basis must distinguish hypothesis/documented')
        safe_text(treatment.get('source'), 'treatment rationale/source', 500, admission)
        operation = treatment.get('operation')
        keys = {'ffill': {'max_age_observations'}, 'zero_to_nan': set(),
                'zero_to_nan_ffill': {'max_age_observations'}, 'value_to_nan': {'value'},
                'winsorize_cross_section': {'lower', 'upper'}}
        if operation not in keys: raise ValueError('Unsupported treatment; one fixed diagnostic transform only')
        parameters = treatment.get('parameters', {})
        admission.keys(parameters, keys[operation], 'treatment.parameters')
        if set(parameters) != keys[operation]: raise ValueError('Explicit treatment parameters required; no parameter grid')
        if 'max_age_observations' in parameters and (type(parameters['max_age_observations']) is not int or not 1 <= parameters['max_age_observations'] <= 252):
            raise ValueError('max_age_observations must be 1..252, not calendar days')
        for name in ('value', 'lower', 'upper'):
            if name in parameters and (type(parameters[name]) not in {int, float} or not math.isfinite(parameters[name])):
                raise ValueError('Treatment numbers must be finite scalars')
        if operation == 'winsorize_cross_section' and not 0 <= parameters['lower'] < parameters['upper'] <= 1:
            raise ValueError('Quantiles require 0 <= lower < upper <= 1')
    elif 'treatment' in plan:
        raise ValueError('treatment supplied without its module')
    if 'cases' in plan:
        if 'cases' not in modules: raise ValueError('cases settings supplied without cases module')
        cases = plan['cases']
        admission.keys(cases, {'instruments', 'anchor_date'}, 'cases')
        instruments = cases.get('instruments', [])
        if not isinstance(instruments, list) or len(instruments) > 2 or not all(isinstance(x, str) and x and len(x) <= 120 for x in instruments) or len(set(instruments)) != len(instruments):
            raise ValueError('Choose at most two exact security column labels')
        for instrument in instruments: safe_text(instrument, 'instrument', 120, admission)
        if 'anchor_date' in cases:
            anchor = date.fromisoformat(cases['anchor_date'])
            if not date.fromisoformat(request['requested_period']['start']) <= anchor <= date.fromisoformat(request['requested_period']['end']):
                raise ValueError('Case anchor lies outside requested period')
    if request.get('evidence_plan') and 'evidence' not in modules:
        if request['evidence_plan'].get('fields'):
            raise ValueError('Field evidence bindings require evidence module; never silently ignore them')
    if 'evidence' in modules and not any(cfg.get('bindings') or cfg.get('pit_policy') or cfg.get('revision_policy')
            for cfg in request.get('evidence_plan', {}).get('fields', {}).values()):
        raise ValueError('Evidence module needs source-backed bindings; reuse v5 for generic missing-evidence lists')
    return request


def emit(request, output, admission, enhanced):
    request = admission.validate(request)
    config = {k: request[k] for k in ('schema_version', 'request_id', 'dataset_id', 'requested_scope',
                                     'requested_period', 'pair_check', 'evidence_plan', 'advanced_plan') if k in request}
    config['fields'] = [{k: v for k, v in f.items() if k in {'id', 'type', 'aggregate'}} for f in request['fields']]
    cache = enhanced.metadata_cache(request)
    if cache: config['metadata_cache'] = cache
    base = (HERE / 'labs_profile_enhanced_template.py').read_text(encoding='utf-8')
    separator = "\nscope = CONFIG['requested_scope']"
    if base.count(separator) != 1: raise ValueError('Shared v5 template boundary changed; update advanced emitter explicitly')
    shared = base.split(separator)[0]
    shared = shared.replace('# __EVIDENCE_RUNTIME__', (HERE / 'labs_profile_evidence_runtime.py').read_text(encoding='utf-8'))
    shared = shared.replace('# __V5_RUNTIME__', (HERE / 'labs_profile_v5_runtime.py').read_text(encoding='utf-8'))
    shared += '\n' + (HERE / 'labs_profile_sdk_comparison_runtime.py').read_text(encoding='utf-8')
    code = shared + '\n' + (HERE / 'labs_profile_advanced_template.py').read_text(encoding='utf-8')
    render_start = 'if semantic:\n    gaps = {}'
    render_end = "lines.append('PIT=NOT_CERTIFIED:"
    if base.count(render_start) != 1 or base.count(render_end) != 1:
        raise ValueError('Shared evidence renderer changed; update advanced emitter explicitly')
    code = code.replace('# __SEMANTIC_RENDER__', render_start + base.split(render_start)[1].split(render_end)[0])
    code = code.replace('# __CONFIG__', 'CONFIG = ' + pprint.pformat(config, width=110, sort_dicts=False))
    code = code.replace("'__REQUEST_ID__'", repr(request.get('request_id') or request['external_request_id']))
    compile(code, str(output), 'exec')
    output = Path(output); output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(code, encoding='utf-8')
    return output


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if any(x == '--raw' or x.startswith('--raw=') for x in argv): raise ValueError('Advanced diagnostics are screenshots-only')
    admission = module('_advanced_admission', 'labs_admission.py')
    enhanced = module('_advanced_enhanced', 'labs_profile_enhanced.py')
    admission.validate_base = admission.validate
    admission.validate = lambda request: validate_advanced(request, admission, enhanced)
    admission.emit = lambda request, output: emit(request, output, admission, enhanced)
    if argv and argv[0] == 'record':
        with contextlib.redirect_stdout(io.StringIO()):
            enhanced.record_screenshots(argv[1:], admission)
        request_path = Path(argv[argv.index('--request') + 1])
        request = admission.load(request_path)
        folder = request_path.resolve().parent
        evidence = json.loads((folder / 'evidence.json').read_text(encoding='utf-8'))
        delivery = json.loads((folder / 'delivery.json').read_text(encoding='utf-8'))
        evidence.update(measurement_stage='advanced/1.0', advanced_plan=request['advanced_plan'])
        delivery['message'] += '\nStage=advanced/1.0; focused diagnostic only; baseline=' + request['advanced_plan']['baseline_ref']
        delivery['message'] += '\n本次按具体诊断问题补充原报告，保留处理假设、基线差异和未测证据；不自动重跑初始画像或改变研究表达式。'
        admission.write_json(folder / 'evidence.json', evidence)
        admission.write_json(folder / 'delivery.json', delivery)
        print(delivery['message'])
        return
    return admission.main(argv)


if __name__ == '__main__': main()
