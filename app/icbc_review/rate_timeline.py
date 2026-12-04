"""NAS rate-letter intervals, frozen comparison evidence and ledger inputs."""
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from .rate_domain import normalize_account, normalize_date, normalize_rate, resolve_letters, sent_time, text_key, transaction_inputs


POLICY = 'nas-upload-interval-v1'
COMPARISON_REVISION = 3
SHANGHAI = timezone(timedelta(hours=8))


def upload_day(stamp):
    instant = sent_time(stamp)
    if instant is None:
        raise ValueError('缺少可信上传时刻')
    return datetime.fromisoformat(instant).astimezone(SHANGHAI).strftime('%Y%m%d')


def _identity(account, matcher):
    number = normalize_account(account.get('account'))['value']
    return (text_key(account.get('product_code') or account.get('holder')),
            number or 'invalid:' + str(account.get('account')),
            matcher.match(account.get('opening_bank', ''))['key'])


def _source_rows(doc, matcher):
    values = doc.get('values') or {}
    accounts = values.get('accounts', [])
    bank = matcher.match(values.get('institution', ''))
    uploaded_at = sent_time(doc.get('uploaded_at') or doc.get('created_at'))
    if not uploaded_at:
        raise ValueError('缺少可信函件上传时刻')
    base = dict(kind='review_item', status='needs_review', document_id=doc['id'], version=doc['version'],
                filename=doc['filename'], document_status=doc['status'], uploaded_at=uploaded_at,
                institution=bank['name'], institution_id=bank.get('id'), legal_id=bank.get('legal_id'),
                account=None, holder='', product_code='', opening_bank='', effective_date=None,
                end_date_exclusive=None, rate=None, account_index=None, segment_index=None,
                conditions=[], principals=[], sources=[], original=None, institution_match=bank, currency='', opening_bank_key='')
    if doc['status'] not in ('pending', 'approved'):
        yield None, dict(base, issues=['LETTER_' + doc['status'].upper()], error=doc.get('error'))
        return
    if not accounts or values.get('is_template') is not True:
        reasons = ['ACCOUNTS_REQUIRED'] if values.get('is_template') else ['TEMPLATE_REQUIRED']
        if values.get('unresolved_clauses'):
            reasons.append('OCR_SCOPE_UNRESOLVED')
        yield None, dict(base, issues=reasons, unresolved_clauses=values.get('unresolved_clauses', []))
        return
    entries = {_identity(e['raw'], matcher): e for e in resolve_letters([doc], matcher, separate_branches=True)}
    for ai, raw in enumerate(accounts):
        key = _identity(raw, matcher)
        entry = entries[key]
        issues = set(entry['issues']) - {'SENT_AT_REQUIRED'}
        conditions = entry.get('conditions', [])
        principals = entry.get('principals') or ([entry['principal']] if entry.get('principal') else [])
        account_row = dict(base, account=entry['account'], account_index=ai, holder=raw.get('holder', ''),
                           product_code=raw.get('product_code', ''), opening_bank=raw.get('opening_bank', ''),
                           conditions=conditions, principals=principals, currency=raw.get('currency', ''),
                           opening_bank_key=key[2])
        if conditions or principals:
            issues.add('CONDITIONAL_RATE_REVIEW_REQUIRED')
        timeline = {s['effective_date']: s for s in entry['segments']}
        for si, original in enumerate(raw.get('segments') or [None]):
            row = dict(account_row, original=original, segment_index=si if original is not None else None)
            start = normalize_date((original or {}).get('effective_date'))
            period = timeline.get(start)
            reasons = issues.copy()
            if not period:
                reasons.add('SEGMENTS_REQUIRED' if original is None else 'EFFECTIVE_DATE_INVALID')
            if period and period.get('fallback_basis') == 'unverified':
                reasons.add('CONDITIONAL_RATE_REVIEW_REQUIRED')
            if period:
                row.update(effective_date=start, end_date_exclusive=period['end_date_exclusive'],
                           rate=period['rate']['value'], fallback_basis=period.get('fallback_basis'))
            valid_scope = bool(period and entry['account'] and key[0] and bank['key'] and
                               (not row['end_date_exclusive'] or start < row['end_date_exclusive']))
            row.update(issues=sorted(reasons), kind='segment' if valid_scope else 'review_item',
                       status='needs_review' if reasons or not valid_scope else 'ready')
            row['sources'] = [{k: row[k] for k in ('document_id', 'version', 'account_index', 'segment_index',
                               'uploaded_at', 'effective_date', 'end_date_exclusive', 'original', 'conditions', 'principals')}]
            yield (bank['key'], *key) if valid_scope else None, row


