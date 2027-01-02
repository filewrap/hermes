# Scoped delegation in Telegram

Send an ordinary text message to Hermes from the owner's Telegram DM (a DM topic also works). Give the control line first and put the actual task on the next line:

```text
Delegate this run: use audit,check; depth 2; up to 50 workers; configured rates
Audit this repository. Use audit for the primary review and check for an independent nested test review. Return one report.
```

This authorizes **up to** 50 audit workers across the whole tree; it does not start 50 by itself. The coordinator keeps its own model. A worker uses a named route, not a provider URL or key written by the model. Each child is a leaf unless its parent gives it a subset of the named routes, within the owner's depth and worker bounds. The grant ends with this turn. Existing host limits, tool permissions and provider limits still apply; many admitted tasks may be queued, not running. These scoped workers read and search files, and may delegate a narrower audit. They do not write files, call unrelated tools or start independent Nanobots outside the grant. Without the control line Hermes retains its ordinary behavior.

Aliases come from `delegation.backends.model_map.options` in the owner's profile. Each option needs a name, description, provider, model and a configured HTTPS chat-completions endpoint. The endpoint may already be the matching provider's explicit profile `model.base_url`. This first version refuses options with extra route-specific settings it cannot preserve (including special access, custom credentials, persona/tool restrictions and fallback chains), rather than silently dropping those settings. There is no configuration edit or credential prompt in Telegram. Standard provider credentials must already be available to Hermes.

“Configured rates” allows the selected routes at their configured prices. For a zero-price requirement, use **free only** instead. If the process's existing strict-free runtime does not enforce the selected route at the actual request boundary, the request stops before invoking the coordinator. A model name ending in `:free` is not proof. Today Hermes' existing strict-free policy admits the canonical OpenRouter `openrouter/free` chat-completions route; this feature does not enable that policy or change its pricing constraints.

## Reading the live card

An eligible Telegram run opens **one message** for work spawned during the turn. New workers, their reported provider and model, actual queue/working counts, retries and confirmed finishes appear as edits. A blank or unavailable field is not proof a provider call ran. Long completed lists collapse; a simple client still gets a readable text companion. A worker's 429 is shown as a worker issue; Telegram flood control only delays delivery edits. Unknown outcomes aren't successes. The normal answer is delivered separately. If an edit merely times out, Hermes does not post a second card. If a card is confirmed permanently uneditable, it may send one labeled replacement in the original chat/topic.

The existing manual `/swarm` controls and durable Kanban views remain available. They are not attached to a Telegram message when no trusted originating request is known. A grant is not restored from copied metadata, a forwarded message, or a freshly restarted process; send a new request if it needs to run again.
