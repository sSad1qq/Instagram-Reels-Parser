"""Недоверенные ответы и входы. Без подключения Codex и обращения к секретам."""

import json
import unittest
from dataclasses import asdict, replace

from reels.adapters.codex.contract import INTERACTION_SCHEMA, SCHEMA, validate
from reels.application.collector import Artifact
from reels.application.judge import Candidate, InteractionVerdict, InvalidAnswer
from reels.application.media import Segment, Transcript
from reels.domain.preferences import InteractionGuide

QUOTE = Segment(10, 620, "Здесь две фигуры.")
CANDIDATE = Candidate(
    "ABc",
    (Artifact(1, 200, 1, "f" * 64),),
    Transcript("speech", (QUOTE,)),
    "Подпись",
    [],
    [],
)


def answer(**changes: object) -> bytes:
    data = {
        "reel_code": "ABc",
        "decision": "подходит",
        "reason": "В кадре есть две фигуры.",
        "frames": [{"number": 1, "time_ms": 200}],
        "quotes": [asdict(QUOTE)],
        "missing": [],
    }
    return json.dumps({**data, **changes}).encode()


class ContractTests(unittest.TestCase):
    def test_english_focus_needs_original_spoken_words_and_visual_evidence(self) -> None:
        focused = replace(CANDIDATE, guide=InteractionGuide(4, 3, 2, 1))
        quote = replace(QUOTE, text="Do you like it? Yes, I do!")
        english = replace(focused, english_only=True, speech=Transcript("speech", (quote,)))
        self.assertNotIn("spoken_language", json.loads(focused.payload()))
        self.assertEqual(json.loads(english.payload())["spoken_language"], "en")
        self.assertNotEqual(
            english.spec("key", 1, 2, "one"),
            replace(english, english_only=False).spec("key", 1, 2, "one"),
        )
        for kind in ("dialogue", "exchange"):
            raw = answer(interaction=kind, adult_flirt=False, quotes=[asdict(quote)])
            self.assertEqual(validate(raw, english).decision, "подходит")
            variations: tuple[dict[str, object], ...] = (
                {"frames": []},
                {"quotes": []},
                {"quotes": [asdict(QUOTE)]},
            )
            for changes in variations:
                with self.assertRaises(InvalidAnswer):
                    validate(json.dumps({**json.loads(raw), **changes}).encode(), english)
        for text in (
            "А вы давно знакомы?",
            "Спасибо!",
            "Thanks for watching!",
            "Thank you.",
            "¿Cómo estás amigo?",
            "hey hey hey",
        ):
            short = replace(quote, text=text)
            raw = answer(interaction="dialogue", adult_flirt=False, quotes=[asdict(short)])
            with self.subTest(text=text), self.assertRaises(InvalidAnswer):
                validate(raw, replace(english, speech=Transcript("speech", (short,))))

    def test_interaction_requires_evidence_and_does_not_require_flirting(self) -> None:
        guide = InteractionGuide(4, 3, 2, 1)
        focused = replace(CANDIDATE, guide=guide)
        self.assertEqual(json.loads(focused.payload())["interaction_profile"], asdict(guide))
        self.assertNotEqual(focused.spec("k", 7, 3, "one"), CANDIDATE.spec("k", 7, 3, "one"))
        dialogue = answer(interaction="dialogue", adult_flirt=False, frames=[])
        result = validate(dialogue, focused)
        self.assertIsInstance(result, InteractionVerdict)
        self.assertEqual(list(asdict(result)), INTERACTION_SCHEMA["required"])
        self.assertEqual(result.decision, "подходит")
        exchange = answer(interaction="exchange", adult_flirt=True, quotes=[])
        silent = replace(focused, speech=Transcript("no_speech"))
        self.assertEqual(validate(exchange, silent).decision, "подходит")
        review = answer(
            interaction="unclear", adult_flirt=False, decision="на проверку", missing=["Ответ"]
        )
        self.assertEqual(validate(review, focused).decision, "на проверку")
        no = answer(interaction="absent", adult_flirt=False, decision="мимо")
        self.assertEqual(validate(no, focused).decision, "мимо")
        with self.assertRaises(InvalidAnswer):
            validate(dialogue, CANDIDATE)
        for raw in (
            answer(),
            answer(interaction="absent", adult_flirt=True),
            answer(interaction="unclear", adult_flirt=False),
            answer(interaction="exchange", adult_flirt=False, frames=[]),
            answer(interaction="dialogue", adult_flirt=1),
            answer(interaction="absent", adult_flirt=True, decision="мимо"),
            answer(interaction="unknown", adult_flirt=False),
        ):
            with self.subTest(raw=raw), self.assertRaises(InvalidAnswer):
                validate(raw, focused)

    def test_schema_and_exact_evidence(self) -> None:
        result = validate(answer(), CANDIDATE)
        self.assertEqual(list(asdict(result)), SCHEMA["required"])
        self.assertEqual(result.quotes, (QUOTE,))
        self.assertEqual(result.frames[0].number, 1)
        self.assertEqual(validate(answer(frames=[], decision="мимо"), CANDIDATE).decision, "мимо")
        missing = answer(decision="на проверку", frames=[], quotes=[], missing=["Нужен звук"])
        self.assertEqual(validate(missing, CANDIDATE).missing, ("Нужен звук",))

    def test_json_requires_one_strict_object(self) -> None:
        obj = json.loads(answer())
        del obj["reason"]
        for raw in (
            b"{",
            b"[]",
            b"null",
            b"\xff",
            b"[" * 2000,
            b" " * 33000 + answer(),
            answer() + answer(),
            b'{"reel_code":"Other",' + answer()[1:],
            json.dumps(obj).encode(),
            answer(url="https://example.invalid"),
            answer(decision="yes"),
            answer(reason=" "),
            answer(reason="я" * 401),
            answer(reason="t.me/user"),
            answer(reason="a\nb"),
            answer(reason=None),
            answer(reason="\udc00"),
            answer(missing="нет"),
            answer(missing=[{}]),
            answer(missing=[""] * 11),
            answer(frames=None),
            answer(quotes={}),
        ):
            with self.subTest(raw=raw[:90]), self.assertRaises(InvalidAnswer):
                validate(raw, CANDIDATE)

    def test_cannot_invent_evidence_or_swap_reels(self) -> None:
        for raw in (
            answer(reel_code="abc"),
            answer(frames=[], quotes=[]),
            answer(decision="на проверку", missing=[]),
            answer(frames=[{"number": 2, "time_ms": 200}]),
            answer(frames=[{"number": 1, "time_ms": 201}]),
            answer(frames=[{"number": True, "time_ms": 200}]),
            answer(frames=[{"number": 1, "time_ms": 200.0}]),
            answer(frames=[{"number": 1, "time_ms": 200, "url": "a"}]),
            answer(quotes=[asdict(QUOTE)] * 2),
            answer(quotes=[asdict(replace(QUOTE, start_ms=11))]),
            answer(quotes=[asdict(replace(QUOTE, text="Здесь три фигуры."))]),
        ):
            with self.subTest(raw=raw), self.assertRaises(InvalidAnswer):
                validate(raw, CANDIDATE)
        with self.assertRaises(InvalidAnswer):
            validate(answer(), replace(CANDIDATE, speech=Transcript("silence")))

    def test_cache_depends_on_actual_inputs_and_config(self) -> None:
        base = CANDIDATE.spec("k", 7, 3, "one")
        self.assertEqual(base, CANDIDATE.spec("k", 7, 3, "one"))
        other = replace(CANDIDATE.frames[0], checksum="0" * 64)
        for spec in (
            CANDIDATE.spec("k", 7, 3, "two"),
            CANDIDATE.spec("k", 8, 3, "one"),
            CANDIDATE.spec("k", 7, 4, "one"),
            replace(CANDIDATE, frames=(other,)).spec("k", 7, 3, "one"),
            replace(CANDIDATE, caption="Другая").spec("k", 7, 3, "one"),
        ):
            self.assertNotEqual(base, spec)
        self.assertNotIn("Подпись", str(base))
        self.assertNotIn("фигуры", str(base))
