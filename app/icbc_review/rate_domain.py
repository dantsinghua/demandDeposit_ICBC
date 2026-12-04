"""Pure rate-letter identities, exact decimal units and interval comparison."""
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
import json
import re
import unicodedata
from .domain import NUMERIC_GLYPHS, normalize_number


PUBLIC_ALIASES = {'工行':'中国工商银行','中行':'中国银行','农行':'中国农业银行',
                  '建行':'中国建设银行','交行':'交通银行','浦发银行': '上海浦东发展银行', '光大银行': '中国光大银行',
                  '兴业银行': '兴业银行', '中信银行': '中信银行'}


class RateConflictError(ValueError):
    pass


def text_key(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value or ''))).casefold()


def bank_key(value):
    return re.sub(r'股份有限公司|有限责任公司|有限公司', '', text_key(value))


def is_obsolete_stamp_warning(value):
    return isinstance(value,str) and value.split(':',1)[0].strip() in ('stamp_unconfirmed','STAMP_REQUIRED')


def business_warnings(values):
    """Ignore retired stamp warnings in current decisions, leaving the source archive intact."""
    result = []
    for warning in values.get('warnings') or []:
        if is_obsolete_stamp_warning(warning):
            continue
        if isinstance(warning,str) and warning.startswith('原印章标记：'):
            continue
        if isinstance(warning,str) and warning.startswith('原审核提示：'):
            # The old migration encoded the warnings array inside a display string.
            try:
                legacy=json.loads(warning.removeprefix('原审核提示：'))
            except ValueError:
                legacy=None
            if isinstance(legacy,list) and any(is_obsolete_stamp_warning(v) for v in legacy):
                retained=[v for v in legacy if not is_obsolete_stamp_warning(v)]
                if not retained:
                    continue
                warning='原审核提示：'+json.dumps(retained,ensure_ascii=False,separators=(',',':'))
        result.append(warning)
    return result


def display_product_name(holder, product_code):
    """Separate the exact known suffix from the product name for display only."""
    name = (holder or '').strip()
    code = (product_code or '').strip()
    if not code:
        return name
    prefix = None
    for left, right in (('（', '）'), ('(', ')'), ('【', '】'), ('[', ']')):
        if name.endswith(right):
            before, marker, label = name[:-1].rpartition(left)
            if marker and label.strip() == code:
                prefix = before
            break
    if prefix is None:
        if not name.endswith(code):
            return name
        prefix = name[:-len(code)]
        if prefix and prefix[-1].isascii() and prefix[-1].isalnum():
            return name  # The suffix is part of a longer alphanumeric identifier.
    return prefix.rstrip().rstrip('-—–_').rstrip()


def normalize_rate(raw, unit='auto'):
    result = dict(raw=raw, value=None, status='invalid', unit=unit, corrections=[])
    if unit not in ('auto', 'ratio', 'percent') or isinstance(raw, bool) or raw is None:
        return result
    text = unicodedata.normalize('NFKC', str(raw)).strip()
    if len(text) > 100:
        return result
    if text.endswith('%'):
        unit, text = 'percent', text[:-1].strip()
    result['unit'] = unit
    if re.search(r'[^0-9lIi|丨Oo〇○零bgqSsB。.,/\\\s+eE-]', text):
        return result
    numeric = normalize_number(text, 'decimal')
    result['corrections'] = [dict(item, raw=str(raw)) for item in numeric['corrections']]
    if numeric['status'] == 'ambiguous':
        result['status'] = 'ambiguous'
        return result
    if numeric['status'] in ('corrected', 'unchanged'):
        text = numeric['value']
    if not re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?', text):
        return result
    try:
        value = Decimal(text)
        if not value.is_finite() or abs(value.adjusted()) > 100:
            return result
        if unit == 'auto':
            result['status'] = 'ambiguous'
            return result
        with localcontext() as context:
            context.prec = max(120, len(value.as_tuple().digits) + 4)
            if unit == 'ratio':
                value *= 100
            normalized = format(value, 'f')
        if '.' in normalized:
            normalized = normalized.rstrip('0').rstrip('.')
        result.update(value='0' if value == 0 else normalized, status='valid')
        if str(raw) != unicodedata.normalize('NFKC', str(raw)):
            result['corrections'].append({'rule': 'width_normalization', 'raw': str(raw), 'value': unicodedata.normalize('NFKC', str(raw))})
        return result
    except (InvalidOperation, ValueError):
        return result


