# Changelog

What changed in each release of famulus. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow
[Semantic Versioning](https://semver.org/). Write new entries under **Unreleased** as you
go; `scripts/release.py cut X.Y.Z --push` turns them into the next release's notes, and
pushing the tag tests, publishes and deploys it to du7 (`deploy/README.md`).

## [Unreleased]

## [0.9.0] - 2027-01-01

### Added

- Owner-only `/services` and `du7 status` show grouped watchdog checks in WhatsApp,
  even when the model host is asleep. The agent can also call `service_status`.

### Fixed

- Fit large tool results into the fallback model's character budget while preserving
  the original conversation and full results for the primary model.

## [0.8.1] - 2026-12-21

### Added

- `LLM_KEEP_ALIVE` sets how long Ollama keeps a model loaded after a reply (default still
  `60m`). A shorter value frees the GPU sooner for other models and games.
- `deploy/medion/strata_idle_gate.py`: a small gate in front of Strata on the GPU box. It
  starts Strata on the first request (after unloading Ollama's models), passes requests
  through, and stops Strata after 10 idle minutes, so the card is free when nothing uses it.
  Only a request with the right bearer token can start it.

## [0.8.0] - 2026-12-21

### Added

- The owner can switch the LLM backend by asking ("switch to Ollama", "back to the
  default", "which model are you on?"). The new owner-only `llm` tool moves one of the
  backends in `LLM_BACKENDS` to the front; the rest stay as failover. It accepts only
  configured backends, never a URL, and the choice survives a restart
  (`DATA_DIR/llm_backend.json`).

## [0.7.1] - 2026-12-18

### Fixed

- The webhook now answers Meta immediately and handles the message in the background, one
  at a time per sender. A slow model answer no longer counts as a failed delivery.

### Changed

- The `home` domain is reserved for the owner, like `arr`.

## [0.7.0] - 2026-12-18

### Added

- Full-turn log: while `FAMULUS_LOG_CONVERSATIONS` is on, every turn is appended to
  `DATA_DIR/turns.jsonl` with its tool calls and tool results, failed turns included.

### Fixed

- A reply that only announces a lookup ("Let me check…") or writes its tool call as text
  is sent back to the model once for the real call, instead of reaching the user.
- The conversation history now holds the reply the user was actually sent, so a turn
  that ran out of tool rounds no longer leaves a dangling call for the next question.

## [0.6.0] - 2026-12-18

### Added

- OpenAI-compatible backends (Strata, llama.cpp server): list a backend's URL in
  `LLM_OPENAI_URLS` and famulus talks `/v1/chat/completions` to it, with `LLM_OPENAI_KEY` as
  bearer token. Unlisted backends stay Ollama, so nothing changes without the setting.
- Photos: "me" / "eu" / "ik" in a photo request means the asking user, resolved through
  `FAMULUS_FAMILY_NAMES`.

### Fixed

- A tool call the model wrote as plain text no longer reaches WhatsApp.

## [0.5.1] - 2026-12-17

### Fixed

- A trusted plugin can prepare its own gated confirmation immediately after planning,
  without relying on the model to make another call. External result fields cannot
  request confirmation and plugins cannot prepare another plugin's action.

## [0.5.0] - 2026-12-17

### Added

- Exact-action owner confirmation context for plugins that require execution-boundary
  approval. The authenticated YES handler scopes it to the pending tool and arguments.
- Reserve the `arr` operations domain for the owner, including when grants are configured.

### Fixed

- A single allowed specialist receives its persona and context even below the router's
  tool-count threshold.
- An explicit no-tools routing decision omits the tool catalog; only routing failures
  retain the previous specialist as fallback.
- Non-owner senders cannot execute pending gated actions by confirming them themselves.
- Confirmed tool results are retained in conversation history, and unverified changes
  are reported as "Not verified" rather than "Done".

## [0.4.0] - 2026-11-16

### Added

- Wake-on-LAN for backends on a machine that sleeps: list it in `WOL_HOSTS` (`ip=mac`) and
  famulus sends a magic packet before the first request that finds the backend down, waits
  up to `WOL_WAIT` seconds for it, and only then falls back to the next backend. Hosts are
  woken at most once per `WOL_COOLDOWN` seconds. `famulus.wol` is shared with plugins.

## [0.3.0] - 2026-11-01

### Added

- Releases: a `vX.Y.Z` tag runs CI, publishes the wheel on GitHub with these notes and
  deploys it to du7, rolling back if the new version doesn't answer `/health`.
  `/health` now reports the running `version`.
- Lead intake: messages from numbers outside the allowlist get a fixed reply and are
  forwarded to the owner; they never reach the agent.

### Fixed

- Sunrise/sunset reminders for a city in another time zone fired at the wrong time: the
  city's local sunset was read as `FAMULUS_TZ` (#2, reported by @mattabate).
- A reminder due while WhatsApp could not deliver it was dropped instead of retried (#3).
- A turn that failed mid-way (no LLM backend, or any agent error) left its half-finished
  tool rounds in the conversation history; the whole turn is dropped now.

[Unreleased]: https://github.com/eduelias/famulus/compare/v0.9.0...HEAD
[0.9.0]: https://github.com/eduelias/famulus/compare/v0.8.1...v0.9.0
[0.8.1]: https://github.com/eduelias/famulus/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/eduelias/famulus/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/eduelias/famulus/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/eduelias/famulus/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/eduelias/famulus/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/eduelias/famulus/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/eduelias/famulus/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/eduelias/famulus/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/eduelias/famulus/releases/tag/v0.3.0
