# Brain (`src/ansina/brain/`)

Current state only. The Brain (35B+, remote) owns all real reasoning; the Heart never replaces it.

- `provider.py`: `BrainProvider` structural Protocol (`stream`, `aclose`) plus `BaseBrainProvider` ABC owning shared invariants.
- **Load-bearing invariant:** `stream()` returns synchronously (plain method, not `async def`) and **never throws after invocation**. Every failure arrives as a terminal `BrainErrorEvent` (`events.py`). Only construction/selection raises (`BrainUnavailableError`).
- Retry (`retry.py`, capped exponential `backoff_seconds`): only while no `BrainTextDelta` has reached the caller and only for `RETRYABLE_ERROR_CLASSES`. Generator cleanup (`gen.aclose()` in `finally`) so cancelling mid-stream closes the HTTP request. `CancelledError` is never swallowed.
- `adapters/openai_compat.py`: `OpenAICompatibleBrainProvider`, the only adapter; any OpenAI-compatible chat-completions endpoint. `classify_openai_error()` maps SDK exceptions to `BrainErrorClass`. `BrainUsage` is authoritative when the provider reports totals, else a char-based estimate.
- `selection.py`: `build_brain_provider()` refuses a keyless request to the default OpenAI host (`BrainUnavailableError`); a keyless custom `base_url` is allowed. It does not check `[brain] enabled` (its caller does).
- Config: `[brain] base_url/api_key/model`; `api_key` env-only (`ANSINA_BRAIN__API_KEY`). `openai` is a base dependency.
- Wiring: `create_app` builds it when `[brain] enabled` (independent of Heart), fails loudly before uvicorn binds; lifespan awaits `brain.aclose()` on shutdown. No `/readyz` check (a real round trip per poll is the wrong trade). Callers of `stream()`: `BrainEscalationHandler` (gated by `[heart.tick] escalate_to_brain`) and the opencode intervention `ESCALATE_TO_BRAIN` action. A local 35B adapter and multi-provider routing are out of scope.