def normalize_account(raw):
    if not isinstance(raw, str):
        return {'raw': raw, 'value': None, 'status': 'invalid', 'corrections': []}
    width = unicodedata.normalize('NFKC', raw)
    glyphs = width.translate(NUMERIC_GLYPHS)
    value = re.sub(r'[\s\-‐‑–—_]+', '', glyphs)
    corrections = []
    for changed, rule in ((width != raw, 'unicode_width'), (glyphs != width, 'numeric_domain_glyph_substitution'), (value != glyphs, 'account_separators')):
        if changed:
            corrections.append({'raw': raw, 'value': value, 'rule': rule})
    return {'raw': raw, 'value': value if re.fullmatch(r'[0-9]{1,80}', value) else None,
            'status': 'valid' if re.fullmatch(r'[0-9]{1,80}', value) else 'invalid', 'corrections': corrections}


def normalize_date(raw):
    if not isinstance(raw, str):
        return None
    value = unicodedata.normalize('NFKC', raw).strip()
    match = re.fullmatch(r'(\d{4})(?:[-/年](\d{1,2})[-/月](\d{1,2})日?|(?:(\d{2})(\d{2})))', value)
    if not match:
        return None
    year, month, day, compact_month, compact_day = match.groups()
    try:
        return datetime(int(year), int(month or compact_month), int(day or compact_day)).strftime('%Y%m%d')
    except ValueError:
        return None


def sent_time(raw):
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            seconds = raw / 1000 if abs(raw) >= 100_000_000_000 else raw
            return datetime.fromtimestamp(seconds, timezone.utc).isoformat()
        except (ValueError, OverflowError, OSError):
            return None
    if not isinstance(raw, str) or len(raw) > 100:
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace('Z', '+00:00'))
        return parsed.astimezone(timezone.utc).isoformat() if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


class InstitutionIndex:
    """Exact full-branch identities; aliases never discard a branch suffix."""
    def __init__(self, rows, aliases):
        self.rows = {row['id']: row for row in rows}
        self.names = defaultdict(set)
        for row in rows:
            self.names[bank_key(row['name'])].add(row['id'])
        for alias, ident in aliases:
            if ident in self.rows:
                self.names[bank_key(alias)].add(ident)

    def match(self, raw):
        key = bank_key(raw)
        ids = set(self.names.get(key, ()))
        if not ids and 0 < len(key) <= 500:
            for length in range(len(key) - 1, 0, -1):
                prefix = key[:length]
                if prefix not in self.names:
                    continue
                expanded = set()
                for ident in self.names[prefix]:
                    row = self.rows[ident]
                    if row['level'] == 'HQ':
                        expanded.update(self.names.get(bank_key(row['name']) + key[len(prefix):], ()))
                if expanded:
                    ids = expanded
                    break
        if len(ids) == 1:
            row = self.rows[next(iter(ids))]
            return {'raw': raw, 'key': bank_key(row['name']), 'name': row['name'], 'id': row['id'],
                    'level': row['level'], 'legal_id': row.get('legal_id'), 'matched': True,
                    'needs_review': row['level'] == 'HQ', 'origin': row['origin']}
        return {'raw': raw, 'key': key, 'name': raw, 'matched': False, 'needs_review': True,
                'candidates': sorted(ids)}


