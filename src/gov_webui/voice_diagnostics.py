"""Manuscript-wide voice diagnostics.

An opt-in, read-only pass over a whole manuscript that shows where the same wording or the same rhetorical
habit recurs across characters and text types, and how separable the voices are. It reports evidence with
passage references and sample sizes. It never rewrites anything and has no opinion about what good prose is:
recurrence may be a motif, a shared register or the author's own style, and the author can dismiss a finding.

Everything here is deterministic and uses the standard library only. Interpretation that needs a reader
(open-ended rhetorical habits, blind attribution by a model) is optional and kept separate: see
model_observations(), whose output is admitted only when each quoted example is found verbatim in the passage
it cites.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import math
import random
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REGISTERS = ("dialogue", "interior", "narration", "signage", "institutional")
VOICED = ("dialogue", "interior")
UNKNOWN = "(unattributed)"
FINDING_SECTIONS = ("wording", "openers", "adverbs", "devices", "behaviour")

_APOSTROPHE = str.maketrans("’", "'")
_WORD = re.compile(r"[a-z]+(?:['’][a-z]+)*")
_SENTENCE = re.compile(r"[^.!?…]+[.!?…]*")

FUNCTION_WORDS = frozenset(
    """a about above after again against all almost also although always am among an and another any anyone
    anything are aren't around as at away back be because been before being below between both but by can
    can't cannot could couldn't did didn't do does doesn't doing don't done down each either else enough even
    ever every everyone everything few for from had hadn't has hasn't have haven't having he he'd he'll he's
    her here hers herself him himself his how however i i'd i'll i'm i've if in into is isn't it it's its
    itself just least less let like may maybe me might mine more most much must my myself neither never no
    nobody none nor not nothing now of off often on once one only or other others ought our ours out over
    own perhaps quite rather really same shall she she'd she'll she's should shouldn't since so some someone
    something still such than that that's the their theirs them themselves then there there's these they
    they'd they'll they're they've this those though through to too toward towards under until up upon us
    very was wasn't we we'd we'll we're we've well were weren't what what's whatever when where whether which
    while who whom whose why will with within without won't would wouldn't yet you you'd you'll you're you've
    your yours yourself""".split()
)

# Things that are not people. Used only to recognise attitudes and moods attributed to objects and weather.
INANIMATE = frozenset(
    """air alarm afternoon armchair attic balcony bed bell bench bicycle boat boiler book boiler bottle box
    breeze bridge building bus cabinet candle car carpet ceiling chair chimney church city clock cloud clouds
    coat coffee computer corridor cup curtain curtains darkness dawn day desk dishwasher door doorbell
    doorway drawer dusk dust echo elevator engine evening fan fence field fire floor floorboards fog fridge
    frost furnace garden gate generator hall hallway harbour harbor heater hill house hour ice kettle key
    kitchen ladder lamp lane lift light lights lock machine mirror mist moon morning mountain night noise
    office oven paint paper path pavement phone photocopier pipe pipes plumbing printer radiator radio rain
    river road roof room sea shadow shop silence sink sky smoke snow sofa stairs staircase station stove
    street sun table tap tea telephone television thermostat tide town tractor train tree trees truck van
    village wall wallpaper water weather wind window windows winter summer spring autumn year building
    typewriter engine signal lighthouse ledger kiln loom press scale scales anvil forge bellows""".split()
)
_ATTITUDE_NOUNS = (
    "opinion|opinions|view|views|feelings|ideas|thoughts|doubts|reservations|plans|intentions|ambitions|"
    "objections|preferences|standards|principles|grudge|grudges|priorities|agenda|misgivings|patience|"
    "interest|sympathy|sense of humour|sense of humor|sense of occasion|sense of timing|say|mind of its own"
)
_ATTITUDE_VERBS = (
    "disagreed|agreed|approved|disapproved|sulked|sighed|considered|reconsidered|decided|refused|declined|"
    "objected|complained|protested|minded|cared|knew|wanted|pretended|hesitated|insisted|relented|"
    "gave up|took offence|took offense|took its time|thought better|thought about it|had other ideas|"
    "was not in a hurry|was in no hurry|wasn't in a hurry|made its feelings known|kept its own counsel|"
    "minded its own business|did not care|didn't care|did not mind|didn't mind|was having none of it"
)
_MOOD_ADJECTIVES = (
    "tired|bored|unimpressed|indifferent|patient|impatient|sulking|sulky|smug|offended|embarrassed|"
    "apologetic|unapologetic|reluctant|resentful|disappointed|unconvinced|sceptical|skeptical|undecided|"
    "noncommittal|thoughtful|optimistic|pessimistic|judgmental|judgemental|opinionated|in a mood"
)
_MENTAL_VERBS = (
    "accept|admit|approve|argue|believe|blame|care|confess|decide|decline|deny|disapprove|discuss|doubt|"
    "expect|forget|forgive|hope|intend|judge|know|listen|mean|mind|notice|object|pretend|prefer|promise|"
    "refuse|regret|remember|resent|resign|respect|retire|suspect|sulk|think|trust|understand|want|wish|worry"
)
_NP = r"\b(?:the|that|this|its|his|her|their|our|my|a|an)\s+(?:[a-z'’-]+\s+){0,2}?(?P<head>[a-z'’-]+)\s+"
DEVICES: dict[str, tuple[str, list[re.Pattern[str]]]] = {
    "personification": (
        "An attitude, opinion or mood attributed to an object, a place or the weather.",
        [
            re.compile(
                _NP
                + r"(?:had|has|held|kept|offered|expressed|was of|did not have|didn't have|had no|"
                r"has no|had its own|has its own|had strong|had firm)\s+(?:[a-z'’-]+\s+){0,3}?"
                rf"(?:{_ATTITUDE_NOUNS})\b",
                re.I,
            ),
            re.compile(_NP + rf"(?:{_ATTITUDE_VERBS})\b", re.I),
            re.compile(
                _NP
                + r"(?:(?:has|had|have|is|was|will|would|does|did|do|could|can|may|might|seems to|seemed to|"
                r"appeared to|appears to|tends to|likes to|liked to)\s+)?(?:not\s+|never\s+|rather\s+|"
                rf"already\s+|still\s+|, i think, )?(?:{_MENTAL_VERBS})(?:s|es|d|ed|ing|n|en)?\b",
                re.I,
            ),
            re.compile(
                _NP + r"(?:was|is|seemed|seems|looked|looks|sounded|sounds|remained|remains)\s+"
                rf"(?:[a-z'’-]+\s+){{0,1}}?(?:{_MOOD_ADJECTIVES})\b",
                re.I,
            ),
        ],
    ),
    "hedged understatement": (
        "A statement undercut or cooled by a qualifying aside.",
        [
            re.compile(p, re.I)
            for p in (
                r"\bwhich (?:was|is) (?:one|a|another) way of\b",
                r"\bwhich (?:was|is) to say\b",
                r"\bnot,? exactly\b",
                r"\bnot,? strictly speaking\b",
                r"\bto put it (?:mildly|kindly|politely)\b",
                r"\bsomething of an?\b",
                r"\bin the (?:loosest|technical|narrow|strict) sense\b",
                r"\bas (?:these|such) things go\b",
                r"\bfor a given value of\b",
                r"\bif you could call it that\b",
                r"\bso to speak\b",
                r"\bin a manner of speaking\b",
                r"\bless than (?:ideal|thrilled|delighted)\b",
                r"\bnot (?:entirely|wholly|strictly|altogether) (?:un)?[a-z]+\b",
                r"\bmore or less\b",
                r"\bwhich (?:was|is|were) (?:not nothing|something)\b",
                r"\b(?:was|is|were) not nothing\b",
                r"\bone could argue\b",
                r"\barguably\b",
                r"\bfor what (?:it was|it's|it is) worth\b",
            )
        ],
    ),
    "list of three": (
        "Three parallel terms, the third often turning or deflating the first two.",
        [
            re.compile(
                r"\b[a-z'’-]+, [a-z'’-]+,? and (?:(?:a little|a bit|rather|entirely|fully|quite|faintly|beyond|not|"
                r"only|very|slightly|completely|mostly|largely|almost) )?[a-z'’-]+(?: [a-z'’-]+)?(?=[.!?;]|$)",
                re.I,
            )
        ],
    ),
    "self-correction": (
        "A statement immediately revised by its speaker.",
        [
            re.compile(p, re.I)
            for p in (
                r"\bor rather\b",
                r"\bor,? at least\b",
                r"[—–-]\s*well,? not\b",
                r"\bno,? that(?:'s| is) not (?:quite )?(?:right|true|fair)\b",
                r"\bthat is,\b",
                r"\bwell,? (?:not|almost|nearly)\b",
            )
        ],
    ),
    "maxim": (
        "A general pronouncement about how things are.",
        [
            re.compile(p, re.I)
            for p in (
                r"\bthe (?:thing|trouble|problem|trick) (?:about|with) [^.!?]{2,40}? (?:is|was)\b",
                r"\bthere (?:is|are|was|were) (?:two|three) kinds of\b",
                r"\bthere is a (?:kind|sort) of [a-z]+ that\b",
                r"\b(?:people|folk|men|women) (?:always|never) [a-z]+\b",
                r"\bthat(?:'s| is) the (?:thing|trouble) (?:about|with)\b",
            )
        ],
    ),
}


@dataclass(frozen=True)
class Passage:
    id: str
    scene: str
    register: str
    speaker: str | None
    text: str
    about: str | None = (
        None  # for narration: the one character whose behaviour the passage describes
    )

    @property
    def carrier(self) -> str:
        """The voice this passage belongs to: a character for speech and thought, otherwise the text type."""
        if self.register in VOICED:
            return self.speaker or UNKNOWN
        return self.register


@dataclass
class Corpus:
    title: str
    passages: list[Passage]
    characters: list[str] = field(default_factory=list)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Corpus:
        passages = []
        for index, item in enumerate(data.get("passages") or []):
            register = item.get("register") or "narration"
            if register not in REGISTERS:
                raise ValueError(f"passage {item.get('id', index)}: unknown register {register!r}")
            passages.append(
                Passage(
                    str(item.get("id") or f"p{index + 1:04d}"),
                    str(item.get("scene") or "s01"),
                    register,
                    (item.get("speaker") or None),
                    str(item.get("text") or ""),
                    (item.get("about") or None),
                )
            )
        names = [c["name"] if isinstance(c, dict) else str(c) for c in data.get("characters") or []]
        return cls(str(data.get("title") or data.get("id") or "Untitled"), passages, names)


def tokens(text: str) -> list[str]:
    return [w.translate(_APOSTROPHE) for w in _WORD.findall(text.lower())]


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE.findall(text) if _WORD.search(s.lower())]


def finding_id(kind: str, key: str) -> str:
    return hashlib.sha256(f"{kind}\x00{key}".encode()).hexdigest()[:12]


def _carrier_sizes(corpus: Corpus) -> dict[str, dict[str, int]]:
    sizes: dict[str, dict[str, int]] = defaultdict(
        lambda: {"passages": 0, "tokens": 0, "scenes": 0}
    )
    scenes: dict[str, set[str]] = defaultdict(set)
    for p in corpus.passages:
        sizes[p.carrier]["passages"] += 1
        sizes[p.carrier]["tokens"] += len(tokens(p.text))
        scenes[p.carrier].add(p.scene)
    for carrier, seen in scenes.items():
        sizes[carrier]["scenes"] = len(seen)
    return dict(sizes)


# ---- recurring wording -----------------------------------------------------------------------------


def _phrase_table(
    corpus: Corpus, max_n: int
) -> tuple[dict[tuple[str, ...], list[tuple[str, str]]], Counter[str]]:
    table: dict[tuple[str, ...], list[tuple[str, str]]] = defaultdict(list)
    unigrams: Counter[str] = Counter()
    for p in corpus.passages:
        for sentence in sentences(p.text):
            words = tokens(sentence)
            unigrams.update(words)
            for n in range(2, max_n + 1):
                for i in range(len(words) - n + 1):
                    table[tuple(words[i : i + n])].append((p.id, p.carrier))
    return table, unigrams


def _mostly_a_name(corpus: Corpus, phrase: str, count: int) -> bool:
    """True when the phrase is written with capitals inside sentences: a place, a title, a named thing."""
    pattern = re.compile(
        r"(?<![A-Za-z])" + r"[\s,-]+".join(re.escape(w) for w in phrase.split()) + r"(?![A-Za-z])",
        re.I,
    )
    named = 0
    for p in corpus.passages:
        for match in pattern.finditer(p.text.translate(_APOSTROPHE)):
            words = [
                w for w in re.split(r"[\s,-]+", match.group(0)) if w.lower() not in FUNCTION_WORDS
            ]
            starts_sentence = (
                match.start() == 0 or p.text[: match.start()].rstrip()[-1:] in '.!?…:"“'
            )
            capitals = [w[:1].isupper() for w in words]
            named += (
                bool(words)
                and all(capitals[1:] if starts_sentence and len(words) > 1 else capitals)
                and not (starts_sentence and len(words) == 1)
            )
    return named >= 0.8 * count


def _boundness(gram: tuple[str, ...], count: int, unigrams: Counter[str]) -> float:
    """Share of the phrase's least common content word that occurs inside the phrase.

    Near 1: the word hardly appears except in this phrase, so the phrase is a fixed expression. Near 0: the
    word is used freely all over the manuscript, so the phrase is ordinary talk about a recurring subject.
    A phrase made only of function words has no content word and is treated as a fixed expression.
    """
    content = [w for w in gram if w not in FUNCTION_WORDS]
    if not content:
        return 1.0
    return min(1.0, count / min(unigrams[w] for w in content))


def _clause_final_share(corpus: Corpus, phrase: str) -> float:
    pattern = re.compile(
        r"(?<![A-Za-z'])"
        + r"[\s,-]+".join(re.escape(w) for w in phrase.split())
        + r"(?![A-Za-z'])(\s*[.,;:!?—–…)\"”]|\s*$)?",
        re.I,
    )
    found = [
        bool(m.group(1) is not None)
        for p in corpus.passages
        for m in pattern.finditer(p.text.translate(_APOSTROPHE))
    ]
    return sum(found) / len(found) if found else 0.0


def recurring_wording(
    corpus: Corpus,
    *,
    min_count: int = 4,
    max_n: int = 6,
    mannerism_share: float = 0.8,
    fixed_at: float = 0.5,
) -> list[dict[str, Any]]:
    """Repeated multi-word wording, classified by who carries it.

    kinds: "cross-voice" (a fixed expression used by two or more voices), "mannerism" (a fixed expression that
    belongs almost entirely to one voice) and "subject vocabulary" (repeated because the subject recurs).
    """
    table, unigrams = _phrase_table(corpus, max_n)
    sizes = _carrier_sizes(corpus)
    total = sum(unigrams.values()) or 1
    kept: dict[tuple[str, ...], dict[str, Any]] = {}
    for gram, hits in table.items():
        if len(hits) < min_count:
            continue
        content = [w for w in gram if w not in FUNCTION_WORDS]
        if not content and len(gram) < 3:
            continue
        if len(content) == 1 and (
            len(gram) < 3
            or gram[0] not in FUNCTION_WORDS
            or gram[-1] in FUNCTION_WORDS
            and gram[0] in {"the", "a", "an"}
        ):
            continue  # an article and a noun is a single word, and single words are not reported
        expected = total * math.prod(unigrams[w] / total for w in gram)
        lift = len(hits) / expected if expected else float("inf")
        if not content and (lift < 30 or _clause_final_share(corpus, " ".join(gram)) < 0.8):
            continue  # ordinary grammar ("it was a", "i do not"); a tag such as "so it is" closes its clause
        by_carrier = Counter(c for _, c in hits)
        kept[gram] = {
            "gram": gram,
            "hits": hits,
            "by_carrier": by_carrier,
            "lift": lift,
            "boundness": _boundness(gram, len(hits), unigrams),
        }
    # A phrase explained by a longer phrase with nearly the same occurrences is redundant.
    for gram in sorted(kept, key=len):
        for other in kept:
            if (
                len(other) > len(gram)
                and len(kept[other]["hits"]) >= 0.8 * len(kept[gram]["hits"])
                and any(other[i : i + len(gram)] == gram for i in range(len(other) - len(gram) + 1))
            ):
                kept[gram]["subsumed"] = True
                break
    findings = []
    for gram, item in kept.items():
        if item.get("subsumed"):
            continue
        by_carrier: Counter[str] = item["by_carrier"]
        count = len(item["hits"])
        top_carrier, top = by_carrier.most_common(1)[0]
        named = [c for c in by_carrier if c != UNKNOWN]
        if item["boundness"] < fixed_at or _mostly_a_name(corpus, " ".join(gram), count):
            kind = "subject vocabulary"
        elif top / count >= mannerism_share or len(named) < 2:
            kind = "mannerism"
        else:
            kind = "cross-voice"
        phrase = " ".join(gram)
        findings.append(
            {
                "id": finding_id("wording", phrase),
                "kind": kind,
                "phrase": phrase,
                "count": count,
                "voices": {
                    c: {
                        "count": n,
                        "per_1000_words": round(1000 * n / max(1, sizes[c]["tokens"]), 2),
                    }
                    for c, n in by_carrier.most_common()
                },
                "voice_count": len(named),
                "main_voice": top_carrier,
                "main_voice_share": round(top / count, 2),
                "fixedness": round(item["boundness"], 2),
                "lift": round(min(item["lift"], 9999.0), 1),
                "passages": sorted({pid for pid, _ in item["hits"]}),
            }
        )
    findings.sort(key=lambda f: (-(f["voice_count"] * f["count"] * f["fixedness"]), f["phrase"]))
    return _fold_variants(findings)


def _fold_variants(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """List overlapping wordings of one recurrence once, under its strongest form.

    "swallowed hard" and "swallowed hard and" in the same passages are one observation. A finding is folded
    into an earlier one of the same kind when they share a content word and most of its passages.
    """
    kept: list[dict[str, Any]] = []
    for finding in findings:
        words = set(finding["phrase"].split()) - FUNCTION_WORDS
        mine = set(finding["passages"])
        for earlier in kept:
            if earlier["kind"] != finding["kind"] or not words & set(earlier["phrase"].split()):
                continue
            if len(mine & set(earlier["passages"])) >= 0.6 * len(mine):
                earlier.setdefault("variants", []).append(finding["phrase"])
                break
        else:
            kept.append(finding)
    return kept


def sentence_openers(corpus: Corpus, *, min_count: int = 4) -> list[dict[str, Any]]:
    """Discourse openers: the few words before the first comma of a sentence ("Look,", "The thing is,")."""
    hits: dict[str, list[tuple[str, str]]] = defaultdict(list)
    starts: Counter[str] = Counter()
    for p in corpus.passages:
        for sentence in sentences(p.text):
            starts[p.carrier] += 1
            head = re.match(r"\s*[\"“'‘]?([A-Za-z'’ ]{1,32}?)\s*[,—–:]", sentence)
            if head and 1 <= len(tokens(head.group(1))) <= 4:
                hits[" ".join(tokens(head.group(1)))].append((p.id, p.carrier))
    findings = []
    for opener, where in hits.items():
        by_carrier = Counter(c for _, c in where)
        named = [c for c in by_carrier if c != UNKNOWN]
        if len(where) < min_count:
            continue
        top_carrier, top = by_carrier.most_common(1)[0]
        findings.append(
            {
                "id": finding_id("opener", opener),
                "kind": "cross-voice"
                if len(named) >= 2 and top / len(where) < 0.8
                else "mannerism",
                "opener": opener,
                "count": len(where),
                "voices": {
                    c: {"count": n, "per_100_sentences": round(100 * n / max(1, starts[c]), 1)}
                    for c, n in by_carrier.most_common()
                },
                "voice_count": len(named),
                "main_voice": top_carrier,
                "main_voice_share": round(top / len(where), 2),
                "passages": sorted({pid for pid, _ in where}),
            }
        )
    findings.sort(key=lambda f: (-(f["voice_count"] * f["count"]), f["opener"]))
    return findings


_PRONOUNS = {
    "he": "they",
    "she": "they",
    "him": "them",
    "his": "their",
    "her": "their",
    "hers": "theirs",
    "himself": "themself",
    "herself": "themself",
    "he'd": "they'd",
    "she'd": "they'd",
}


def shared_behaviour(corpus: Corpus, *, min_count: int = 3) -> list[dict[str, Any]]:
    """Stock physical business given to more than one character.

    Looks only at narration passages marked as describing one character. Names and pronouns are neutralised
    first, so "her jaw tightened" and "his jaw tightened" are the same gesture. Unmarked narration is ignored,
    and the result is empty when nothing is marked: the character a gesture belongs to is never guessed.
    """
    names = sorted(
        {
            part
            for p in corpus.passages
            for name in (p.about, p.speaker)
            if name
            for part in [name, *name.split()]
            if len(part) > 2
        },
        key=len,
        reverse=True,
    )
    mask = (
        re.compile(r"\b(?:" + "|".join(re.escape(n) for n in names) + r")\b(['’]s\b)?")
        if names
        else None
    )
    beats = []
    for p in corpus.passages:
        if p.register != "narration" or not p.about:
            continue
        text = mask.sub(lambda m: "their" if m.group(1) else "they", p.text) if mask else p.text
        text = re.sub(
            r"[A-Za-z]+(?:['’][a-z]+)?",
            lambda m: _PRONOUNS.get(m.group(0).lower().translate(_APOSTROPHE), m.group(0)),
            text,
        )
        beats.append(Passage(p.id, p.scene, "interior", p.about, text))
    if not beats:
        return []
    found = recurring_wording(Corpus(corpus.title, beats), min_count=min_count, max_n=10)
    kept = []
    for f in found:
        if f["kind"] != "cross-voice" or set(f["phrase"].split()) <= FUNCTION_WORDS:
            continue
        kept.append({**f, "id": finding_id("behaviour", f["phrase"]), "normalised": True})
    return kept


_NOT_MANNER = frozenset(
    "only early family likely unlikely daily weekly monthly yearly holy belly jelly reply supply "
    "apply ugly lovely lonely friendly elderly silly bully rally ally fully really nearly "
    "probably actually finally usually simply exactly certainly especially".split()
)


def recurring_adverbs(
    corpus: Corpus, *, min_count: int = 6, min_voices: int = 3
) -> list[dict[str, Any]]:
    """Manner and degree adverbs in -ly that many voices share.

    Single words are otherwise not reported, because a repeated noun or verb usually just names the subject.
    A manner adverb seldom does, so one that turns up in several voices is a candidate pet word.
    """
    hits: dict[str, list[tuple[str, str]]] = defaultdict(list)
    sizes = _carrier_sizes(corpus)
    for p in corpus.passages:
        for word in tokens(p.text):
            if (
                len(word) >= 6
                and word.endswith("ly")
                and word not in _NOT_MANNER
                and word not in FUNCTION_WORDS
            ):
                hits[word].append((p.id, p.carrier))
    findings = []
    for word, where in hits.items():
        by_carrier = Counter(c for _, c in where)
        named = [c for c in by_carrier if c != UNKNOWN]
        top_carrier, top = by_carrier.most_common(1)[0]
        if len(where) < min_count or len(named) < min_voices or top / len(where) >= 0.8:
            continue
        findings.append(
            {
                "id": finding_id("adverb", word),
                "kind": "cross-voice",
                "adverb": word,
                "count": len(where),
                "voices": {
                    c: {
                        "count": n,
                        "per_1000_words": round(1000 * n / max(1, sizes[c]["tokens"]), 2),
                    }
                    for c, n in by_carrier.most_common()
                },
                "voice_count": len(named),
                "main_voice": top_carrier,
                "main_voice_share": round(top / len(where), 2),
                "passages": sorted({pid for pid, _ in where}),
            }
        )
    findings.sort(key=lambda f: (-(f["voice_count"] * f["count"]), f["adverb"]))
    return findings


# ---- rhetorical devices ------------------------------------------------------------------------------


def rhetorical_devices(corpus: Corpus, *, min_count: int = 3) -> list[dict[str, Any]]:
    """Occurrences of a small, fixed library of devices, by voice. A baseline, not a census of rhetoric."""
    sizes = _carrier_sizes(corpus)
    findings = []
    for name, (description, patterns) in DEVICES.items():
        examples: list[dict[str, str]] = []
        by_carrier: Counter[str] = Counter()
        for p in corpus.passages:
            spans: list[tuple[int, int]] = []
            for pattern in patterns:
                for match in pattern.finditer(p.text):
                    if (
                        name == "personification"
                        and match.group("head").lower().translate(_APOSTROPHE) not in INANIMATE
                    ):
                        continue
                    if any(a < match.end() and match.start() < b for a, b in spans):
                        continue
                    spans.append(match.span())
            for a, b in spans:
                by_carrier[p.carrier] += 1
                examples.append({"passage": p.id, "voice": p.carrier, "text": p.text[a:b]})
        count = sum(by_carrier.values())
        if count < min_count:
            continue
        named = [c for c in by_carrier if c != UNKNOWN]
        top_carrier, top = by_carrier.most_common(1)[0]
        findings.append(
            {
                "id": finding_id("device", name),
                "device": name,
                "description": description,
                "count": count,
                "kind": "cross-voice" if len(named) >= 2 and top / count < 0.8 else "mannerism",
                "voices": {
                    c: {
                        "count": n,
                        "per_1000_words": round(1000 * n / max(1, sizes[c]["tokens"]), 2),
                    }
                    for c, n in by_carrier.most_common()
                },
                "voice_count": len(named),
                "main_voice": top_carrier,
                "main_voice_share": round(top / count, 2),
                "examples": examples,
                "passages": sorted({e["passage"] for e in examples}),
            }
        )
    findings.sort(key=lambda f: -(f["voice_count"] * f["count"]))
    return findings


# ---- how separable the voices are -------------------------------------------------------------------


def _style_vector(words: list[str], text: str, vocabulary: list[str]) -> list[float]:
    n = max(1, len(words))
    counts = Counter(words)
    sents = sentences(text) or [text]
    lengths = [len(tokens(s)) for s in sents]
    extra = [
        statistics.fmean(lengths) / 20.0,
        sum(1 for w in words if "'" in w) / n * 10,
        text.count(",") / n * 10,
        text.count("?") / n * 50,
        text.count("!") / n * 50,
        (text.count("—") + text.count("–") + text.count(";") + text.count(":")) / n * 50,
        statistics.fmean(len(w) for w in words) / 5.0 if words else 0.0,
    ]
    return [counts[w] / n * 100 for w in vocabulary] + extra


def _units(
    corpus: Corpus, carriers: list[str], by_scene: bool, chunk_words: int, seed: int
) -> list[tuple[str, str, str]]:
    """Test units (carrier, group, text). One per scene when by_scene, else fixed-size shuffled chunks."""
    units: list[tuple[str, str, str]] = []
    for carrier in carriers:
        mine = [p for p in corpus.passages if p.carrier == carrier]
        if by_scene:
            grouped: dict[str, list[str]] = defaultdict(list)
            for p in mine:
                grouped[p.scene].append(p.text)
            units += [(carrier, scene, " ".join(texts)) for scene, texts in grouped.items()]
        else:
            random.Random(f"{seed}:{carrier}").shuffle(mine)
            chunk: list[str] = []
            size = 0
            for index, p in enumerate(mine):
                chunk.append(p.text)
                size += len(tokens(p.text))
                if size >= chunk_words:
                    units.append((carrier, f"{carrier}#{index}", " ".join(chunk)))
                    chunk, size = [], 0
    return units


def _vectors(units: list[tuple[str, str, str]], vocabulary: list[str]) -> list[list[float]]:
    """Style vectors standardised over all units (labels are not used, so this leaks nothing to the test)."""
    raw = [_style_vector(tokens(text), text, vocabulary) for _, _, text in units]
    if not raw:
        return raw
    columns = list(zip(*raw, strict=True))
    means = [statistics.fmean(c) for c in columns]
    spreads = [statistics.pstdev(c) or 1.0 for c in columns]
    return [[(v - m) / s for v, m, s in zip(row, means, spreads, strict=True)] for row in raw]


def _attribute(
    units: list[tuple[str, str, str]], vectors: list[list[float]], labels: list[str] | None = None
) -> tuple[int, int, Counter[tuple[str, str]]]:
    """Leave-one-group-out nearest-profile attribution with Burrows' Delta. Returns (correct, tested, confusion)."""
    labels = labels or [carrier for carrier, _, _ in units]
    width = len(vectors[0]) if vectors else 0
    groups = [group for _, group, _ in units]
    correct = tested = 0
    confusion: Counter[tuple[str, str]] = Counter()
    for i, group in enumerate(groups):
        sums: dict[str, list[float]] = {}
        counts: Counter[str] = Counter()
        for j, other in enumerate(groups):
            if other == group:
                continue
            total = sums.setdefault(labels[j], [0.0] * width)
            for d, value in enumerate(vectors[j]):
                total[d] += value
            counts[labels[j]] += 1
        if len(sums) < 2 or labels[i] not in sums:
            continue
        mine = vectors[i]
        guess = min(
            sorted(sums),
            key=lambda label: sum(
                abs(mine[d] - sums[label][d] / counts[label]) for d in range(width)
            ),
        )
        tested += 1
        correct += guess == labels[i]
        confusion[(labels[i], guess)] += 1
    return correct, tested, confusion


