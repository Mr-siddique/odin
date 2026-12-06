# 0007. Only the issue author and repository insiders can supply context

- Status: Accepted
- Date: 2026-12-02 (product decision by project owner)

## Context
On a public repository, anyone can comment. If any comment could answer a clarification, any outsider could change what Odin builds or attempt prompt injection (spec §13: issue content is untrusted).

## Decision
- A commenter is **trusted** if they are the issue author, or their GitHub `author_association` is in `ODIN_TRUSTED_AUTHOR_ASSOCIATIONS` (default `OWNER`, `MEMBER`, `COLLABORATOR`). The rule lives in `domain/trust.py`.
- Untrusted comments:
  - do not trigger re-evaluation. The webhook records `intake.comment_ignored_untrusted` and stops.
  - are **removed** from the issue snapshot before it reaches the context validator (`orchestrator.context.trusted_view`).
- Odin's own comments stay in the snapshot so the validator can see what was already asked. "Odin's own" is decided by **identity only** (`orchestrator/comments.is_odin_identity`: `performed_via_github_app.id == ODIN_GITHUB_APP_ID` or the configured bot login), both here and for the `odin_authored` label agents see. `CLARIFICATION_MARKER` is an invisible HTML comment anyone can type, so it is used only by intake to avoid re-triggering on Odin's own comments (`is_odin_authored`), never for a trust decision. An outsider's comment that carries the marker is therefore ignored by intake *and* removed from the snapshot (amended 2026-12-03, QA chunk 5 F2).
- This rule decides who may *supply context*, not who may *start or unblock work* (which spends money). Starting work by `/odin` needs an insider association; being the issue author is not enough (ADR-0010).
- Issue *edits* are treated as trusted, because GitHub only allows the author or users with triage access to edit.

## Alternatives considered
- Show untrusted comments to the validator, labelled as low-trust: more context, but still an injection surface. Not worth it for the MVP.
- Trust `CONTRIBUTOR` as well: anyone with a merged PR would count, which is too broad.

## Consequences
- A helpful answer from an outsider is ignored until an insider or the author confirms it. That is intended.
- Agents downstream (developer, QA, reviewer) must also receive the trusted view, never the raw snapshot.