def account_timeline(account):
    issues, segments = [], []
    raw_segments = account.get('segments') or []
    if not raw_segments:
        issues.append('SEGMENTS_REQUIRED')
    by_date = {}
    for raw in raw_segments:
        start = normalize_date(raw.get('effective_date'))
        explicit_end = normalize_date(raw.get('end_date_exclusive')) if raw.get('end_date_exclusive') else None
        rate = normalize_rate(raw.get('rate_raw'), raw.get('rate_unit', 'auto'))
        if not start or (raw.get('end_date_exclusive') and (not explicit_end or explicit_end <= (start or ''))):
            issues.append('EFFECTIVE_DATE_INVALID')
        if rate['status'] != 'valid':
            issues.append('RATE_UNIT_AMBIGUOUS' if rate['status'] == 'ambiguous' else 'RATE_INVALID')
        if not start:
            continue
        segment = {'effective_date': start, 'end_date_exclusive': explicit_end, 'rate': rate, 'original': raw}
        if start in by_date:
            previous = by_date[start]
            if (previous['rate']['value'], previous['end_date_exclusive']) != (rate['value'], explicit_end):
                issues.append('SEGMENT_CONFLICT')
        else:
            by_date[start] = segment
    segments = sorted(by_date.values(), key=lambda item: item['effective_date'])
    for index, segment in enumerate(segments):
        if segment['original'].get('condition_kind') == 'nonrenewal':
            # The documented fallback applies after an identified period expires
            # unless a newer letter supersedes it. A standalone 'otherwise'
            # percentage with no preceding expiry is not an unconditional rate.
            prior = segments[index-1] if index else None
            has_expiry = bool(prior and prior['end_date_exclusive'] == segment['effective_date']
                              and prior['original'].get('condition_kind') != 'nonrenewal')
            segment['fallback_basis'] = 'preceding_expiry' if has_expiry else 'unverified'
    for position, segment in enumerate(segments[:-1]):
        following = segments[position + 1]['effective_date']
        segment['end_date_exclusive'] = min(segment['end_date_exclusive'] or following, following)
    return segments, sorted(set(issues))


def _scoped_evidence(records, number, known_accounts):
    selected = []
    for item in records:
        scope = item.get('scope_accounts')
        if scope == [] and item.get('notice_candidates'):
            scope = item['notice_candidates']
        numbers = {normalize_account(a)['value'] for a in scope} if isinstance(scope,list) else set()
        if not numbers or None in numbers or not numbers.issubset(known_accounts) or number in numbers:
            selected.append(item)
    return selected


