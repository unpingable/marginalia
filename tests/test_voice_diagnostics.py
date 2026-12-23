"""Voice diagnostics: recurrence across voices is shown with evidence, classified by who carries it,
and never acted on. The manuscripts here are small synthetic ones built in the test."""

from __future__ import annotations

import json

import pytest

from gov_webui import voice_diagnostics as vd

FILLER = {
    "Ada": [
        "We sail at six and not a minute after.",
        "Check the lines twice before you sleep.",
        "I counted forty crates on the quay this morning.",
        "Nobody boards without the manifest signed.",
    ],
    "Bram": [
        "Could be worse, could be raining frogs, eh?",
        "My knee says storm, my knee is never wrong.",
        "Pass the bread, there's a good lad.",
        "Forty years on boats and still I hate the smell.",
    ],
    "Cleo": [
        "Is it true the harbour master keeps a parrot?",
        "I wrote it all down, every word, look!",
        "Why does nobody ever answer when I ask about the lighthouse?",
        "Can I hold the lantern this time?",
    ],
}
NARRATION = [
    "The tide went out across the flats and left the boats leaning.",
    "A gull walked the length of the rail and found nothing.",
    "By noon the fog had lifted from the outer mole.",
    "Rope lay coiled on the planks in wet grey heaps.",
]


def build(extra=(), scenes=6):
    """Three characters with their own lines plus narration, repeated over several scenes."""
    passages = []
    for scene in range(scenes):
        for name, lines in FILLER.items():
            for i, line in enumerate(lines):
                passages.append(
                    {
                        "scene": f"s{scene}",
                        "register": "dialogue",
                        "speaker": name,
                        "text": f"{line} Scene {scene} line {i}.",
                    }
                )
        for line in NARRATION:
            passages.append(
                {"scene": f"s{scene}", "register": "narration", "speaker": None, "text": line}
            )
    for index, item in enumerate(extra):
        passages.append({"scene": f"s{index % scenes}", **item})
    for index, p in enumerate(passages):
        p["id"] = f"p{index:04d}"
    return vd.Corpus.from_json({"title": "Harbour", "passages": passages})


def say(name, text, n=1):
    return [{"register": "dialogue", "speaker": name, "text": text.format(i=i)} for i in range(n)]


def lines(name, *texts):
    return [{"register": "dialogue", "speaker": name, "text": text} for text in texts]


def as_things_go():
    return lines(
        "Ada",
        "The cargo is late, as these things go.",
        "As these things go, a calm crossing.",
        "Nobody drowned, which as these things go is a triumph.",
    ) + lines(
        "Bram",
        "Soup again, as these things go.",
        "A fair wind, as these things go, and no thanks to you.",
        "As these things go I have seen worse ports.",
    )


def by_phrase(findings, key="phrase"):
    return {f[key]: f for f in findings}


def test_phrase_used_by_several_voices_is_reported_with_every_passage():
    extra = as_things_go() + [
        {
            "register": "narration",
            "speaker": None,
            "text": "The morning was quiet, as these things go.",
        }
    ]
    corpus = build(extra)
    finding = by_phrase(vd.recurring_wording(corpus))["as these things go"]
    assert finding["kind"] == "cross-voice"
    assert finding["count"] == 7
    assert {v: n["count"] for v, n in finding["voices"].items()} == {
        "Ada": 3,
        "Bram": 3,
        "narration": 1,
    }
    texts = {p.id: p.text for p in corpus.passages}
    assert len(finding["passages"]) == 7
    assert all("as these things go" in texts[pid].lower() for pid in finding["passages"])


def test_catchphrase_of_one_character_is_a_mannerism_not_a_leak():
    corpus = build(say("Bram", "Mark my words and salt them, boy {i}.", 8))
    finding = by_phrase(vd.recurring_wording(corpus))["mark my words and salt them"]
    assert finding["kind"] == "mannerism"
    assert finding["main_voice"] == "Bram"


