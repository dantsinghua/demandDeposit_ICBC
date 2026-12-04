"""Presentation-only deposit bank names. Identity matching always uses full source values."""
import re
from .rate_domain import bank_key
from .rate_operations_files import PUBLIC_ALIASES

KEYS = ('subject', 'first_level', 'branch')
# In condensed branch names these tokens have an unambiguous first-level designation.
REGIONS = ('北京','天津','上海','重庆','深圳','大连','宁波','厦门','青岛','浙江','江苏','山东','广东',
           '河北','山西','辽宁','吉林','黑龙江','安徽','福建','江西','河南','湖北','湖南','海南',
           '四川','贵州','云南','陕西','甘肃','青海','内蒙古','广西','西藏','宁夏','新疆')


def validate_parts(parts):
    if parts is None:
        return None
    if not isinstance(parts, dict) or set(parts) != set(KEYS):
        raise ValueError('银行简称请填写主体、一级行、具体支行，或全部清空')
    result = {}
    for key in KEYS:
        value = parts[key]
        if not isinstance(value, str) or not re.fullmatch(r'[\w\u3400-\u9fff·-]{1,24}', value.strip()):
            raise ValueError('银行简称的每一层须为 1 至 24 个字，不可包含分隔符')
        result[key] = value.strip()
    return result


def automatic(full):
    value = bank_key(full)
    for short, legal in PUBLIC_ALIASES.items():
        for prefix in (bank_key(legal), short):
            if not value.startswith(prefix):
                continue
            path = value[len(prefix):]
            if not path.endswith('支行'):
                continue
            stem = path[:-2]
            region, delim, branch = stem.partition('分行')
            if not delim:
                region = next((r for r in REGIONS if stem.startswith(r)), '')
                branch = stem[len(region):].removeprefix('市').removeprefix('省') if region else ''
            region = region.removesuffix('市').removesuffix('省')
            if region and branch and '支行' not in branch and '分行' not in branch:
                return dict(subject=short, first_level=region, branch=branch)
    return None


def presentation(full, configured=None):
    parts = configured or automatic(full)
    return dict(institution_full=full, institution_short_parts=parts,
                institution_short_source='人工配置' if configured else '规则' if parts else '待补简称',
                institution_display='／'.join(parts[k] for k in KEYS) if parts else full)
