"""Rank existing branch names for manual disambiguation of investment labels."""
from collections import Counter, defaultdict
from functools import lru_cache
from math import log, sqrt
import re
import unicodedata

from .rate_operations_files import PUBLIC_ALIASES


def _features(label):
    text = unicodedata.normalize('NFKC', label).casefold()
    for short, full in PUBLIC_ALIASES.items():
        if short in text and full not in text:
            text = text.replace(short, full)
    text = re.sub(r'同业存款|活期存款|银行存款|人民币|[\W\d_]+', '', text)
    return Counter(text[pos:pos+size] for size in (2, 3) for pos in range(len(text)-size+1))


@lru_cache(maxsize=4)
def _index(names):
    samples = {name: _features(name) for name in names}
    df = Counter(token for tokens in samples.values() for token in tokens)
    idf = {token: 1 + log((1+len(names))/(1+freq)) for token, freq in df.items()}
    postings = defaultdict(list)
    for name, tokens in samples.items():
        weighted = {token: (1+log(n))*idf[token] for token, n in tokens.items()}
        norm = sqrt(sum(w*w for w in weighted.values())) or 1
        for token, w in weighted.items():
            postings[token].append((name,w/norm))
    return idf, postings


def suggest_banks(raw_name, known_specific_banks):
    """Return a shortlist only; similarity never supplies an account identity or posting."""
    if not isinstance(raw_name, str) or not raw_name.strip():
        return []
    names = tuple(sorted({name for name in known_specific_banks if isinstance(name,str) and name.strip()}))
    if not names:
        return []
    idf, postings = _index(names)
    scores = defaultdict(float)
    weights = {token:(1+log(n))*idf.get(token,1) for token,n in _features(raw_name[:500]).items()}
    norm = sqrt(sum(w*w for w in weights.values())) or 1
    for token, w in weights.items():
        for name, normalized in postings.get(token, ()):
            scores[name] += w * normalized / norm
    return [name for name, score in sorted(scores.items(),key=lambda item:(-item[1],item[0]))
            if score >= .25][:3]