def test_freely_used_subject_words_are_not_reported_as_shared_wording():
    extra = (
        lines(
            "Ada",
            "The winch wants oil.",
            "Who greased the winch last?",
            "Leave that winch alone.",
            "A winch is a simple thing.",
        )
        + lines(
            "Bram",
            "That winch again.",
            "I knew a winch once that killed a man.",
            "Kick the winch, it likes that.",
            "Winch trouble, is it?",
        )
        + lines(
            "Cleo",
            "Can I turn the winch?",
            "Is our winch older than me?",
            "The winch squeaks like a mouse!",
            "I oiled the winch myself.",
        )
    )
    kinds = {f["phrase"]: f["kind"] for f in vd.recurring_wording(build(extra))}
    assert "the winch" not in kinds  # an article and a noun is a word
    assert all(kind != "cross-voice" for phrase, kind in kinds.items() if "winch" in phrase)


def test_names_are_not_reported_as_shared_wording():
    extra = (
        lines("Ada", "Steer for Saint Orla Light.", "We pass Saint Orla Light at dusk.")
        + lines(
            "Bram",
            "Saint Orla Light never did me any favours.",
            "Wrecked twice under Saint Orla Light, I was.",
        )
        + lines("Cleo", "Who keeps Saint Orla Light now?", "I drew Saint Orla Light in my book!")
    )
    finding = by_phrase(vd.recurring_wording(build(extra)))["saint orla light"]
    assert finding["kind"] == "subject vocabulary"


def test_ordinary_grammar_is_not_reported():
    phrases = by_phrase(vd.recurring_wording(build()))
    assert not [p for p in phrases if set(p.split()) <= vd.FUNCTION_WORDS]


def test_shared_sentence_opener_and_adverb():
    extra = [
        s
        for name in ("Ada", "Bram", "Cleo")
        for s in say(name, "In fairness, the boat was faintly ridiculous {i}.", 3)
    ]
    corpus = build(extra)
    assert by_phrase(vd.sentence_openers(corpus), "opener")["in fairness"]["kind"] == "cross-voice"
    adverb = by_phrase(vd.recurring_adverbs(corpus), "adverb")["faintly"]
    assert adverb["voice_count"] == 3 and adverb["count"] == 9


def test_device_examples_quote_the_passage():
    extra = [
        {
            "register": "narration",
            "speaker": None,
            "text": "The kettle had opinions about the hour.",
        },
        *say("Ada", "The fog was not in a hurry, and neither am I {i}.", 2),
        *say("Cleo", "I think the lighthouse disapproved of us {i}.", 2),
        *say("Bram", "The captain had opinions about soup {i}.", 2),
    ]
    corpus = build(extra)
    device = by_phrase(vd.rhetorical_devices(corpus), "device")["personification"]
    assert device["kind"] == "cross-voice"
    assert device["count"] == 5  # the captain is a person
    texts = {p.id: p.text for p in corpus.passages}
    assert all(e["text"] in texts[e["passage"]] for e in device["examples"])


def test_distinct_voices_are_told_apart_and_identical_voices_are_not():
    distinct = vd.voice_separation(build(scenes=8), min_words=100, permutations=50)["characters"]
    assert distinct["status"] == "ok"
    assert distinct["style_only_accuracy"] >= 0.8
    assert distinct["p_value"] <= 0.05
    assert distinct["units"] == 24
    pooled = [line for lines in FILLER.values() for line in lines]
    passages = []
    for scene in range(8):
        for offset, name in enumerate(FILLER):
            for i in range(4):
                passages.append(
                    {
                        "id": f"{scene}-{name}-{i}",
                        "scene": f"s{scene}",
                        "register": "dialogue",
                        "speaker": name,
                        "text": pooled[(scene * 5 + offset * 4 + i * 7) % len(pooled)],
                    }
                )
    same = vd.voice_separation(
        vd.Corpus.from_json({"passages": passages}), min_words=100, permutations=50
    )["characters"]
    assert same["style_only_accuracy"] <= 0.6
    assert same["interval_95"][0] <= same["chance"]


