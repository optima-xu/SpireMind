# Changelog

All notable changes to this project will be documented in this file. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and releases use
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- React web console with live game state, run controls, settings, diagnostics, and replay.
- CLI commands `ui`, `play`, and `doctor`. Web and headless play share the same session and trace format.

### Fixed

- Check the game version through `health()` on every bridge connection and retry transient disconnects
  during a run. Bridge requests use the configured timeout.
- Validate the static card catalog against the active game and mod build. Refresh invalid or mismatched
  data and use live facts when export fails. The catalog feeds prompts, deck analysis, and strategy updates.
- Detect repeated verified actions by game state so fresh bridge IDs still allow the agent to break cycles.
- Filter action evaluations to the legal actions shown to the model.
- Display arithmetic results and run priorities in the console and preserve the run's error status.
- Include the built web console in source archives and wheels when the frontend has been built.
- Reconcile the original action and retain its trace after a transient post-action read failure. Finish
  a paused run once when a manual step reaches the terminal screen.
- Withhold deterministic combat claims for unsupported versions and unmodeled persistent effects.
- Share calculator limits across retries and count model usage when a failed response triggers fallback.
- Redact settings before writing TOML, roll back a failed key update, and apply settings only after saving.

### Changed

- Reuse combat assessments, deck analysis, and scene policies across adjacent steps.
- Split context handling into route planning, state views, deck analysis, prompt building, and run tracking.
- Apply `calculator_max_rounds` to the arithmetic tool loop and record the chosen action's computed
  evaluation directly from the current state.

### Removed

- Forecast echo responses, calculator action lookups, and the associated repair requests.
- Unused reflection, request-budget, and effect-verification code.
- Inert settings `model.backoff_seconds`, `model.retry_budget_seconds`, `game.retry_budget_seconds`,
  `runtime.max_errors`, `runtime.verify_effects`, and `strategy.policy_version`. Older config files still load.

## [0.2.0] - 2026-10-02

### Added

- Agent-private working scopes, owned shared policies, version checks and structured handoffs.
- Evidence-backed episodes, FTS5/BM25 retrieval, offline/model reflection, promotion and contradiction audits.
- Reproducible offline/model benchmark CLI and deidentified training/holdout fixtures.
- Dedicated SQLite worker, bounded asynchronous trace pipeline and per-request budget accounting.
- Bounded arithmetic function tool with required Chat Completions tool-call round trips and per-decision calculation traces.
- Visible map path summaries and selected route horizons carried into shop decisions.

### Changed

- Reuse bounded combat assessments and parsed facts across guards, prompts and fallback.
- Cache exact-version card facts, deck profiles and experience retrieval with bounded LRU policies.
- Merge memory, snapshot and transition evidence in one rollback-safe transaction.
- Reuse calculator results for a single JSON repair; support jitter and Retry-After.
- Exercise installed wheel runtime and benchmark behavior in Windows/Linux CI.
- Account for the visible Plow stun threshold and Ringing card-play limit in bounded combat checks.
- Use persistent boss potions earlier when their effects can still pay back over multiple turns.
- Ground deck analysis and run decisions in exact-version card facts; reject unsupported named-card Strength plans.
- Avoid an extra elite on identical downstream routes at low HP, and inspect affordable offers at a critical last shop without requiring a purchase.
- Treat the v0.111.x Minion trait as non-damage-modifying when checking visible attack lethality.

### Fixed

- Settle flush requests queued during trace failure cleanup, including Python 3.11 scheduling.
- Exclude nested run archives from source distributions and anchor the public environment template.

## [0.1.0] - 2026-09-28

### Added

- Observable STS2 decision runtime with bound legal actions, verification, pending-action recovery and trace replay.
- OpenAI-compatible Chat Completions provider with exact-model checks and provider diagnostics.
- Working, run and skill memory with SQLite persistence and run isolation.
- Combat, run, map and event strategies plus deterministic fallback behavior.
- Versioned card knowledge and a local 115-entry STS2 v0.111.0 enemy reference.
- Bounded survival and attack-order search, including verified multi-card lethal plans.
- Pinned `sts2-ai-mcp` bridge build/install workflow for STS2 v0.111.0.
- Windows/Linux CI for Python 3.11 and 3.13.

### Security

- API keys remain in environment variables and are excluded from manifests and traces.
- Local configs, runs, saves, databases and bridge checkouts are excluded from source control.

[Unreleased]: https://github.com/optima-xu/SpireMind/compare/bfd7fb38da70f58079f2ce7e1893945fc6bff3d8...main
[0.2.0]: https://github.com/optima-xu/SpireMind/compare/v0.1.0...bfd7fb38da70f58079f2ce7e1893945fc6bff3d8
[0.1.0]: https://github.com/optima-xu/SpireMind/releases/tag/v0.1.0
