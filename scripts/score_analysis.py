"""Offline diagnostics for legacy 4x64 message scores; never decode candidates."""
import math
from numbers import Real


def _bursts(positions):
    bursts = []
    for position in positions:
        if bursts and position == bursts[-1]['start']+bursts[-1]['length']:
            bursts[-1]['length'] += 1
        else:
            bursts.append({'start': position, 'length': 1})
    return bursts


def analyze_window_scores(scores, expected_packet=None):
    """Analyze nonempty N x 256 lists/tuples, with optional repeated 32-byte truth.

    Means are recomputed in Python double precision. Near-zero signs can differ
    from Torch float32; the real extractor's separately captured decision wins.
    Expected bits affect only post-read error counts, never averaging or voting.
    """
    if not isinstance(scores, (list, tuple)) or not scores:
        raise ValueError('Expected nonempty N x 256 score lists or tuples.')
    rows = []
    for row in scores:
        if not isinstance(row, (list, tuple)) or len(row) != 256:
            raise ValueError('Each score row must contain 256 finite numbers.')
        values = []
        for value in row:
            try:
                if isinstance(value, bool) or not isinstance(value, Real):
                    raise ValueError('Scores must be finite numbers, not booleans.')
                number = float(value)
                if not math.isfinite(number):
                    raise ValueError('Scores must be finite.')
            except OverflowError as error:
                raise ValueError('Score is outside finite float range.') from error
            values.append(number)
        rows.append(values)
    if expected_packet is not None:
        if (not isinstance(expected_packet, bytes) or len(expected_packet) != 32
                or expected_packet != expected_packet[:8]*4):
            raise ValueError('Expected a 32-byte packet containing four identical 64-bit words.')

    n = len(rows)
    # Divide before summing to avoid overflow on finite same-sign input values.
    means = [math.fsum(row[i]/n for row in rows) for i in range(256)]
    voted = [math.fsum(means[copy*64+i]/4 for copy in range(4)) for i in range(64)]
    bits = [value > 0 for value in means]
    voted_bits = [value > 0 for value in voted]
    result = dict(schema_version=1, layout='legacy-repeat-4x64',
                  arithmetic='python-float64-recomputed-not-extractor-decision', sample_count=n,
                  averaged_scores=means, voted_scores=voted,
                  repeat_agreement=sum(bit==voted_bits[i%64] for i,bit in enumerate(bits))/256,
                  mean_absolute_score=math.fsum(abs(value)/256 for value in means),
                  minimum_absolute_voted_score=min(abs(value) for value in voted), errors=None)
    if expected_packet is not None:
        expected = [bool(byte & (1 << bit)) for byte in expected_packet for bit in range(7,-1,-1)]
        raw_errors = [i for i in range(256) if bits[i] != expected[i]]
        word_errors = [i for i in range(64) if voted_bits[i] != expected[i]]
        result['errors'] = dict(raw_bit_errors=len(raw_errors), raw_error_positions=raw_errors,
            raw_error_byte_positions=sorted({i//8 for i in raw_errors}),
            raw_error_bursts=_bursts(raw_errors),
            per_copy_bit_errors=[sum(copy*64<=i<(copy+1)*64 for i in raw_errors) for copy in range(4)],
            voted_bit_errors=len(word_errors), voted_error_positions=word_errors,
            voted_error_bursts=_bursts(word_errors),
            identifier_bit_errors=sum(i<32 for i in word_errors),
            checksum_bit_errors=sum(i>=32 for i in word_errors))
    return result
