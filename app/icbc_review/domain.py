"""Confirmed repo-review rules. Raw observations are never overwritten."""
from decimal import Decimal, InvalidOperation
import re
import unicodedata

PRODUCT_FIELDS = ('row_number', 'product_name', 'spv_code', 'scale_yi', 'active_management',
                  'manager', 'actual_manager', 'investment_advisor', 'holders_text',
                  'contact_name', 'contact_phone', 'leverage_ratio')
REQUIRED_FIELDS = ('product_name', 'scale_yi', 'active_management', 'manager', 'contact_name', 'contact_phone')
NUMERIC_FIELDS = {'row_number': 'integer', 'scale_yi': 'decimal', 'contact_phone': 'phone',
                  'leverage_ratio': 'decimal'}
NUMERIC_GLYPHS = str.maketrans({'l': '1', 'I': '1', 'i': '1', '|': '1', '丨': '1',
    'O': '0', 'o': '0', '〇': '0', '○': '0', '零': '0', 'b': '6', 'g': '9',
    'q': '9', 'S': '5', 's': '5', 'B': '8'})
SPV_RULE_ID = 'spv-image-20261112-luhn-a10-decimal-v1'


def luhn_checksum(code):
    """Remainder for a complete ASCII code, expanding A..Z to 10..35.

    The rightmost check digit has weight one. Expansion happens before
    assigning alternating weights; a letter contributes two decimal digits.
    See docs/spv-luhn-20261112.md for the project convention and its limits.
    """
    if not isinstance(code, str) or not re.fullmatch(r'[A-Z0-9]{1,256}', code):
        raise ValueError('Luhn input must be uppercase ASCII alphanumeric')
    digits = ''.join(char if char.isdigit() else str(ord(char) - ord('A') + 10)
                     for char in code)
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10


def spv_check_digit(body):
    """Diagnostic expected digit, never used to silently repair an input."""
    if (not isinstance(body, str)
            or not re.fullmatch(r'[A-Z0-9]{6}[1-8Z][0-9]{7}', body)
            or body[9:14] == '00000'):
        raise ValueError('Invalid SPV body')
    return str((-luhn_checksum(body + '0')) % 10)


def normalize_number(raw, kind='decimal'):
    raw = '' if raw is None else str(raw)
    answer = {'raw': raw, 'value': None, 'status': 'invalid', 'corrections': [], 'candidates': []}
    if not raw.strip():
        answer.update(value='', status='empty')
        return answer
    if len(raw) > 160 or kind not in ('decimal', 'integer', 'phone', 'percent'):
        return answer
    value = unicodedata.normalize('NFKC', raw).strip()
    rules = []
    if value != raw:
        rules.append('unicode_width_and_outer_space')
    converted = value.translate(NUMERIC_GLYPHS)
    if converted != value:
        rules.append('numeric_domain_glyph_substitution')
    value = converted
    if kind == 'phone':
        if re.search(r'[/、,，;；]', value):
            answer.update(status='ambiguous', candidates=re.findall(r'\d{3,}', value))
            return answer
        clean = re.sub(r'[\s()+\-—–]', '', value)
        if clean != value:
            rules.append('phone_format_separators')
        value = clean
        valid = re.fullmatch(r'\d{3,30}', value)
    else:
        clean = re.sub(r'\s+', '', value)
        if clean != value:
            rules.append('numeric_spacing')
        value = clean
        clean = re.sub(r'(?:亿元|亿|倍|%)$', '', value)
        if clean != value:
            rules.append('explicit_numeric_unit_suffix')
        value = clean
        # A round glyph after an existing decimal point can be a zero; otherwise
        # it is a decimal separator. This is restricted to a numeric field.
        if '。' in value:
            value = value.replace('。', '0' if '.' in value else '.')
            rules.append('round_glyph_by_decimal_position')
        if re.search(r'[\\/]', value):
            if re.fullmatch(r'\d+\.[\\/]\d+', value):
                value = value.replace('\\', '1').replace('/', '1')
                rules.append('slanted_one_in_decimal_fraction')
            else:
                answer['status'] = 'ambiguous'
                return answer
        if ',' in value:
            if re.fullmatch(r'\d{1,3}(?:,\d{3})+\.\d+', value):
                value = value.replace(',', '')
                rules.append('unambiguous_thousands_with_decimal')
            else:
                candidates = []
                for candidate in (value.replace(',', '.'), value.replace(',', '')):
                    if re.fullmatch(r'\d+(?:\.\d+)?', candidate):
                        candidates.append(candidate)
                answer.update(status='ambiguous', candidates=list(dict.fromkeys(candidates)))
                return answer
        valid = re.fullmatch(r'\d+' if kind == 'integer' else r'\d+(?:\.\d+)?', value)
        if valid:
            try:
                valid = Decimal(value).is_finite() and Decimal(value) >= 0
            except InvalidOperation:
                valid = False
    if not valid:
        return answer
    answer.update(value=value, status='corrected' if value != raw else 'unchanged', candidates=[value])
    if value != raw:
        answer['corrections'] = [{'raw': raw, 'value': value, 'rule': rule} for rule in (rules or ['numeric_normalization'])]
    return answer


