"""Source-backed auxiliary bindings; local validation only, no network or execution."""
import re
import copy

ROLES = {'publication_time', 'available_time', 'period_start', 'period_end', 'period_type',
         'report_id', 'revision_id', 'currency', 'unit', 'entity_id', 'vector_id'}
DATE_ROLES = {'publication_time', 'available_time', 'period_start', 'period_end'}
ENCODINGS = {'yyyymmdd', 'iso8601', 'unix_s', 'unix_ms'}


def effective_request(request):
    """Only exact documented associations; no suffix/field-name inference."""
    request = copy.deepcopy(request)
    if request['dataset_id'] == 'analyst14' and any(f['id'] == 'anl14_recvalue' and f['type'] == 'VECTOR' for f in request['fields']):
        fields = request.setdefault('evidence_plan', {}).setdefault('fields', {})
        cfg = fields.setdefault('anl14_recvalue', {})
        cfg.setdefault('bindings', {}).setdefault('vector_id', {
            'id': 'anl14_rec_broker', 'dataset_id': 'analyst14', 'type': 'VECTOR',
            'namespace': 'analyst14:broker', 'source_kind': 'official_documentation',
            'source': 'reference/brain-labs-official/2026-10-03/field-profiling-guide.md section 8; archived teaching example, screenshots 14-15',
            'alignment_source': 'Same teaching example associates anl14_recvalue elements with anl14_rec_broker; measured length/ID checks still required'})
    return request


def validate_plan(request):
    plan = request.get('evidence_plan', {})
    def keys(obj, allowed):
        if not isinstance(obj, dict) or set(obj) - allowed:
            raise ValueError('Invalid evidence_plan keys; fixed checks only')
    def text(value):
        if not isinstance(value, str) or not value.strip() or len(value) > 500 or any(ord(c) < 32 for c in value):
            raise ValueError('Evidence text needs a nonempty, single-line source/value, <=500 characters')
        if re.search(r'(?i)(x-amz-|signature=|token=|credential=)', value):
            raise ValueError('Never embed signed URLs or credentials in evidence sources')
    def fid(value):
        if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', value):
            raise ValueError('Invalid auxiliary field ID')
    def source(obj):
        text(obj.get('source'))
        if obj.get('source_kind') not in {'official_metadata', 'official_documentation', 'user_confirmed'}:
            raise ValueError('Evidence needs an explicit source_kind; never inferred from names')
    keys(plan, {'membership', 'fields'})
    member = plan.get('membership')
    if member is not None:
        keys(member, {'id', 'dataset_id', 'delay', 'source', 'source_kind'})
        fid(member.get('id')); fid(member.get('dataset_id')); source(member)
        if type(member.get('delay')) is not int or member['delay'] not in {0, 1}:
            raise ValueError('Membership delay must be explicit 0 or 1')
        if (request['requested_scope']['region'], request['requested_scope']['universe'], member['id'], member['delay']) == ('GBR', 'TOP700', 'top700', 0):
            raise ValueError('Known historical 404: GBR TOP700 top700/D0; do not repeat this route')
    fields = plan.get('fields', {})
    primary = {f['id']: f for f in request['fields']}
    keys(fields, set(primary))
    aux = {}
    for field_id, cfg in fields.items():
        keys(cfg, {'kind', 'bindings', 'pit_policy', 'revision_policy'})
        if cfg.get('kind', 'generic') not in {'generic', 'financial', 'event', 'model'}:
            raise ValueError('Unknown evidence profile kind')
        for policy in ('pit_policy', 'revision_policy'):
            if policy in cfg:
                keys(cfg[policy], {'value', 'source', 'source_kind'})
                source(cfg[policy]); text(cfg[policy].get('value'))
        bindings = cfg.get('bindings', {})
        keys(bindings, ROLES)
        for role, binding in bindings.items():
            keys(binding, {'id', 'dataset_id', 'type', 'encoding', 'timezone', 'value', 'source', 'source_kind', 'alignment_source', 'namespace'})
            source(binding)
            if 'value' in binding:
                if role not in {'currency', 'unit', 'period_type'} or set(binding) != {'value', 'source', 'source_kind'}:
                    raise ValueError('Only documented currency/unit/period_type can be constants')
                text(binding['value'])
                continue
            fid(binding.get('id')); fid(binding.get('dataset_id'))
            required_type = 'VECTOR' if role == 'vector_id' else 'MATRIX'
            if binding.get('type') != required_type:
                raise ValueError('Auxiliary source type does not match role')
            if role == 'vector_id':
                if primary[field_id]['type'] != 'VECTOR':
                    raise ValueError('vector_id requires a VECTOR value field')
                text(binding.get('alignment_source'))
            elif 'alignment_source' in binding:
                raise ValueError('alignment_source applies only to VECTOR identity')
            if 'namespace' in binding:
                if role not in {'vector_id', 'report_id', 'revision_id', 'entity_id'}:
                    raise ValueError('namespace applies only to identities')
                text(binding['namespace'])
            if role in DATE_ROLES:
                if binding.get('encoding') not in ENCODINGS:
                    raise ValueError('Date encoding must be explicit; no date-name heuristics')
                if binding['encoding'] == 'iso8601':
                    text(binding.get('timezone'))
                    from zoneinfo import ZoneInfo
                    ZoneInfo(binding['timezone'])
                elif 'timezone' in binding:
                    raise ValueError('yyyymmdd is date-only; Unix timestamps use UTC')
            elif 'encoding' in binding or 'timezone' in binding:
                raise ValueError('Non-date identities must not be recoded as dates')
            # One ID cannot silently have different dataset/type claims in the same run.
            signature = (binding['dataset_id'], binding['type'])
            if binding['id'] in aux and aux[binding['id']] != signature:
                raise ValueError('Conflicting auxiliary field definition')
            if binding['id'] in primary and (primary[binding['id']]['type'] != binding['type'] or binding['dataset_id'] != request['dataset_id']):
                raise ValueError('Auxiliary definition conflicts with primary field')
            aux[binding['id']] = signature
    if len(set(aux) - set(primary)) > 16:
        raise ValueError('At most 16 distinct auxiliary fields per batch; split larger evidence plans')
    return plan