def test_small_voices_are_excluded_and_named_rather_than_scored():
    corpus = build([{"register": "signage", "speaker": None, "text": "NO MOORING."}], scenes=6)
    block = vd.voice_separation(corpus, min_words=100, permutations=10)["text types"]
    assert "signage" in block["excluded_too_small"]
    tiny = vd.voice_separation(build(scenes=1), min_words=100, permutations=10)["characters"]
    assert tiny["status"] != "ok" and "style_only_accuracy" not in tiny


def test_stock_gesture_across_characters_needs_marked_passages():
    texts = (
        ("Ada", "Ada let out a breath she had been holding and reached for the chart."),
        ("Bram", "At the rail he let out a breath he had been holding."),
        ("Cleo", "Then Cleo let out a breath she had been holding, loudly."),
        ("Ada", "Only when the hatch closed did she let out a breath she had been holding."),
    )
    beats = [
        {"register": "narration", "speaker": None, "about": name, "text": text}
        for name, text in texts
    ]
    found = by_phrase(vd.shared_behaviour(build(beats)))
    gesture = next(
        f for phrase, f in found.items() if "let out a breath they had been holding" in phrase
    )
    assert gesture["voice_count"] == 3
    assert gesture["voices"]["Ada"]["count"] == 2
    unmarked = [{k: v for k, v in beat.items() if k != "about"} for beat in beats]
    assert vd.shared_behaviour(build(unmarked)) == []


def test_overlapping_wordings_are_listed_once_with_their_variants():
    extra = (
        lines(
            "Ada",
            "Well, as these things go, fine.",
            "Late, as these things go, and wet.",
            "Cold as these things go, mind.",
        )
        + lines(
            "Bram",
            "Soup, as these things go.",
            "Not bad as these things go, mind.",
            "As these things go, aye.",
        )
        + lines("Cleo", "Is it nice, as these things go, mind?", "Wet as these things go, mind!")
    )
    found = [f for f in vd.recurring_wording(build(extra)) if "these things" in f["phrase"]]
    assert [f["phrase"] for f in found] == ["as these things go"]
    assert "as these things go mind" in found[0].get("variants", [])


def test_possessive_names_are_neutralised_in_behaviour():
    texts = (
        ("Ada", "Ada's jaw tightened at the sight of the chart."),
        ("Bram", "Bram's jaw tightened and he spat."),
        ("Cleo", "Her jaw tightened, which was new."),
    )
    beats = [
        {"register": "narration", "speaker": None, "about": name, "text": text}
        for name, text in texts
    ]
    found = by_phrase(vd.shared_behaviour(build(beats)))
    assert found["their jaw tightened"]["voice_count"] == 3


def test_dismissal_keeps_the_evidence_and_changes_only_the_count():
    corpus = build(as_things_go())
    before = vd.diagnose(corpus)
    target = by_phrase(before["wording"])["as these things go"]
    after = vd.diagnose(corpus, dismissals={target["id"]: {"note": "family saying"}})
    again = by_phrase(after["wording"])["as these things go"]
    assert again["dismissed"] == {"note": "family saying"}
    assert again["passages"] == target["passages"]
    assert after["summary"]["cross_voice_open"] == before["summary"]["cross_voice_open"] - 1
    assert after["summary"]["cross_voice_dismissed"] == 1
    assert vd.diagnose(corpus)["wording"] == before["wording"]  # same text, same ids, same findings


def test_diagnosis_does_not_alter_the_manuscript():
    corpus = build(as_things_go())
    snapshot = [(p.id, p.text) for p in corpus.passages]
    vd.render_markdown(corpus, vd.diagnose(corpus))
    vd.render_html(corpus, vd.diagnose(corpus))
    assert [(p.id, p.text) for p in corpus.passages] == snapshot