def validate_spv(raw):
    """Image structure plus explicit project-convention Luhn validation."""
    original = '' if raw is None else str(raw)
    compact = re.sub(r'\s+', '', unicodedata.normalize('NFKC', original))
    code = compact[:7].upper() + compact[7:]
    answer = {'raw': original, 'value': code, 'status': 'invalid', 'errors': [],
              'segments': {}, 'checksum_status': 'not_applicable', 'corrections': [],
              'rule_source': SPV_RULE_ID, 'checksum_basis': 'project_convention',
              'official_spv_mapping': 'not_verified'}
    if not code:
        answer.update(status='empty', errors=['SPV_MISSING'])
        return answer
    # Width/case normalization must be one-to-one. Ligatures or sharp-s must
    # not create extra issuer letters or shift the fixed-position digit fields.
    if any(len(unicodedata.normalize('NFKC', char)) != 1
           or len(unicodedata.normalize('NFKC', char).upper()) != 1
           for char in original if not char.isspace()):
        answer.update(value=original.strip(), errors=['SPV_CHARACTER_EXPANSION'])
        return answer
    if code != original:
        answer['corrections'].append({'raw': original, 'value': code,
                                      'rule': 'spv_width_case_spacing', 'segment': 'format'})
    if len(code) != 15:
        answer['errors'].append('SPV_LENGTH')
        return answer
    # Preserve legitimate letters in issuer and category. Only known digit
    # segments may use OCR digit substitutions; never replace the check digit
    # with a generated digit merely to make a checksum pass.
    parts = {'issuer': code[:6], 'category': code[6], 'year': code[7:9],
             'sequence': code[9:14], 'check': code[14]}
    raw_parts = {'year': compact[7:9], 'sequence': compact[9:14], 'check': compact[14]}
    for name in ('year', 'sequence', 'check'):
        before = raw_parts[name]
        after = before.translate(NUMERIC_GLYPHS)
        parts[name] = after
        if after != before:
            answer['corrections'].append({'raw': before, 'value': after,
                                          'rule': 'spv_digit_segment_glyph', 'segment': name})
    code = ''.join(parts[k] for k in ('issuer', 'category', 'year', 'sequence', 'check'))
    answer['value'], answer['segments'] = code, parts
    if not re.fullmatch(r'[A-Z0-9]{6}', parts['issuer']):
        answer['errors'].append('SPV_ISSUER_STRUCTURE')
    if parts['category'] not in '12345678Z':
        answer['errors'].append('SPV_CATEGORY')
    for name in ('year', 'sequence', 'check'):
        if not re.fullmatch(r'[0-9]+', parts[name]):
            answer['errors'].append('SPV_' + name.upper())
    if parts['sequence'] == '00000':
        answer['errors'].append('SPV_SEQUENCE_ZERO')
    if not answer['errors']:
        answer['checksum_remainder'] = luhn_checksum(code)
        answer['expected_check_digit'] = spv_check_digit(code[:14])
        answer['checksum_status'] = 'invalid' if answer['checksum_remainder'] else 'valid'
        answer['status'] = answer['checksum_status']
        if answer['checksum_status'] == 'invalid':
            answer['errors'].append('SPV_CHECKSUM')
    return answer


def name_key(value):
    # Width/spacing normalization is formatting only. Punctuation can distinguish
    # products (e.g. "产品1.0" vs "产品10") and must not vanish from identity.
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value or '')).strip()).casefold()


def canonical_name(raw, kind, keywords):
    value = str(raw or '').strip()
    if not keywords or not keywords.get('enabled'):
        return value, None
    candidates, partial = [], []
    for item in keywords.get('items', []):
        if item.get('kind') != kind:
            continue
        terms = [item.get('canonical', ''), *item.get('keywords', [])]
        if any(name_key(term) and name_key(term) == name_key(value) for term in terms):
            candidates.append(item['canonical'])
        elif any(name_key(term) and name_key(term) in name_key(value) for term in terms):
            partial.append(item['canonical'])
    candidates = list(dict.fromkeys(candidates))
    if len(candidates) == 1:
        return candidates[0], {'raw': value, 'value': candidates[0], 'rule': 'explicit_keyword_library'}
    return value, ('ambiguous' if len(candidates) > 1 else ('candidate' if partial else None))