def voice_separation(
    corpus: Corpus,
    *,
    min_words: int = 300,
    min_units: int = 3,
    vocabulary_size: int = 60,
    permutations: int = 200,
    seed: int = 20261222,
) -> dict[str, Any]:
    """Can a simple stylometric reader tell the voices apart, and which pairs does it confuse?

    Attribution is by style only (function words, punctuation, sentence shape) and each test unit is a voice's
    text from one scene, attributed from the other scenes, so shared subject matter within a scene cannot help.
    A second figure adds the most frequent content words, to show how much subject matter would have helped.
    This is evidence about distinguishability, not about quality.
    """
    sizes = _carrier_sizes(corpus)
    result: dict[str, Any] = {"voices": {}, "excluded": {}}
    for scope, wanted in (
        ("characters", lambda c: c not in REGISTERS and c != UNKNOWN),
        ("text types", None),
    ):
        if wanted is None:
            # compare speech as a whole with the other text types
            merged = Corpus(
                corpus.title,
                [
                    Passage(
                        p.id, p.scene, p.register, None if p.register not in VOICED else "x", p.text
                    )
                    for p in corpus.passages
                ],
            )
            source, carriers_all = merged, ["x", *[r for r in REGISTERS if r not in VOICED]]
            sizes_here = _carrier_sizes(merged)
            rename = {"x": "speech and thought"}
        else:
            source, carriers_all, sizes_here, rename = (
                corpus,
                [c for c in sizes if wanted(c)],
                sizes,
                {},
            )
        excluded = {
            rename.get(c, c): sizes_here[c]
            for c in carriers_all
            if c in sizes_here and sizes_here[c]["tokens"] < min_words
        }
        carriers = sorted(
            c for c in carriers_all if c in sizes_here and sizes_here[c]["tokens"] >= min_words
        )
        block: dict[str, Any] = {
            "voices": {rename.get(c, c): sizes_here[c] for c in carriers},
            "excluded_too_small": excluded,
        }
        if len(carriers) < 2:
            block["status"] = "not enough text in at least two voices to compare"
            result[scope] = block
            continue
        words: Counter[str] = Counter()
        for p in source.passages:
            if p.carrier in carriers:
                words.update(tokens(p.text))
        function_vocab = [w for w, _ in words.most_common() if w in FUNCTION_WORDS][
            :vocabulary_size
        ]
        all_vocab = [w for w, _ in words.most_common(vocabulary_size * 2)]
        by_scene = all(sizes_here[c]["scenes"] >= min_units for c in carriers)
        units = _units(source, carriers, by_scene, 120, seed)
        units = [u for u in units if len(tokens(u[2])) >= 30]
        per_voice = Counter(c for c, _, _ in units)
        if min(per_voice.get(c, 0) for c in carriers) < min_units:
            block["status"] = "too few scenes or chunks per voice for a held-out test"
            result[scope] = block
            continue
        style_vectors = _vectors(units, function_vocab)
        correct, tested, confusion = _attribute(units, style_vectors)
        topical_correct, topical_tested, _ = _attribute(units, _vectors(units, all_vocab))
        rng = random.Random(seed)
        labels = [c for c, _, _ in units]
        null = []
        for _ in range(permutations):
            shuffled = labels[:]
            rng.shuffle(shuffled)
            c, t, _ = _attribute(units, style_vectors, shuffled)
            null.append(c / t if t else 0.0)
        accuracy = correct / tested if tested else 0.0
        boots = []
        outcomes = [1] * correct + [0] * (tested - correct)
        for _ in range(1000):
            boots.append(sum(rng.choice(outcomes) for _ in outcomes) / max(1, len(outcomes)))
        boots.sort()
        pairs = []
        for a_index, a in enumerate(carriers):
            for b in carriers[a_index + 1 :]:
                involved = sum(confusion[(x, y)] for x in (a, b) for y in (a, b))
                mixed = confusion[(a, b)] + confusion[(b, a)]
                pairs.append(
                    {
                        "voices": [rename.get(a, a), rename.get(b, b)],
                        "confused": mixed,
                        "of": involved,
                        "rate": round(mixed / involved, 2) if involved else None,
                    }
                )
        block.update(
            {
                "status": "ok",
                "unit": "one scene of a voice, attributed from the other scenes"
                if by_scene
                else "chunks of about 120 words, attributed from the other chunks",
                "units": tested,
                "chance": round(1 / len(carriers), 2),
                "style_only_accuracy": round(accuracy, 2),
                "interval_95": [round(boots[25], 2), round(boots[974], 2)],
                "shuffled_label_accuracy": round(statistics.fmean(null), 2),
                "p_value": round((1 + sum(1 for x in null if x >= accuracy)) / (1 + len(null)), 3),
                "with_subject_words_accuracy": round(topical_correct / topical_tested, 2)
                if topical_tested
                else None,
                "pairs": sorted(pairs, key=lambda p: -(p["rate"] or 0)),
            }
        )
        result[scope] = block
    return result


