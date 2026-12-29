import unittest
from fractions import Fraction

from scripts.nvr_alignment import alignment, parse_frames


def frames(values, start=0):
    lines = ["#tb 0: 1/1000"]
    for i, value in enumerate(values):
        pts = start + max(0, i - 1) * 40 + min(i, 1)
        lines.append(f"0, 0, {pts}, 40, 100, {value:064x}")
    return parse_frames("\n".join(lines))


class AlignmentTests(unittest.TestCase):
    def test_shift_uses_actual_pts_and_normalizes_start(self):
        a = frames(range(251), 100)
        b = frames(range(50, 301), 800)
        self.assertEqual(alignment(a, b), (50, 201, Fraction(1961, 1000)))
        self.assertEqual(alignment(b, a), (-50, 201, Fraction(-1961, 1000)))

    def test_duplicate_frames_with_unique_anchors(self):
        clip = frames([0] * 6 + list(range(12)))
        self.assertEqual(alignment(clip, clip), (0, 18, 0))

    def test_reject_ambiguous_short_and_broken_matches(self):
        for a, b in [([1]*20, [1]*20), (range(20), range(11, 31)),
                     (range(20), range(40, 60)), (range(20), [99]+list(range(1, 20))),
                     (range(20), list(range(8))+list(range(9, 20)))]:
            with self.subTest(a=a, b=b), self.assertRaises(ValueError):
                alignment(frames(a), frames(b))

    def test_invalid_frames(self):
        row = "0,0,1,0,0," + "a"*64
        for raw in ("", row, "#tb 0: 1/25\ninvalid", f"#tb 0: 1/25\n{row}\n{row}"):
            with self.assertRaises(ValueError):
                parse_frames(raw)