def test_model_observation_is_kept_only_when_its_quotes_are_real():
    corpus = build(
        say("Ada", "The fog was not in a hurry {i}.", 1)
        + say("Bram", "That stove holds a grudge {i}.", 1)
    )
    ids = {p.text: p.id for p in corpus.passages}
    real = [
        {"passage": ids["The fog was not in a hurry 0."], "quote": "fog was not in a hurry"},
        {"passage": ids["That stove holds a grudge 0."], "quote": "stove holds a grudge"},
    ]
    reply = json.dumps(
        [
            {"habit": "objects with attitudes", "examples": real},
            {
                "habit": "invented",
                "examples": [
                    {"passage": real[0]["passage"], "quote": "the sea wept openly"},
                    {"passage": "p9999", "quote": "anything"},
                ],
            },
            {"habit": "one voice only", "examples": [real[0], real[0]]},
        ]
    )
    kept = vd.model_observations(corpus, lambda prompt: "Here you go:\n" + reply)
    assert [o["habit"] for o in kept] == ["objects with attitudes"]
    assert kept[0]["source"].startswith("model observation")
    assert vd.model_observations(corpus, lambda prompt: "I could not find any.") == []
    report = vd.diagnose(corpus, observations=kept)
    assert report["model_observations"] == kept
    assert (
        report["summary"]["cross_voice_open"] == vd.diagnose(corpus)["summary"]["cross_voice_open"]
    )


def test_blind_items_hide_names_and_keep_the_key_apart():
    corpus = build(
        say("Ada", "Tell Bram that Cleo and I will mind the boat tonight, all of it {i}.", 3)
    )
    items = vd.attribution_items(corpus, per_voice=30, min_words=6)
    assert {i["answer"] for i in items} == set(FILLER)
    assert not any(name in i["text"] for i in items for name in FILLER)


def test_text_manuscript_attributes_only_tagged_speech():
    text = (
        '# One\n\n"We sail at six," said Ada. She did not look up.\n\n"Could be worse."\n\n'
        "> HARBOUR OFFICE. NO DOGS.\n\n# Two\n\nThe tide went out across the flats.\n"
    )
    corpus = vd.corpus_from_text(text, ["Ada", "Bram"])
    got = [(p.scene, p.register, p.speaker) for p in corpus.passages]
    assert ("s02", "dialogue", "Ada") in got
    assert ("s02", "dialogue", None) in got  # untagged speech is left unattributed, not guessed
    assert ("s02", "signage", None) in got
    assert got[-1] == ("s03", "narration", None)
    assert [p.carrier for p in corpus.passages if p.register == "dialogue"] == ["Ada", vd.UNKNOWN]


def test_command_writes_three_reports_and_respects_dismissals(tmp_path, capsys):
    corpus = build(as_things_go())
    source = tmp_path / "m.json"
    source.write_text(
        json.dumps(
            {
                "title": "Harbour",
                "passages": [
                    {
                        "id": p.id,
                        "scene": p.scene,
                        "register": p.register,
                        "speaker": p.speaker,
                        "text": p.text,
                    }
                    for p in corpus.passages
                ],
            }
        )
    )
    assert vd.main([str(source), "--out", str(tmp_path / "a")]) == 0
    report = json.loads((tmp_path / "a" / "report.json").read_text())
    assert report["schema"] == "marginalia.voice-diagnostics.v1"
    target = by_phrase(report["wording"])["as these things go"]
    page = (tmp_path / "a" / "report.html").read_text()
    assert target["id"] in page and "as these things go" in page and "intentional" in page
    assert "<script src" not in page and "http" not in page  # self-contained, nothing fetched
    assert "as these things go" in (tmp_path / "a" / "report.md").read_text()
    dismissals = tmp_path / "d.json"
    dismissals.write_text(json.dumps({target["id"]: {"note": "meant"}}))
    assert (
        vd.main([str(source), "--dismissals", str(dismissals), "--out", str(tmp_path / "b")]) == 0
    )
    assert "(dismissed)" in (tmp_path / "b" / "report.md").read_text()
    assert source.read_text() == json.dumps(json.loads(source.read_text()))  # input untouched
    capsys.readouterr()


def test_unknown_register_is_refused():
    with pytest.raises(ValueError, match="unknown register"):
        vd.Corpus.from_json({"passages": [{"register": "telepathy", "text": "x"}]})
