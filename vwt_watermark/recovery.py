"""Bounded legacy-word recovery for offline research only; no production hooks."""
from itertools import combinations
import math
from numbers import Real

from .payload import decode_checked_word

RECOVERY_METHOD = 'legacy-word-soft16-flip3-research-v1'
DEFAULT_RECOVERY_AGREEMENT_PERCENT = 80
RECOVERY_AGREEMENT_CHOICES = (75, DEFAULT_RECOVERY_AGREEMENT_PERCENT)


def recover_legacy_scores(scores):
    """Try at most three flips among sixteen weakest of 64 aggregated scores.

    No expected identifier is accepted. All searched candidates must pass the
    existing checksum; this check does not authenticate an identity. Selection
    by score magnitude is heuristic, not a calibrated probability.
    """
    if not isinstance(scores, (list, tuple)) or len(scores) != 64:
        raise ValueError('Expected 64 finite aggregated legacy scores.')
    values = []
    for value in scores:
        try:
            if isinstance(value, bool) or not isinstance(value, Real):
                raise ValueError('Scores must be finite numbers, not booleans.')
            number = float(value)
            if not math.isfinite(number):
                raise ValueError('Scores must be finite.')
        except OverflowError as error:
            raise ValueError('Score outside finite float range.') from error
        values.append(number)
    word = 0
    for value in values:
        word = (word << 1) | int(value > 0)
    result = dict(method=RECOVERY_METHOD, research_only=True,
                  mode='original', max_attempts=697, attempts=1, weak_positions=[], candidates=[])
    identifier = decode_checked_word(word.to_bytes(8, 'big'))
    if identifier is not None:
        result['candidates'].append(dict(trace_id=identifier.hex(), flipped_positions=[]))
        return result
    positions = sorted(range(64), key=lambda i:(abs(values[i]), i))[:16]
    result.update(mode='bounded_search', weak_positions=positions)
    for count in (1, 2, 3):
        for selected in combinations(positions, count):
            hypothesis = word
            for position in selected:
                hypothesis ^= 1 << (63-position)
            result['attempts'] += 1
            identifier = decode_checked_word(hypothesis.to_bytes(8, 'big'))
            if identifier is not None:
                result['candidates'].append(dict(trace_id=identifier.hex(), flipped_positions=list(selected)))
    return result