def resolve_letters(documents, matcher, *, separate_branches=False):
    """Choose entire latest letter groups before exposing any account timeline."""
    groups, owners = defaultdict(list), defaultdict(set)
    for doc in documents:
        if doc['status'] not in ('pending', 'approved') or not doc.get('values'):
            continue
        values = doc['values']
        if values.get('is_template') is not True:
            continue
        institution = matcher.match(values.get('institution', ''))
        times = [sent_time(source.get('sent_at')) for source in doc['sources']]
        at = max((time for time in times if time), default=None)
        known_accounts = {normalize_account(a.get('account'))['value'] for a in values.get('accounts', [])}
        principals = values.get('principals') or ([values['principal']] if values.get('principal') else [])
        by_product = defaultdict(list)
        for raw in values.get('accounts', []):
            product = text_key(raw.get('product_code') or raw.get('holder'))
            by_product[product].append(raw)
        for product, accounts in by_product.items():
            merged = {}
            for raw in accounts:
                acc = normalize_account(raw.get('account'))
                identity = acc['value'] or 'invalid:' + str(raw.get('account'))
                if separate_branches:
                    identity = (identity, matcher.match(raw.get('opening_bank', ''))['key'])
                if identity in merged:
                    if any(text_key(merged[identity]['raw'].get(field)) != text_key(raw.get(field)) for field in ('holder', 'product_code', 'opening_bank')):
                        merged[identity]['issues'].append('ACCOUNT_IDENTITY_CONFLICT')
                    merged[identity]['raw']['segments'].extend(raw.get('segments') or [])
                else:
                    merged[identity] = {'raw': json.loads(json.dumps(raw)), 'account': acc, 'issues': []}
                    merged[identity]['raw'].setdefault('segments', [])
                if acc['value']:
                    owners[acc['value']].add((institution['key'], product))
            entries = []
            for item in merged.values():
                raw, acc = item['raw'], item['account']
                timeline, issues = account_timeline(raw)
                issues += item['issues']
                if values.get('unresolved_clauses'):
                    issues.append('OCR_SCOPE_UNRESOLVED')
                if (values.get('completeness') or {}).get('verified') is False:
                    issues.append('ACCOUNT_TABLE_INCOMPLETE')
                if acc['status'] != 'valid':
                    issues.append('ACCOUNT_REQUIRED_OR_INVALID')
                if not product or not institution['key']:
                    issues.append('IDENTITY_REQUIRED')
                if institution['needs_review'] and doc['status'] != 'approved':
                    issues.append('INSTITUTION_REVIEW_REQUIRED')
                opening = matcher.match(raw.get('opening_bank', ''))
                if opening['needs_review'] and doc['status'] != 'approved':
                    issues.append('OPENING_BANK_REVIEW_REQUIRED')
                if opening.get('legal_id') and institution.get('legal_id') and opening['legal_id'] != institution['legal_id']:
                    issues.append('BANK_IDENTITY_CONFLICT')
                entries.append({'document_id': doc['id'], 'version': doc['version'], 'sent_at': at,
                                'sent_at_evidence': [{'raw': source.get('sent_at'), 'normalized': sent_time(source.get('sent_at'))} for source in doc['sources']],
                                'institution': values.get('institution', ''), 'institution_match': institution,
                                'raw': raw, 'account': acc['value'], 'account_normalization': acc, 'segments': timeline, 'issues': issues})
                applicable = _scoped_evidence(values.get('conditions', []), acc['value'], known_accounts)
                amounts = _scoped_evidence(principals, acc['value'], known_accounts)
                if applicable or amounts:
                    entries[-1]['conditions'] = applicable
                    entries[-1]['principal'] = amounts[0] if amounts else None
                    if len(amounts) > 1:
                        entries[-1]['principals'] = amounts
            groups[(institution['key'], product)].append({'document': doc, 'entries': entries, 'at': at})
    chosen = []
    for candidates in groups.values():
        issue = None
        if any(candidate['at'] is None for candidate in candidates):
            latest, issue = candidates, 'SENT_AT_REQUIRED'
        else:
            latest_time = max(candidate['at'] for candidate in candidates)
            latest = [candidate for candidate in candidates if candidate['at'] == latest_time]
            signatures = {json.dumps(candidate['document']['values'], sort_keys=True, ensure_ascii=False) for candidate in latest}
            if len(signatures) > 1:
                issue = 'LETTER_VERSION_CONFLICT'
            else:
                latest = [min(latest, key=lambda candidate: candidate['document']['id'])]
        for candidate in latest:
            for entry in candidate['entries']:
                if issue:
                    entry['issues'].append(issue)
                if len(owners.get(entry['account'], ())) > 1:
                    entry['issues'].append('ACCOUNT_IDENTITY_CONFLICT')
                entry['issues'] = sorted(set(entry['issues']))
                chosen.append(entry)
    return chosen


def unresolved_letter_scopes(documents, matcher):
    """Keep accountless evidence separate; never turn a clause into an account."""
    scopes = []
    for doc in documents:
        values = doc.get('values') or {}
        if (doc['status'] not in ('pending', 'approved') or values.get('is_template') is not True
                or values.get('accounts') or not values.get('unresolved_clauses')):
            continue
        evidence = [{'raw': source.get('sent_at'), 'normalized': sent_time(source.get('sent_at'))} for source in doc['sources']]
        scopes.append({'kind': 'unresolved_letter', 'document_id': doc['id'], 'version': doc['version'],
                       'sent_at': max((item['normalized'] for item in evidence if item['normalized']), default=None),
                       'sent_at_evidence': evidence, 'institution': values.get('institution', ''),
                       'institution_match': matcher.match(values.get('institution', '')),
                       'unresolved_clauses': values['unresolved_clauses'], 'issues': ['OCR_SCOPE_UNRESOLVED']})
    return scopes