def _equivalent(left, right):
    """Preserve co-evidence only for the same period, rate and applicability."""
    return (all(left[k] == right[k] for k in ('effective_date', 'end_date_exclusive', 'rate', 'conditions',
                                              'principals', 'fallback_basis', 'issues'))
            and all(left['original'].get(k) == right['original'].get(k)
                    for k in ('condition_kind', 'adjustment_clause', 'requires_review', 'raw_clause')))


def _overlay(candidates):
    # Candidates already belong to one institution, product, account and opening bank.
    # A scheduled rate step within a letter is not itself a new agreement.
    agreement_start = {}
    for row in candidates:
        if row['rate'] is not None and row['original'].get('condition_kind') in (None, '', 'base_period'):
            doc, day = row['document_id'], row['effective_date']
            agreement_start[doc] = min(day, agreement_start.get(doc, day))
    renewal_days = sorted(set(agreement_start.values()))

    starts, ends = defaultdict(list), defaultdict(list)
    for i, row in enumerate(candidates):
        start, end = row['effective_date'], row['end_date_exclusive']
        if row['original'].get('condition_kind') == 'nonrenewal':
            # A later agreement ends the old nonrenewal condition permanently,
            # even when renewal precedes the date that fallback would have begun.
            origin = agreement_start.get(row['document_id'], start) if row['fallback_basis'] == 'preceding_expiry' else start
            following = bisect_right(renewal_days, origin)
            if following < len(renewal_days):
                renewal = renewal_days[following]
                if renewal <= start:
                    continue
                end = min(end or renewal, renewal)
        starts[start].append(i)
        if end:
            ends[end].append(i)
    points = sorted(starts.keys() | ends.keys())
    active, result = set(), []
    previous = None
    for pos, day in enumerate(points):
        active.difference_update(ends[day])
        active.update(starts[day])
        if not active:
            previous = None
            continue
        newest = max(candidates[i]['uploaded_at'] for i in active)
        tied = sorted(i for i in active if candidates[i]['uploaded_at'] == newest)
        winner = candidates[tied[0]]
        same = tuple(i for i in sorted(active) if _equivalent(candidates[i], winner))
        conflict = any(i not in same for i in tied)
        selected = tuple(sorted(set(same) | set(tied)))
        signature = tied[0], selected, conflict
        end = points[pos + 1] if pos + 1 < len(points) else None
        if signature == previous:
            result[-1]['end_date_exclusive'] = end
        else:
            row = dict(winner, effective_date=day, end_date_exclusive=end,
                       sources=[ref for i in selected for ref in candidates[i]['sources']])
            if conflict:
                row.update(status='needs_review', issues=sorted({*row['issues'], 'LETTER_VERSION_CONFLICT'}))
            result.append(row)
        previous = signature
    return result


def effective_segments(documents, matcher):
    groups, items, owners = defaultdict(list), [], defaultdict(set)
    for doc in documents:
        if doc['status'] == 'deleted':
            continue
        for key, row in _source_rows(doc, matcher):
            if key is None:
                items.append(row)
            else:
                groups[key].append(row)
                owners[row['account']].add(key)
    for key in sorted(groups):
        for row in _overlay(groups[key]):
            if len(owners[row['account']]) > 1:
                row.update(status='needs_review', issues=sorted({*row['issues'], 'ACCOUNT_IDENTITY_CONFLICT'}))
            items.append(row)
    return sorted(items, key=lambda r: (r['institution_match']['key'], text_key(r['product_code'] or r['holder']),
                                        r['account'] or '', r['opening_bank_key'], r['effective_date'] or '',
                                        r['document_id'], r['account_index'] or 0, r['segment_index'] or 0))


