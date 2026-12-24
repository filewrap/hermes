# Nanobot draft artifacts
By default nanobots do not write files. A local owner can opt into a narrowly scoped draft artifact: put an absolute project directory in the **owner-controlled Hermes profile** config, then start a local CLI, TUI, or Desktop session with a local terminal backend whose runtime-pinned workspace is that exact directory. The owner profile must be outside the approved project. The runtime must bind the local-owner scope; unbound native sessions fail closed.

```yaml
nanobot:
  draft_artifact_project: /absolute/path/to/your/project
```

A single `nanobot` call with `task`, `draft_text` and `save_draft: true` asks Hermes to save the generated replacement for review. The worker has no Hermes read, write, shell, web, or delegation tools. It uses the configured HTTP model for inference only, with no fallback or background review. ACP, app-server, and other host-process provider routes are refused; an unresolved or uncredentialed route is also refused. The trusted controller creates only `draft.txt` in a new private host temporary directory outside the project. The result names the file, byte count, and SHA-256 digest. It is a proposed replacement; nothing applies it to the source tree.

Hermes checks the runtime local-owner scope, approved owner profile, and exact pinned workspace both before launching the job and when publishing. Hosted, guest, delegated, remote/gateway, unbound, or non-POSIX runtimes refuse rather than guessing. Changing or removing the owner setting stops later publication. Files are host-local temporary artifacts, subject to the host temporary directory policy; Hermes removes its own partial files on cancellation/failure, but does not sweep old successful artifacts or promise their persistence. Owner-controlled temporary storage must be outside the source tree. Each artifact is bounded to the UTF-8 byte capacity of the existing task-size contract.

Without `save_draft`, a single `draft_text` call keeps its in-memory proposal and review diff. Batches and ordinary read-only calls are unchanged.