def transaction_inputs(rows, unit):
    normalized, dates, transaction_rates = [], defaultdict(set), defaultdict(set)
    for row in rows:
        account = normalize_account(row.get('account'))
        row_unit = row.get('unit', 'auto')
        rate = normalize_rate(row.get('rate'), unit if row_unit == 'auto' else row_unit)
        effective = normalize_date(row.get('effective_date'))
        normalized.append({'account': account['value'], 'account_evidence': account, 'rate': rate, 'effective_date': effective})
        if account['value'] and effective:
            dates[account['value']].add(effective)
            transaction_rates[(account['value'], effective)].add(rate['value'])
    return normalized, dates, transaction_rates


def compare_rows(rows, entries, unit='auto', unresolved_letters=()):
    normalized, dates, transaction_rates = transaction_inputs(rows, unit)
    by_account = defaultdict(list)
    for entry in entries:
        if entry['account']:
            by_account[entry['account']].append(entry)
    results = []
    for raw, value in zip(rows, normalized):
        reasons, differences, matches = [], [], []
        account, start, rate = value['account'], value['effective_date'], value['rate']
        if not account:
            reasons.append('ACCOUNT_REQUIRED_OR_INVALID')
        if not start:
            reasons.append('EFFECTIVE_DATE_INVALID')
        if rate['status'] != 'valid':
            reasons.append('RATE_UNIT_AMBIGUOUS' if rate['status'] == 'ambiguous' else 'RATE_INVALID')
        if len(transaction_rates.get((account, start), ())) > 1:
            reasons.append('TRANSACTION_CONFLICT')
        candidates = by_account.get(account, [])
        if not candidates:
            reasons.append('LETTER_NOT_FOUND')
        elif len(candidates) > 1:
            reasons.append('ACCOUNT_OR_VERSION_CONFLICT')
        scope_matches = []
        for scope in unresolved_letters:
            institution = scope['institution_match']
            legal_id = institution.get('legal_id') if institution.get('matched') else None
            # Only proven different legal banks exclude an unassigned scope.
            # Time alone cannot establish which account the clause applies to.
            if legal_id and candidates and all(
                    entry['institution_match'].get('matched')
                    and entry['institution_match'].get('legal_id')
                    and entry['institution_match']['legal_id'] != legal_id for entry in candidates):
                continue
            reasons.append('OCR_SCOPE_UNRESOLVED')
            scope_matches.append(scope)
        end = min((date for date in dates.get(account, ()) if start and date > start), default=None)
        for entry in candidates:
            matches.append(entry)
            reasons.extend(entry['issues'])
            if entry.get('conditions') or entry.get('principal'):
                reasons.append('CONDITIONAL_RATE_REVIEW_REQUIRED')
            if not start:
                continue
            points = {start}
            if end:
                for segment in entry['segments']:
                    for point in (segment['effective_date'], segment['end_date_exclusive']):
                        if point and start < point < end:
                            points.add(point)
            for point in sorted(points):
                active = [segment for segment in entry['segments'] if segment['effective_date'] <= point
                          and (segment['end_date_exclusive'] is None or point < segment['end_date_exclusive'])]
                if len(active) != 1:
                    reasons.append('RATE_PERIOD_MISSING')
                    differences.append('effective_date')
                elif active[0].get('fallback_basis') == 'unverified':
                    reasons.append('CONDITIONAL_RATE_REVIEW_REQUIRED')
                elif rate['status'] == 'valid' and active[0]['rate']['status'] == 'valid' and Decimal(rate['value']) != Decimal(active[0]['rate']['value']):
                    reasons.append('RATE_MISMATCH')
                    differences.append('rate')
        matches.extend(scope_matches)
        reasons = sorted(set(reasons))
        status = 'needs_review' if any(reason != 'RATE_MISMATCH' for reason in reasons) else 'different' if reasons else 'passed'
        results.append({'original': raw, 'normalized': value, 'end_date_exclusive': end, 'status': status,
                        'reasons': reasons, 'differences': sorted(set(differences)), 'matches': matches})
    return results
