# Research Mode

Ask in the usual message box. For example, “In actual history, what German
passenger airships were flying in 1910?” Marginalia can look up a clearly
public topic for that reply. It shows **Research** during the lookup and labels
the reply. The conversation remains in **Writing** for the next creative turn.

For questions that could be about the real world or the story, Marginalia
asks which you mean. For other topics, it can show a proposed query in the
composer. Check the editable terms before choosing **Search Wikipedia**.
The **Mode** selector lets you stay in **Research** or return to **Writing**
explicitly. You can supply public terms in that mode when you want to narrow
a query.

Keep private details in the message box. Automatic searches use a small
public topic vocabulary, public-facing dates in the question, or a query
already sent to Wikipedia for a closely related follow-up. They never copy
names or passages from the manuscript or conversation into query terms.
Free-text suggestions stay in the composer until approved. Wikipedia only
receives the search terms. The selected, governed writing model still
receives the bounded conversation for synthesis.

The reply shows passages quoted from retrieved sources, any gaps or conflicting
accounts identified by the model, and optional ways to use the information in
the story. The model selects from numbered passages and Marginalia displays the
original retained text. Select a citation number to inspect its retained excerpt and open
the current Wikipedia article. The source snapshot records the time of lookup.
The current article may have changed since then.

Select **Save research** to keep a result in the project. Search for it under
**Exploration** using its question, a source name or terms from the passage.
Open the note and choose **Use in next message** to include it in the next
turn of any conversation in the same project. The saved snapshot and its
source links remain available after restarting. The note’s **Source** button
opens the conversation it was saved from.

Keep writing in the same conversation. The author decides which findings
to use and what remains deliberately invented. Research turns and notes have
their own labels. Saved notes are read-only evidence snapshots. A separate
writing decision is required to put material into a scene or canon.

**Cancel research** fences acceptance of an outstanding reply and retains the
question. If the synthesis call has already been dispatched, Docket continues
reconciling it through its normal provider lifecycle. Cancellation cannot
retract a search that Wikipedia already received or undo a committed reply.
The composer keeps the mode selector available between turns.

## Appliance configuration

Set `MARGINALIA_RESEARCH_RETRIEVAL=wikipedia` in the web service environment
(or the Compose interpolation environment for the repository’s
`docker-compose.yml`). Recreate the candidate web service with that
environment. The worker and providerd retain their ordinary configuration.
The web service needs outbound HTTPS to `en.wikipedia.org`. No search key is
required. Leave the variable unset to keep public retrieval disabled.
`GET /v1/research/capability` reports whether the adapter is configured. A
configured adapter can still report a temporary failure when the upstream
service is unavailable.

The English Wikipedia adapter makes one bounded search per question, reads
up to four main-namespace article leads, and allows eight seconds and 128
KiB for the response. It does not follow external links or Wikipedia
redirects at the HTTP transport. There is no second search or model-memory
fallback after a lookup failure. Change the approved terms to try again.

The initial adapter retrieves secondary sources and may miss relevant
material beyond an article lead. Exact-quote validation proves that a displayed
passage occurs in the cited retained source. It leaves relevance and historical
reliability for the writer to assess. Short public terms are the disclosure
boundary. Marginalia also refuses known internal identifiers and common
verbatim copy-paste accidents in the question or Writing history. The
heuristic cannot recognize every private detail. Use the search field only
for words you are willing to send to Wikipedia.

## Execution and custody

The conversation owns the selected mode until the author changes it. The
selection is persisted and inherited by same-project forks. An automatic
lookup applies to one turn and leaves the selected mode in place. Each accepted
Research turn retains its own mode, question, evidence and candidate identity.
The generation request freezes the exact conversation revision, canon and
guidance fingerprints, adapter identity and evidence snapshot before the
existing ag-ng/Docket synthesis dispatch. A cancellation or competing
conversation change advances the conversation revision and fences insertion.
Writing and Research use the same project identity and selected model.

Story compaction summarizes Writing turns. It keeps research outside the story
summary and can carry forward the latest older research exchange when there
is room. The conversation and explicit saved notes are the durable sources
for older findings. Workspace backup and project export carry the mode and
structured evidence. The prior installed image may discard these additive
fields when it rewrites a conversation or artifact. Preserve a candidate
workspace backup before testing rollback with research records.

## Dictation

Put the cursor in the message box and use your device's dictation shortcut.
Dictated text is an editable draft. Review it before choosing **Send**.
The appliance receives the text you enter. The device's dictation settings
determine where speech is processed. Mac Dictation and Windows voice access
provide device-level options. Windows voice typing with Windows key + H
uses online speech recognition.
[Mac Dictation](https://support.apple.com/guide/mac-help/mh40584/mac) ·
[Windows voice typing](https://support.microsoft.com/en-us/accessibility/windows/use-voice-typing-to-talk-instead-of-type-on-your-pc) ·
[Windows voice access](https://support.microsoft.com/en-us/accessibility/windows/voice-access/voice-access-frequently-asked-questions-faqs)

The appliance currently runs on a private HTTP address. Browsers require a
trusted HTTPS context or localhost for ordinary microphone capture. A
built-in microphone button would need a supported browser path with local
processing and an ordinary secure origin. Full conversational voice would
also need spoken replies and turn-taking. Dictation works with the current
composer and requires none of that infrastructure.
[Browser microphone requirements](https://developer.mozilla.org/en-US/docs/Web/API/MediaDevices/getUserMedia) ·
[Firefox on-device recognition](https://support.mozilla.org/en-US/kb/speech-recognition-firefox)

## Mechanisms considered

- VeriForge’s Knowledge Cards informed the decision to retain inspectable
  evidence separately from prose. Novelcrafter’s Codex and chat feature
  descriptions supported keeping story context in the same workspace.
  [VeriForge paper](https://arxiv.org/html/2608.09698v1) ·
  [Novelcrafter features](https://www.novelcrafter.com/features)
- Co-STORM informed the conversational follow-up. GPT Researcher’s Tavily
  retriever and Local Deep Research’s search base informed the narrow
  query-to-evidence boundary. The first slice adds no framework dependency,
  subscription, autonomous planner or report pipeline.
  [Co-STORM paper](https://arxiv.org/abs/2408.15232) ·
  [GPT Researcher retriever](https://github.com/assafelovic/gpt-researcher/blob/master/gpt_researcher/retrievers/tavily/tavily_search.py) ·
  [Local Deep Research search base](https://github.com/LearningCircuit/local-deep-research/blob/main/src/local_deep_research/web_search_engines/search_engine_base.py)
- ALCE and the NIST probes informed the separate checks for citation
  existence and content support. Marginalia currently renders matched quotes
  as findings and labels model interpretation separately. Human review still
  has to assess whether those quotes answer the question.
  [ALCE evaluation](https://github.com/princeton-nlp/ALCE/blob/main/eval.py) ·
  [NIST probes](https://github.com/usnistgov/agentic-research-evaluation-probes)
- OpenRouter and Anthropic offer search through provider-specific request
  options. The supported Marginalia provider contract sends bounded chat
  messages and a selected model. That contract does not expose either search
  option. A separate lookup avoids sending the full fiction prompt to a
  provider’s search tool and keeps evidence inspection portable across routes.
  [OpenRouter Web Search](https://openrouter.ai/docs/guides/features/plugins/web-search) ·
  [Anthropic web search tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool)