# ---- blind attribution material for a reader (human or model) ----------------------------------------------


def attribution_items(
    corpus: Corpus,
    *,
    per_voice: int = 12,
    min_words: int = 8,
    seed: int = 20261222,
    with_context: bool = False,
) -> list[dict[str, Any]]:
    """Utterances with names masked, for a blind reader. The key is returned separately under "answer"."""
    names = sorted(
        {p.speaker for p in corpus.passages if p.register == "dialogue" and p.speaker},
        key=len,
        reverse=True,
    )
    parts = sorted(
        {part for name in names for part in name.split() if len(part) > 2}, key=len, reverse=True
    )
    mask = re.compile("|".join(re.escape(x) for x in [*names, *parts]) or r"(?!x)x")
    rng = random.Random(seed)
    items = []
    for name in sorted(names):
        mine = [
            p
            for p in corpus.passages
            if p.register == "dialogue" and p.speaker == name and len(tokens(p.text)) >= min_words
        ]
        rng.shuffle(mine)
        for p in mine[:per_voice]:
            item: dict[str, Any] = {
                "item": finding_id("item", p.id),
                "text": mask.sub("[name]", p.text),
                "answer": name,
                "passage": p.id,
            }
            if with_context:
                index = corpus.passages.index(p)
                before = [
                    q for q in corpus.passages[max(0, index - 3) : index] if q.scene == p.scene
                ]
                item["context"] = [mask.sub("[name]", q.text) for q in before]
            items.append(item)
    rng.shuffle(items)
    return items


