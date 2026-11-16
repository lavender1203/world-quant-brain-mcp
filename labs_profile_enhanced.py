"""Generate enhanced, self-contained Labs measurements using the existing request contract.

Local preparation only. The generated cell is run by the authorized Labs operator.
The original admission generator and template remain available unchanged.
"""
from pathlib import Path
import importlib.util
import pprint
import sys
import argparse
import contextlib
import hashlib
import io
import json
from datetime import datetime, timezone


def metadata_cache(request):
    """Reuse the project's explicitly dated official local snapshot format only."""
    result, paths = {}, set()
    for entry in request.get('history_evidence_paths', []):
        path = Path(entry)
        if not path.is_absolute(): path = Path(__file__).resolve().parents[1] / path
        if path.name == 'official-field-metadata-local.json': paths.add(path)
        paths.add((path if path.is_dir() else path.parent) / 'official-field-metadata-local.json')
    ids = {f['id'] for f in request['fields']}
    for path in sorted(paths):
        try:
            if not path.is_file() or path.stat().st_size > 10 * 1024 * 1024: continue
            raw = path.read_bytes()
            doc = json.loads(raw.decode('utf-8-sig'))
            if not doc.get('source_database'): continue
            for row in doc.get('fields', []):
                meta = row.get('raw_json', {})
                fid = meta.get('id')
                if fid not in ids or row.get('field_id') != fid: continue
                if meta.get('dataset', {}).get('id') != request['dataset_id']: continue
                if any(meta.get(k) != request['requested_scope'][k] for k in ('region', 'universe', 'delay')): continue
                seen = datetime.fromisoformat(row['last_seen_at'])
                if seen.tzinfo is None or not 0 <= (datetime.now(timezone.utc) - seen).total_seconds() <= 168 * 3600: continue
                if meta.get('type') not in {'MATRIX', 'VECTOR'}: continue
                candidate = {'type': meta['type'], 'observed_at': seen.isoformat(), 'scope': request['requested_scope'],
                             'source': path.as_posix() + ' sha256=' + hashlib.sha256(raw).hexdigest()}
                if fid not in result or candidate['observed_at'] > result[fid]['observed_at']: result[fid] = candidate
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue  # Unknown/stale snapshot schemas never masquerade as verified metadata.
    return result


def evidence_module():
    path = Path(__file__).with_name('labs_profile_evidence_contract.py')
    spec = importlib.util.spec_from_file_location('_labs_evidence_contract', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def record_screenshots(argv, admission):
    """Register local screenshots in order; this never runs or exports a Labs cell."""
    parser = argparse.ArgumentParser(description='Register all screenshot pages from one enhanced Labs run')
    parser.add_argument('--request', required=True, type=Path)
    parser.add_argument('--script', required=True, type=Path)
    parser.add_argument('--screenshot', required=True, action='append', type=Path)
    parser.add_argument('--outcome', required=True, choices=('measured', 'execution_error', 'reused'))
    args = parser.parse_args(argv)
    pages = [path.resolve() for path in args.screenshot]
    if len(set(pages)) != len(pages):
        raise ValueError('Duplicate screenshot paths; provide each page once in reading order')
    artifacts = [{'path': path.as_posix(), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
                 for path in pages]
    # Use the original registration rules and fixed recipient; retain the first-page key for compatibility.
    with contextlib.redirect_stdout(io.StringIO()):
        admission.main(['record', '--request', str(args.request), '--script', str(args.script),
                        '--screenshot', str(pages[0]), '--outcome', args.outcome])
    folder = args.request.resolve().parent
    evidence_path, delivery_path = folder / 'evidence.json', folder / 'delivery.json'
    evidence = json.loads(evidence_path.read_text(encoding='utf-8'))
    delivery = json.loads(delivery_path.read_text(encoding='utf-8'))
    evidence['output_mode'] = 'screenshots_only'
    evidence['artifacts']['screenshot_pages'] = artifacts
    evidence['screenshot_page_count'] = len(pages)
    message = delivery['message']
    message += '\n截图按阅读顺序交付，共 ' + str(len(pages)) + ' 张；需读取全部页。'
    for number, artifact in enumerate(artifacts[1:], 2):
        message += f"\n![Labs profile page {number}]({artifact['path']})"
    delivery['message'] = message
    admission.write_json(evidence_path, evidence)
    admission.write_json(delivery_path, delivery)
    print(message)


def emit(request, output, admission):
    request = admission.validate(request)
    config = {key: request[key] for key in ('schema_version', 'request_id', 'dataset_id',
              'requested_scope', 'requested_period', 'pair_check') if key in request}
    config['fields'] = [{key: value for key, value in field.items()
                         if key in {'id', 'type', 'aggregate'}} for field in request['fields']]
    if request.get('evidence_plan'):
        config['evidence_plan'] = request['evidence_plan']
    cached = metadata_cache(request)
    if cached: config['metadata_cache'] = cached
    code = admission.TEMPLATE.read_text(encoding='utf-8').replace(
        '# __CONFIG__', 'CONFIG = ' + pprint.pformat(config, width=110, sort_dicts=False)
    ).replace("'__REQUEST_ID__'", repr(request.get('request_id') or request['external_request_id']))
    code = code.replace('# __EVIDENCE_RUNTIME__', Path(__file__).with_name('labs_profile_evidence_runtime.py').read_text(encoding='utf-8'))
    code = code.replace('# __V5_RUNTIME__', Path(__file__).with_name('labs_profile_v5_runtime.py').read_text(encoding='utf-8'))
    compile(code, str(output), 'exec')
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(code, encoding='utf-8')
    return output


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if any(arg == '--raw' or arg.startswith('--raw=') for arg in argv):
        raise ValueError('Enhanced measurement is screenshots-only; no remote JSON/result export')
    path = Path(__file__).with_name('labs_admission.py')
    spec = importlib.util.spec_from_file_location('_labs_enhanced_admission', path)
    admission = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(admission)
    base_validate = admission.validate
    def validate(request):
        base_validate({key: value for key, value in request.items() if key != 'evidence_plan'})
        request = evidence_module().effective_request(request)
        evidence_module().validate_plan(request)
        return request
    admission.validate = validate
    admission.TEMPLATE = path.with_name('labs_profile_enhanced_template.py')
    admission.emit = lambda request, output: emit(request, output, admission)
    if argv and argv[0] == 'record':
        return record_screenshots(argv[1:], admission)
    return admission.main(argv)


if __name__ == '__main__':
    main()
