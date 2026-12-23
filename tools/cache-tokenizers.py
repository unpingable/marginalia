#!/usr/bin/env python3
"""Materialize pinned public BPE tables at image build and verify offline use."""
import json

import tiktoken

sample = "Marginalia tokenizer fixture: a seaside clock. 日本語 🎨"
names = sorted(tiktoken.list_encoding_names())
for name in names:
    encoding = tiktoken.get_encoding(name)
    assert encoding.decode(encoding.encode(sample)) == sample, name
print(json.dumps({"encodings": names, "roundtrip": "PASS"}, sort_keys=True))