def _date_errors(periods, days, rates, account, window):
    """Attribute a missed change to the row covering it and the row implementing it late."""
    by_day = defaultdict(list)

    def record(day, expected, actual):
        error = {'expected': expected, 'actual': actual}
        if error not in by_day[day]:
            by_day[day].append(error)

    if days[0] > window:
        due = next((s for s in periods if not s['end_date_exclusive'] or s['end_date_exclusive'] > window), None)
        if due and max(window, due['effective_date']) < days[0]:
            record(days[0], max(window, due['effective_date']), days[0])

    # Equivalent contiguous source segments do not themselves require a new transaction.
    runs = []
    for s in periods:
        if runs and runs[-1][1] == s['effective_date'] and runs[-1][2] == s['rate']:
            runs[-1][1] = s['end_date_exclusive']
        else:
            runs.append([s['effective_date'], s['end_date_exclusive'], s['rate']])
    for expected, until, value in runs:
        on_date = rates.get((account, expected), set())
        if expected < window or expected > days[-1] or value is None or value in on_date:
            continue
        pos = bisect_right(days, expected)
        preceding = days[pos - 1] if pos else None
        if preceding and rates[account, preceding] == {value}:
            record(preceding, expected, preceding)
            continue
        actual = None
        for i in range(pos, len(days)):
            d = days[i]
            if until and d >= until:
                break
            if rates[account, d] == {value}:
                actual = d
                record(actual, expected, actual)
                break
        # A row on the correct date with the wrong amount is a rate-only error
        # unless the required rate actually appears on a different date.
        if preceding and (preceding != expected or actual):
            record(preceding, expected, actual)
    return by_day


def _compare_period(periods, dates, start, end, window, value):
    """Check the window through the last declared transaction date for this account."""
    reasons, differences, matches, errors = set(), set(), [], []
    first = max(start, window)
    if end and end <= window:
        return {'OUTSIDE_COMPARISON_WINDOW'}, {'effective_date'}, periods, []
    through = max(window, dates[-1])
    points = {first}
    for s in periods:
        for point in (s['effective_date'], s['end_date_exclusive']):
            if point and first < point <= through and (end is None or point < end):
                points.add(point)
    starts = [s['effective_date'] for s in periods]
    for point in sorted(points):
        i = bisect_right(starts, point) - 1
        s = periods[i] if i >= 0 else None
        if s is None or (s['end_date_exclusive'] and point >= s['end_date_exclusive']):
            for adjacent in periods[max(0, i):i + 2]:
                if adjacent not in matches:
                    matches.append(adjacent)
            reasons.add('RATE_PERIOD_MISSING')
            differences.add('effective_date')
            continue
        if not matches or matches[-1] is not s:
            matches.append(s)
        reasons.update(s['issues'])
        if value is not None and s['rate'] is not None and value != s['rate']:
            reasons.add('RATE_MISMATCH')
            differences.add('rate')
            errors.append({'date': point, 'expected': s['rate'], 'actual': value})
    return reasons, differences, matches, errors


def _account_matches(rows):
    """Keep the established batch match/segments shape, with provenance on each segment."""
    accounts = {}
    for row in rows:
        key = (row['institution_match']['key'], text_key(row['product_code'] or row['holder']),
               row['account'], row['opening_bank_key'])
        if key not in accounts:
            raw = {k: row[k] for k in ('holder', 'product_code', 'opening_bank', 'account', 'currency')}
            accounts[key] = dict(account=row['account'], document_id=row['document_id'], version=row['version'],
                                 institution=row['institution'], institution_match=row['institution_match'],
                                 raw=dict(raw, segments=[]), segments=[], issues=[])
        entry = accounts[key]
        entry['issues'] = sorted(set(entry['issues']) | set(row['issues']))
        if row['kind'] == 'review_item':
            entry.setdefault('review_items', []).append(row)
            continue
        segment = {k: row.get(k) for k in ('effective_date', 'end_date_exclusive', 'document_id', 'version',
                   'uploaded_at', 'original', 'account_index', 'segment_index', 'conditions', 'principals',
                   'fallback_basis', 'issues', 'sources')}
        original = row['original']
        segment['rate'] = normalize_rate(original.get('rate_raw'), original.get('rate_unit', 'auto'))
        entry['raw']['segments'].append(original)
        entry['segments'].append(segment)
    return list(accounts.values())