def evaluate_product(values, context):
    if not isinstance(values, dict) or not isinstance(context, dict):
        raise ValueError('产品及证据格式错误')
    normalized = {k: str(values.get(k, '') or '').strip() for k in PRODUCT_FIELDS}
    issues, corrections = [], []
    def issue(code, field, message, severity='review'):
        issues.append({'code': code, 'field': field, 'message': message, 'severity': severity})
    for field, kind in NUMERIC_FIELDS.items():
        if not normalized[field]:
            continue
        correction = normalize_number(normalized[field], kind)
        if correction['value'] is not None:
            suffix = ''
            if field == 'leverage_ratio':
                unit = re.search(r'([%倍])$', unicodedata.normalize('NFKC', normalized[field]))
                suffix = unit.group(1) if unit else ''
            normalized[field] = correction['value'] + suffix
            corrections.extend({'field': field, **item} for item in correction['corrections'])
        else:
            issue('NUMERIC_UNRESOLVED', field, '数字存在歧义或非法字符，请对照原图核实',
                  'error' if field in REQUIRED_FIELDS else 'review')
    spv = validate_spv(values.get('spv_code'))
    normalized['spv_code'] = spv['value']
    corrections.extend({'field': 'spv_code', **item} for item in spv['corrections'])
    if spv['errors']:
        message = ('SPV校验位未通过本项目 Luhn 规则，请对照原图复核，原码未改写'
                   if spv['checksum_status'] == 'invalid'
                   else 'SPV缺失或结构异常：' + '、'.join(spv['errors']))
        issue('SPV_REVIEW', 'spv_code', message,
              'notice' if spv['status'] == 'empty' else 'review')
    for field in REQUIRED_FIELDS:
        if not normalized[field]:
            issue('REQUIRED_MISSING', field, '必填项缺失，需人工补充核对', 'error')
    if normalized['active_management'] and normalized['active_management'] not in ('是', '否'):
        issue('MANAGEMENT_FLAG_INVALID', 'active_management', '是否主动管理应为是或否', 'error')
    if normalized['active_management'] == '否' and not normalized['actual_manager']:
        issue('ACTUAL_MANAGER_MISSING', 'actual_manager', '非主动管理时需识别实际管理人')
    keywords = context.get('keywords') or {}
    product_name, matched = canonical_name(normalized['product_name'], 'product', keywords)
    if matched == 'ambiguous':
        issue('KEYWORD_AMBIGUOUS', 'product_name', '产品关键词匹配到多个候选')
    elif matched == 'candidate':
        issue('KEYWORD_PARTIAL_MATCH', 'product_name', '关键词仅部分命中，已保留完整产品原名', 'notice')
    elif isinstance(matched, dict):
        normalized['product_name'] = product_name
        if matched['raw'] != matched['value']:
            corrections.append({'field': 'product_name', **matched})
    evidence = {}
    for field in ('institution', 'stamp_institution', 'contact_institution'):
        raw = context.get(field, '')
        if str(raw or '').strip().casefold() in ('unknown', 'unavailable', '未知'):
            raw = ''
        evidence[field], matched = canonical_name(raw, 'institution', keywords)
        if matched == 'ambiguous':
            issue('KEYWORD_AMBIGUOUS', field, '机构关键词匹配到多个候选')
        elif matched == 'candidate':
            issue('KEYWORD_PARTIAL_MATCH', field, '机构关键词仅部分命中，未自动替换机构', 'notice')
    evidence['stamp_present'] = context.get('stamp_present')
    if not evidence['contact_institution']:
        issue('CONTACT_INSTITUTION_UNKNOWN', 'contact_institution', '未取得发信人通讯录机构，可人工确认填报机构或核对管理人；未作交叉认证')
    issuer = evidence['stamp_institution'] if evidence['stamp_present'] is True else ''
    contact = evidence['contact_institution']
    if issuer and contact and name_key(issuer) != name_key(contact):
        issue('INSTITUTION_MISMATCH', 'institution', '公章机构与发信人通讯录机构不一致')
    manager, match = canonical_name(normalized['manager'], 'institution', keywords)
    if isinstance(match, dict):
        normalized['manager'] = manager
        if match['raw'] != match['value']:
            corrections.append({'field': 'manager', **match})
    if manager and any(v and name_key(v) != name_key(manager) for v in (issuer, contact)):
        issue('MANAGER_MISMATCH', 'manager', '管理人与公章或通讯录机构不一致')
    if evidence['institution'] and issuer and name_key(evidence['institution']) != name_key(issuer):
        issue('FILING_INSTITUTION_MISMATCH', 'institution', '确认的填报机构与公章文字不一致')
    return {'normalized': normalized, 'issues': issues, 'corrections': corrections,
            'evidence': evidence, 'spv': spv}
