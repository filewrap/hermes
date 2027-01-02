# billion-context context engine

This product uses **billion-context** and **acp-kernel** by ranxianglei:
https://github.com/ranxianglei/billion-context and
https://github.com/ranxianglei/acp-kernel (MIT + attribution term — see
`LICENSE` in this directory).

An inbuilt, switchable auto-compression add-on. The native built-in
compressor stays the default and is untouched.

## Switch it on / off

```yaml
context:
  engine: "billion-context"   # default is "compressor" (native)
```

Also selectable in the dashboard / `hermes plugins` context-engine picker,
which lists discovered engines. Switching back to `compressor` is one
config value; fold carriers already in history remain readable, and
`decompress` expands them to the exact originals.

## How it works

- **Automatic**: the engine folds on its own — no agent tool call needed.
  Cadence is flat growth (default 50,000 tokens of growth since the last
  fold, independent of window size), plus an emergency fold at 95% of the
  window. Fold summaries are written by the configured auxiliary
  compression model (`auxiliary.compression.provider` / `.model`), so the
  compression model is switchable in config.
- **Incremental**: each fold replaces the oldest foldable range (about one
  cadence of content), not the whole middle at a percentage threshold.
- **Hierarchical**: tier-1 folds of raw messages; when tier-1 summary mass
  reaches 1.5x the cadence, oldest tier-1 blocks distill into tier-2;
  tier-2 condenses into tier-3 the same way.
- **Reversible**: originals are kept in `$HERMES_HOME/billion-context/folds.db`.
  Tools: `decompress(block_id)` restores exact originals, `search_context(query)`
  searches summaries and folded-away originals, `acp_status` reports size,
  folds, tiers, and tokens saved, `compress` folds manually.
- **Cache-friendly**: the protected head is never rewritten; a fold carrier
  is anchored where the folded range started.
- **Fail-open**: a summary-model failure produces a deterministic extractive
  fallback fold (originals kept); an engine error leaves context unchanged.
  A session is never wedged by this engine.

Difference from upstream billion-context: upstream the main model writes
fold summaries in-band via its own `compress` tool and a proxy rewrites the
wire. Here the engine runs inbuilt, folds automatically, and the auxiliary
compression model writes summaries — no proxy, no MITM, no Node sidecar.

## Settings

All under `context.billion_context` in config.yaml; changeable without
code edits (agent rebuild / next session picks them up):

| Key | Default | Meaning |
|---|---|---|
| `growth_tokens` | `50000` | Flat growth cadence between folds |
| `min_fold_tokens` | `5000` | Smallest range worth folding |
| `tier_trigger_multiplier` | `1.5` | Summary mass (x cadence) that triggers tier distillation |
| `tiers_enabled` | `true` | Hierarchical tier-2/3 distillation on/off |
| `max_tier` | `3` | Highest fold tier |
| `protect_first_n` | `3` | Non-system head messages kept verbatim |
| `preserve_recent_messages` | `3` | Recent tail messages always kept |
| `preserve_recent_tokens` | `5000` | Recent tail token floor |
| `emergency_threshold_pct` | `0.95` | Window fraction that forces folding |
| `min_summary_chars` | `50` | Summary length floor |
| `max_summary_chars` | `20000` | Summary length cap |
| `fallback_on_summary_error` | `true` | Extractive fallback fold vs leave unchanged |