def compare_window(rows, segments, unit, window, unresolved):
    values, account_dates, rates = transaction_inputs(rows, unit)
    account_dates = {account: sorted(days) for account, days in account_dates.items()}
    by_account = defaultdict(list)
    for s in segments:
        if s['account']:
            by_account[s['account']].append(s)
    results = []
    account_errors = {}
    for raw, value in zip(rows, values):
        number, start, rate = value['account'], value['effective_date'], value['rate']
        reasons, differences, matches, errors, rate_errors = set(), set(), [], [], []
        if not number:
            reasons.add('ACCOUNT_REQUIRED_OR_INVALID')
        if not start:
            reasons.add('EFFECTIVE_DATE_INVALID')
        if rate['status'] != 'valid':
            reasons.add('RATE_UNIT_AMBIGUOUS' if rate['status'] == 'ambiguous' else 'RATE_INVALID')
        if len(rates.get((number, start), ())) > 1:
            reasons.add('TRANSACTION_CONFLICT')
        days = account_dates.get(number, [])
        after = bisect_right(days, start) if start else len(days)
        end = days[after] if after < len(days) else None
        candidates = by_account.get(number, [])
        if not candidates:
            reasons.add('LETTER_NOT_FOUND')
        for r in candidates:
            if r['kind'] == 'review_item':
                reasons.update(r['issues'])
                matches.append(r)
        periods = sorted((r for r in candidates if r['kind'] == 'segment'), key=lambda r: r['effective_date'])
        if any('ACCOUNT_IDENTITY_CONFLICT' in r['issues'] for r in periods):
            matches.extend(periods)
            reasons.add('ACCOUNT_IDENTITY_CONFLICT')
        elif not start:
            matches.extend(periods)
        elif periods:
            issues, fields, matched, rate_errors = _compare_period(periods, days, start, end, window, rate['value'])
            reasons.update(issues)
            differences.update(fields)
            matches.extend(matched)
            if number not in account_errors:
                account_errors[number] = _date_errors(periods, days, rates, number, window)
            errors = account_errors[number].get(start, [])
            if errors:
                reasons.add('EFFECTIVE_DATE_MISMATCH')
                differences.add('effective_date')
                # A late first row can begin after the original due segment ended.
                starts = [s['effective_date'] for s in periods]
                for error in errors:
                    day = error['expected']
                    pos = bisect_right(starts, day) - 1
                    if pos < 0:
                        continue
                    s = periods[pos]
                    if s not in matches and (not s['end_date_exclusive'] or day < s['end_date_exclusive']):
                        reasons.update(s['issues'])
                        matches.append(s)
        matches = _account_matches(matches)
        for scope in unresolved:
            legal = scope['institution_match'].get('legal_id')
            if not legal or not candidates or any(r['legal_id'] in (None, legal) for r in candidates):
                reasons.add('OCR_SCOPE_UNRESOLVED')
                matches.append(scope)
        status = ('needs_review' if reasons - {'RATE_MISMATCH', 'EFFECTIVE_DATE_MISMATCH'}
                  else 'different' if reasons else 'passed')
        results.append(dict(original=raw, normalized=value, end_date_exclusive=end, status=status,
                            reasons=sorted(reasons), differences=sorted(differences), matches=matches, date_errors=errors,
                            rate_errors=rate_errors,
                            window_end_inclusive=max(window, days[-1]) if days else window))
    return results


def ledger_inputs(batch):
    """Project individual successes from the saved NAS batch; never read live state."""
    if batch.get('policy') != POLICY or not batch.get('business_day'):
        return []
    items = []
    for i, result in enumerate(batch['rows']):
        if result['status'] != 'passed':
            continue
        matches = result['matches']
        first = matches[0]
        value = result['normalized']
        segments = [segment for match in matches for segment in match['segments']]
        last_end = segments[-1]['end_date_exclusive']
        ends = [d for d in (last_end, result['end_date_exclusive']) if d]
        items.append(dict(business_day=batch['business_day'], institution_id=first['institution_match'].get('id'),
                          institution=first['institution'], product_code=first['raw']['product_code'], holder=first['raw']['holder'],
                          opening_bank=first['raw']['opening_bank'], account=value['account'], effective_date=value['effective_date'],
                          coverage_start=max(batch['window_start'], value['effective_date']),
                          rate=value['rate']['value'], end_date_exclusive=min(ends) if ends else None,
                          source_kind=batch['source_kind'], batch_id=batch['id'],
                          row_key=result.get('transaction_row_id') or str(i + 1),
                          sources=[source for segment in segments for source in segment['sources']]))
    return items
