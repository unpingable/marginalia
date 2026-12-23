# Voice diagnostics (experimental, opt-in)

A read-only pass over a whole manuscript that shows where the same wording, device or physical business
recurs across characters and text types, and how separable the voices are. It reports evidence. It does not
rewrite, score or gate anything, and it is not wired into the application.

## Running it

```
python -m gov_webui.voice_diagnostics manuscript.json --out report/
python -m gov_webui.voice_diagnostics manuscript.md --characters "Ada,Bram" --out report/
python -m gov_webui.voice_diagnostics manuscript.json --dismissals dismissed.json --out report/
```

It writes `report.json`, `report.md` and `report.html`. The page is self-contained: each finding opens to
the passages behind it and has an "intentional" tick box. The ticked ids appear in a text box at the foot;
save them to a file and pass it back with `--dismissals` to keep those items set aside. Nothing is stored
by the tool itself.

### Input

The reliable input is a passage file:

```json
{"title": "…", "passages": [
  {"id": "p001", "scene": "s01", "register": "dialogue", "speaker": "Ada", "text": "…"},
  {"id": "p002", "scene": "s01", "register": "narration", "speaker": null, "about": "Ada", "text": "…"}
]}
```

`register` is `dialogue`, `interior`, `narration`, `signage` or `institutional`. `about` is optional and
marks narration that describes one character's behaviour.

A Markdown or plain-text manuscript also works. Quoted speech is attributed only when a listed character is
named with a speech verb in the same paragraph; the rest is reported as unattributed and never guessed.
Headings start a new scene, block quotes are treated as signage.

## Reading the report

- **Shared across voices**: a fixed expression, opener, manner adverb, device or gesture used by two or more
  voices. This is what to look at. It may be a leak, a motif, a house formula or your own style; the tool
  cannot tell these apart, which is why each can be set aside.
- **Belonging to one voice**: a character's own habit. Shown for reference.
- **Subject vocabulary**: repeated because the subject recurs, or a name.
- **Told apart by style alone**: how often a simple stylometric reader attributes one scene of a voice from
  the other scenes, with interval, chance level and the pairs it confuses. Compare it with an earlier run of
  the same manuscript. It is not an absolute: clean manuscripts with short, formulaic speech score low.

## What it misses

Sameness that is worded differently each time; devices outside its short list; single pet words other than
manner adverbs; anything in unattributed speech. An optional reader-model pass
(`voice_diagnostics.model_observations`) can propose such habits; its observations are kept only when their
quotes are found verbatim, are labelled as model observations, and tend to over-report.

## How well it works

Measured once, with the instrument frozen, on eight synthetic manuscripts written for the purpose by a
model that had not seen the instrument. No human reading has been done, so treat these as indicative.

- Repeated wording planted across characters: 5 of 9 items found.
- Stock gestures given to every character (marked narration): 8 of 8 found.
- Sameness of manner reworded every time: 0 of 5 found by wording or the device list.
- Intended motifs and shared formulae are reported as shared. One clean manuscript with a shared register
  produced more shared findings than a deliberately flattened one, so the number of findings is not a score.
- Style-only attribution fell from 92% to 28% and from 97% to 46% between a manuscript and its flattened
  twin, but two clean manuscripts scored about 50%.
- A reader model found 4 of 5 of the reworded habits and none of the gestures, and reported five to seven
  "shared habits" in every clean manuscript.

## Example

`docs/examples/voice-diagnostics/` holds a synthetic story in two versions, one with distinct voices and one
flattened, with the planted items recorded in each file's `ground_truth`:

```
python -m gov_webui.voice_diagnostics docs/examples/voice-diagnostics/flattened.json --out /tmp/flattened
python -m gov_webui.voice_diagnostics docs/examples/voice-diagnostics/distinct.json --out /tmp/distinct
```
