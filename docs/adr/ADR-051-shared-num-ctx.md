# ADR-051: One num_ctx per Model and Ollama Host

**Status:** Accepted
**Date:** 2026-12-22
**Target:** v0.19.0
**Related:** ADR-027 (Ollama model serving), ADR-019 (grounding check), ADR-030 (post-generation filter), ADR-049 (thinking setting)

## Context

Ollama reloads a model when a call asks for a different `num_ctx` than the
loaded one. Main generation sent a computed value. The auxiliary calls sent
none, or a fixed 8192, so they ran at the server default. On a single PC both
use the same model on the same GPU.

Measured with 20 synthetic prompts, one PC, Ollama 0.40.21, qwen3:8b:

- 2 model loads on every turn, 231.7 s of 482.5 s in total;
- the embedding model was evicted by each reload and loaded again each turn.

## Decision

1. `num_ctx_for(model, host)` in `src/llm/context_size.py` is the only source
   of `num_ctx`. Every Ollama chat call sends it: main generation, auxiliary
   calls, the grounding check and revision, vision, and background synthesis.
   Embedding calls are not covered. **Note (2026-12-24):** the grounding check
   and revision no longer exist, and the lookup that replaced them calls no
   model (ADR-019 amendment of 2026-12-23).
2. The default is 80% of the model's declared window, capped at 16384 on the
   local host and 32768 on a remote generation host.
3. The `context_length` preference overrides the default on the host that
   generates replies. With a remote generation host, local auxiliary calls
   ignore it. A generation host set to the local address counts as local.

**Note (2026-12-25):** the default in point 2 is `default_num_ctx(model, host)`
in the same file, which `num_ctx_for` calls. `GET /model` returns it for the
active model and generation host as `context_length_default`, whether or not a
preference is saved, so the UI does not hardcode a number. It is null for a
cloud model.

### Rule for the local cap

The smallest multiple of 4096 whose prompt-guard budget,
`(num_ctx - 2048) * 0.95`, holds the largest prompt estimate measured in a
chat. The largest was 12946, which needs 15676, so the cap is 16384.

The rule uses prompt size only. It detects no hardware. Re-derive it when the
system prompt or the context packet grows.

| Main generation | Real tokens (`prompt_eval`) | Guard estimate |
|---|---|---|
| 20 single-turn prompts, max | 6288 | 10128 |
| 8-turn chat with two 2250-character messages, max | 8455 | 12946 |

The largest auxiliary prompt was 1645 tokens.

### VRAM on an 8 GB card (RTX 3060 Ti, qwen3:8b)

| num_ctx | KV cache q8_0, flash attention on | Stock Ollama settings |
|---|---|---|
| 8192 | 100% GPU, 68 tok/s | 100% GPU, 70 tok/s |
| 12288 | 100% GPU, 68 tok/s | 87% GPU, 38 tok/s |
| 16384 | 100% GPU, 68 tok/s | 80% GPU, 25 tok/s |
| 32768 | 78% GPU, 21 tok/s | 61% GPU, 10 tok/s |

## Alternatives considered

- **8192.** Fully on the GPU with stock settings, but the prompt guard trimmed
  vault context and still overflowed on every prompt measured.
- **12288 with a more accurate guard estimate.** Changes when vault content is
  trimmed, and is still not fully on the GPU with stock settings.

## Consequences

- Turns no longer pay for reloads caused by differing context sizes. The same
  20 prompts after the change: 1 model load (the cold start) instead of 40,
  139.0 s instead of 482.5 s, and the embedding model stayed loaded.
- Local installs with no preference go from 32768 to 16384 for chat.
- With stock Ollama settings, 16384 is not fully on the GPU of an 8 GB card.
  That needs `OLLAMA_KV_CACHE_TYPE=q8_0` and flash attention, which are server
  settings outside this repo.
- A small `context_length` preference now also limits the auxiliary calls.
- A chat call that omits the shared value fails `tests/test_shared_num_ctx.py`.