def model_observations(
    corpus: Corpus, call: Callable[[str], str], *, max_words: int = 6000
) -> list[dict[str, Any]]:
    """Ask a reader model for habits that recur across voices, and keep only what it can show.

    The model's reply is not trusted: an observation is kept only if at least two of its quoted examples occur
    verbatim in the passages it cites, from at least two different voices. What survives is labelled as a model
    observation and is never merged with the deterministic findings.
    """
    lines, used = [], 0
    for p in corpus.passages:
        used += len(tokens(p.text))
        if used > max_words:
            break
        lines.append(f"[{p.id} | {p.carrier}] {p.text}")
    prompt = (
        "Below is a manuscript, one passage per line, each marked [passage id | voice]. A voice is a character "
        "or a text type such as narration or signage.\n\nList habits of expression that recur ACROSS different "
        "voices: turns of phrase, rhetorical devices, kinds of joke, sentence shapes, ways of showing or hiding "
        "feeling. Ignore subject matter and ignore a habit that belongs to one voice only. Do not judge whether "
        "a habit is good or bad, and do not suggest changes.\n\nReply with a JSON list. Each entry: "
        '{"habit": "plain description", "examples": [{"passage": "id", "quote": "exact words copied from that passage"}]}'
        " with at least three examples from at least two voices. Reply with [] if there are none.\n\n"
        + "\n".join(lines)
    )
    reply = call(prompt)
    try:
        entries = json.loads(reply[reply.index("[") : reply.rindex("]") + 1])
    except ValueError:
        return []
    by_id = {p.id: p for p in corpus.passages}
    kept = []
    for entry in entries if isinstance(entries, list) else []:
        examples = []
        for example in (entry.get("examples") or []) if isinstance(entry, dict) else []:
            p = by_id.get(str(example.get("passage")))
            quote = str(example.get("quote") or "").strip()
            if p and quote and quote.lower() in p.text.lower():
                examples.append({"passage": p.id, "voice": p.carrier, "text": quote})
        voices = {e["voice"] for e in examples}
        if len(examples) >= 2 and len(voices) >= 2:
            habit = str(entry.get("habit") or "").strip()
            kept.append(
                {
                    "id": finding_id("model", habit.lower()),
                    "habit": habit,
                    "examples": examples,
                    "voice_count": len(voices),
                    "source": "model observation, examples verified verbatim",
                }
            )
    return kept


