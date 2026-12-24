# Vendored wheels

`telethon-1.46.0-py3-none-any.whl` — the pinned Telethon fork
(codeberg.org/lonami/telethon@fe20d3ca8bcf542817c0a4a04ab3b6b9b3d4b253,
telethon 1.46.0, TL layer 237), shipped in-repo so an environment rebuild
never needs a git fetch. Hosts with hijacked outbound 443 lost Telegram
entirely when the git pin could not be fetched during a version-bump env
rebuild (live 2026-12-10).

Wired via `[tool.uv.sources]` in `pyproject.toml`; the `messaging` and
`termux` extras depend on `telethon==1.46.0`. To bump the pin: build the
new wheel, replace this file, update the version in both extras, the
`[tool.uv.sources]` path, and the `uv.lock` telethon entry (source path,
wheel filename + sha256).
