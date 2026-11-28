from types import SimpleNamespace
import unittest

from transcripts import _gigaam_words, normalize


class GigaamTimingTest(unittest.TestCase):
    def test_combines_token_spans_into_clickable_words(self):
        segment = SimpleNamespace(
            start=12.0, end=13.0, text="Есть интернет?",
            tokens=[" Есть", " ин", "тер", "нет", "?"],
            timestamps=[0.08, 0.32, 0.48, 0.60, 0.72],
        )
        words = _gigaam_words(segment)
        reply = normalize([{
            "role": "client", "start": segment.start, "end": segment.end,
            "text": segment.text, "words": words,
        }])[0]
        self.assertEqual(reply["words"], [
            {"text": "Есть", "start": 12.08, "end": 12.12},
            {"text": "интернет?", "start": 12.32, "end": 12.76},
        ])

    def test_keeps_segment_timing_when_token_text_does_not_align(self):
        segment = SimpleNamespace(
            start=12.0, end=13.0, text="Интернет.",
            tokens=[" Интернет"], timestamps=[0.12],
        )
        self.assertEqual(_gigaam_words(segment), [])