# ---- the whole pass ---------------------------------------------------------------------------------------


def diagnose(
    corpus: Corpus,
    *,
    dismissals: dict[str, Any] | None = None,
    observations: Iterable[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    dismissals = dismissals or {}
    wording = recurring_wording(corpus)
    sections = {
        "wording": wording,
        "openers": sentence_openers(corpus),
        "adverbs": recurring_adverbs(corpus),
        "devices": rhetorical_devices(corpus),
        "behaviour": shared_behaviour(corpus),
        "model_observations": list(observations or []),
    }
    for items in sections.values():
        for item in items:
            if item["id"] in dismissals:
                item["dismissed"] = dismissals[item["id"]] or True
    open_cross = [
        f
        for name in FINDING_SECTIONS
        for f in sections[name]
        if f["kind"] == "cross-voice" and not f.get("dismissed")
    ]
    return {
        "schema": "marginalia.voice-diagnostics.v1",
        "title": corpus.title,
        "sizes": _carrier_sizes(corpus),
        "separation": voice_separation(corpus),
        **sections,
        "summary": {
            "cross_voice_open": len(open_cross),
            "cross_voice_dismissed": sum(
                1
                for n in FINDING_SECTIONS
                for f in sections[n]
                if f["kind"] == "cross-voice" and f.get("dismissed")
            ),
            "mannerisms": sum(
                1 for n in FINDING_SECTIONS for f in sections[n] if f["kind"] == "mannerism"
            ),
            "subject_vocabulary": sum(1 for f in wording if f["kind"] == "subject vocabulary"),
        },
        "caveats": [
            "Recurrence is not a fault. A motif, a shared register or the author's own style recurs on purpose; dismiss those.",
            "Wording is matched exactly. A habit expressed in different words each time is found only by the device list or a reader.",
            "The device list is short and fixed. Absence of a device finding does not mean absence of the device.",
            "Single pet words are reported only for manner adverbs; other repeated words usually just name the subject.",
            "Separation figures rest on few test units and carry wide intervals; they measure distinguishability, not quality.",
        ],
    }


def _evidence(
    corpus: Corpus, finding: dict[str, Any], needle: str | None, limit: int = 8
) -> list[dict[str, str]]:
    if "examples" in finding:
        by_id = {p.id: p for p in corpus.passages}
        return [
            {
                "passage": e["passage"],
                "voice": e["voice"],
                "scene": by_id[e["passage"]].scene,
                "match": e["text"],
                "text": by_id[e["passage"]].text,
            }
            for e in finding["examples"][:limit]
        ]
    wanted = set(finding["passages"])
    rows = []
    for p in corpus.passages:
        if p.id in wanted:
            rows.append(
                {
                    "passage": p.id,
                    "voice": p.carrier,
                    "scene": p.scene,
                    "match": needle or "",
                    "text": p.text,
                }
            )
    # show the spread of voices first
    seen: Counter[str] = Counter()
    rows.sort(key=lambda r: (seen.update([r["voice"]]) or seen[r["voice"]], r["passage"]))
    return rows[:limit]


def render_markdown(corpus: Corpus, report: dict[str, Any], *, limit: int = 15) -> str:
    out = [
        f"# Voice diagnostics: {report['title']}",
        "",
        "This report shows recurrence and distinguishability. It does not judge the writing and changes nothing.",
        "",
    ]
    s = report["summary"]
    out += [
        f"- {s['cross_voice_open']} recurring items are shared across voices and not dismissed.",
        f"- {s['mannerisms']} belong to one voice. {s['subject_vocabulary']} are repeated because the subject recurs.",
        f"- {s['cross_voice_dismissed']} shared items have been dismissed as intentional.",
        "",
    ]
    out += ["## Sample sizes", "", "| voice | passages | words | scenes |", "|---|---|---|---|"]
    out += [
        f"| {v} | {n['passages']} | {n['tokens']} | {n['scenes']} |"
        for v, n in sorted(report["sizes"].items())
    ]
    out += ["", "## Can the voices be told apart by style alone?", ""]
    for scope in ("characters", "text types"):
        block = report["separation"].get(scope) or {}
        out.append(
            f"**{scope.capitalize()}.** "
            + (
                f"{block['style_only_accuracy']:.0%} of {block['units']} held-out units attributed correctly "
                f"(95% interval {block['interval_95'][0]:.0%} to {block['interval_95'][1]:.0%}; chance {block['chance']:.0%}; "
                f"shuffled labels {block['shuffled_label_accuracy']:.0%}; p = {block['p_value']}). "
                f"With subject words allowed: {block['with_subject_words_accuracy']:.0%}. Unit: {block['unit']}."
                if block.get("status") == "ok"
                else f"Not tested: {block.get('status', 'no data')}."
            )
        )
        if block.get("excluded_too_small"):
            out.append(
                "Too little text to include: "
                + ", ".join(
                    f"{v} ({n['tokens']} words)" for v, n in block["excluded_too_small"].items()
                )
                + "."
            )
        if block.get("status") == "ok":
            out += ["", "| pair | confused | of |", "|---|---|---|"]
            out += [
                f"| {p['voices'][0]} / {p['voices'][1]} | {p['confused']} | {p['of']} |"
                for p in block["pairs"]
            ]
        out.append("")

    def table(title: str, items: list[dict[str, Any]], label: str) -> None:
        shown = [f for f in items if f["kind"] == "cross-voice"]
        out.extend([f"## {title}", ""])
        if not shown:
            out.extend(["None found.", ""])
            return
        for f in shown[:limit]:
            mark = " (dismissed)" if f.get("dismissed") else ""
            voices = ", ".join(f"{v} {n['count']}" for v, n in f["voices"].items())
            out.append(f'### "{f[label]}"{mark}  `{f["id"]}`')
            out.append(f"{f['count']} occurrences in {f['voice_count']} voices: {voices}.")
            for e in _evidence(corpus, f, f.get("phrase") or f.get("opener") or f.get("adverb"), 5):
                out.append(f"- `{e['passage']}` {e['voice']}, {e['scene']}: {e['text'][:220]}")
            out.append("")
        if len(shown) > limit:
            out.extend([f"{len(shown) - limit} more in the JSON report.", ""])

    table("Wording shared across voices", report["wording"], "phrase")
    table("Sentence openers shared across voices", report["openers"], "opener")
    table("Manner adverbs shared across voices", report["adverbs"], "adverb")
    table("Rhetorical devices shared across voices", report["devices"], "device")
    if report["behaviour"]:
        table(
            "Physical business shared across characters (names and pronouns neutralised)",
            report["behaviour"],
            "phrase",
        )
    mannerisms = [f for f in report["wording"] + report["openers"] if f["kind"] == "mannerism"][
        :limit
    ]
    out += ["## Belonging to one voice", ""] + (
        [
            f'- "{f.get("phrase") or f.get("opener")}": {f["main_voice"]}, {f["count"]} times'
            for f in mannerisms
        ]
        or ["None found."]
    )
    if report["model_observations"]:
        out += [
            "",
            "## Reader-model observations (examples verified verbatim; not part of the findings above)",
            "",
        ]
        for o in report["model_observations"]:
            out.append(f"- {o['habit']}" + (" (dismissed)" if o.get("dismissed") else ""))
            out += [f"  - `{e['passage']}` {e['voice']}: {e['text']}" for e in o["examples"][:4]]
    out += ["", "## Limits", ""] + [f"- {c}" for c in report["caveats"]]
    return "\n".join(out) + "\n"


def render_html(corpus: Corpus, report: dict[str, Any]) -> str:
    """A self-contained page: findings, the passages behind them, and a dismiss control that edits nothing
    but a list of dismissed ids the author can save and pass back with --dismissals."""
    esc = html.escape
    cards = []
    for section, label, title in (
        ("wording", "phrase", "Wording"),
        ("openers", "opener", "Sentence opener"),
        ("adverbs", "adverb", "Adverb"),
        ("devices", "device", "Device"),
        ("behaviour", "phrase", "Behaviour"),
    ):
        for f in report[section]:
            if f["kind"] != "cross-voice":
                continue
            rows = "".join(
                f"<li><span class=ref>{esc(e['passage'])} · {esc(e['voice'])} · {esc(e['scene'])}</span>{esc(e['text'])}</li>"
                for e in _evidence(
                    corpus, f, f.get("phrase") or f.get("opener") or f.get("adverb"), 12
                )
            )
            voices = ", ".join(f"{esc(v)} {n['count']}" for v, n in f["voices"].items())
            cards.append(
                f"<details class=card data-id={f['id']} {'data-dismissed=1' if f.get('dismissed') else ''}>"
                f"<summary><b>{title}:</b> “{esc(str(f[label]))}” <span class=n>{f['count']} in {f['voice_count']} voices</span>"
                f"<label><input type=checkbox class=dismiss {'checked' if f.get('dismissed') else ''}> intentional</label></summary>"
                f"<p class=voices>{voices}</p><ul>{rows}</ul></details>"
            )
    for o in report["model_observations"]:
        rows = "".join(
            f"<li><span class=ref>{esc(e['passage'])} · {esc(e['voice'])}</span>{esc(e['text'])}</li>"
            for e in o["examples"]
        )
        cards.append(
            f"<details class='card model' data-id={o['id']} {'data-dismissed=1' if o.get('dismissed') else ''}>"
            f"<summary><b>Reader-model observation:</b> {esc(o['habit'])}"
            f"<label><input type=checkbox class=dismiss {'checked' if o.get('dismissed') else ''}> intentional</label></summary>"
            f"<ul>{rows}</ul></details>"
        )
    sep = []
    for scope in ("characters", "text types"):
        b = report["separation"].get(scope) or {}
        sep.append(
            f"<p><b>{scope.capitalize()}:</b> "
            + (
                f"{b['style_only_accuracy']:.0%} of {b['units']} held-out units told apart by style alone "
                f"(95% interval {b['interval_95'][0]:.0%}–{b['interval_95'][1]:.0%}, chance {b['chance']:.0%}, p = {b['p_value']})."
                if b.get("status") == "ok"
                else f"not tested: {esc(str(b.get('status', 'no data')))}."
            )
            + "</p>"
        )
    caveats = "".join(f"<li>{esc(c)}</li>" for c in report["caveats"])
    return f"""<!doctype html><meta charset=utf-8><title>Voice diagnostics: {esc(report["title"])}</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;color:#222}}
.card{{border:1px solid #ccc;border-radius:8px;padding:.5rem .8rem;margin:.5rem 0}}.card[data-dismissed]{{opacity:.5}}
summary{{cursor:pointer}}summary label{{float:right;font-size:.85em}}.n{{color:#666;font-size:.9em;margin-left:.4rem}}
.ref{{display:block;color:#666;font-size:.8em}}li{{margin:.4rem 0}}.voices{{color:#444;font-size:.9em}}
.model{{border-style:dashed}}textarea{{width:100%;height:6rem;font:13px monospace}}</style>
<h1>Voice diagnostics: {esc(report["title"])}</h1>
<p>Where the same wording or device recurs across voices. Nothing here is a verdict, and nothing in your manuscript
is changed. Tick <i>intentional</i> to set an item aside; save the list below and pass it back to keep it set aside.</p>
{"".join(sep)}<h2>Shared across voices</h2>{"".join(cards) or "<p>Nothing found.</p>"}
<h2>Set aside as intentional</h2><textarea id=out readonly></textarea>
<h2>Limits</h2><ul>{caveats}</ul>
<script>const out=document.getElementById('out');function sync(){{const d={{}};document.querySelectorAll('.card').forEach(c=>{{
const on=c.querySelector('.dismiss').checked;if(on){{d[c.dataset.id]={{note:''}};c.dataset.dismissed=1}}else delete c.dataset.dismissed}});
out.value=JSON.stringify(d,null,1)}}document.querySelectorAll('.dismiss').forEach(b=>b.addEventListener('change',sync));sync();</script>
"""


# ---- plain-text manuscripts ---------------------------------------------------------------------------------

_QUOTE = re.compile(r"[\"“]([^\"”]{2,})[\"”]")
_SAID = r"(?:said|says|asked|asks|replied|replies|answered|muttered|whispered|shouted|called|added|went on|told)"


def corpus_from_text(text: str, characters: Iterable[str], *, title: str = "Manuscript") -> Corpus:
    """Split a Markdown or plain-text manuscript into passages.

    Quoted speech becomes dialogue, attributed only when a known character is named with a speech verb in the
    same paragraph; otherwise it stays unattributed, which is reported and never guessed. Block quotes and
    lines in capitals are treated as signage. Headings start a new scene.
    """
    names = sorted({c for c in characters if c}, key=len, reverse=True)
    alternates = {part: name for name in names for part in name.split() if len(part) > 2} | {
        n: n for n in names
    }
    who = "|".join(re.escape(k) for k in sorted(alternates, key=len, reverse=True)) or r"(?!x)x"
    tag = re.compile(rf"\b({who})\s+{_SAID}\b|\b{_SAID}\s+({who})\b")
    passages: list[Passage] = []
    scene = 1
    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if not block:
            continue
        if block.startswith("#") or re.fullmatch(r"\*{3,}|-{3,}|\* \* \*", block):
            scene += 1
            continue
        label = f"s{scene:02d}"
        if block.startswith(">") or (block.upper() == block and len(tokens(block)) >= 2):
            passages.append(
                Passage(
                    f"p{len(passages) + 1:04d}",
                    label,
                    "signage",
                    None,
                    re.sub(r"(?m)^>\s?", "", block),
                )
            )
            continue
        named = tag.search(block)
        speaker = alternates.get(named.group(1) or named.group(2)) if named else None
        rest = _QUOTE.sub(" ", block).strip()
        for quoted in _QUOTE.findall(block):
            passages.append(
                Passage(f"p{len(passages) + 1:04d}", label, "dialogue", speaker, quoted.strip())
            )
        if len(tokens(rest)) >= 3:
            passages.append(Passage(f"p{len(passages) + 1:04d}", label, "narration", None, rest))
    return Corpus(title, passages, names)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m gov_webui.voice_diagnostics", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument(
        "source",
        type=Path,
        help="a corpus JSON file, or a Markdown/plain-text manuscript with --characters",
    )
    parser.add_argument(
        "--characters", default="", help="comma-separated character names, for a text manuscript"
    )
    parser.add_argument(
        "--dismissals",
        type=Path,
        help="JSON object of finding ids the author has set aside as intentional",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="directory for report.json, report.md and report.html",
    )
    args = parser.parse_args(argv)
    raw = args.source.read_text(encoding="utf-8")
    if args.source.suffix == ".json":
        corpus = Corpus.from_json(json.loads(raw))
    else:
        corpus = corpus_from_text(
            raw, [c.strip() for c in args.characters.split(",")], title=args.source.stem
        )
    dismissals = json.loads(args.dismissals.read_text(encoding="utf-8")) if args.dismissals else {}
    report = diagnose(corpus, dismissals=dismissals)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(
        json.dumps(report, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (args.out / "report.md").write_text(render_markdown(corpus, report), encoding="utf-8")
    (args.out / "report.html").write_text(render_html(corpus, report), encoding="utf-8")
    s = report["summary"]
    print(
        f"{s['cross_voice_open']} shared across voices, {s['mannerisms']} single-voice, "
        f"{s['subject_vocabulary']} subject vocabulary; reports in {args.out}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
