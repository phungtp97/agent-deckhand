# Roadmap

Ideas to build later, most of them borrowed from similar open-source
projects (surveyed 2026-12). Not scheduled; rough priority order.

## 1. One git worktree per task  ⚠️ real gap

Today two tasks on the same repo run in the same checkout and step on each
other (branch switches, half-written files, `.deckhand/out`).

- Worker creates `git worktree add <repos>/.worktrees/<tid> -b <task branch>`
  for each `agent.run`, runs the agent there, removes it when the task ends
  (keep it while the branch is unpushed, or until 📤 Push / Clear).
- Restart adoption must find the worktree from `logs/<tid>.json`.
- `--allow-repo` / protected-branch rules apply to the worktree as well.
- Allows parallel tasks on one repo; the hub can stop serialising them.

Seen in: Vibe Kanban, Claude Squad.

## 2. Discord approvals for claude and codex (ACP adapters)

Approvals over ACP work for agy. claude and codex fall back to print mode
unless `claude-code-acp` / `codex-acp` are installed.

- Study how OpenACP and Vicoa wire claude/codex into ACP (which adapters,
  how they map permission options and modes).
- Ship an install step (or doctor hint) for the adapters, then test the
  permission round trip with each.
- Map deckhand modes (auto/edits/ask) to each adapter's mode ids in
  `worker/acphost.py`.

Seen in: OpenACP, Vicoa.

## 3. Phone push notifications

Discord mentions are easy to miss. Optional push when a task needs approval,
fails, or finishes:

- ntfy (self-hostable, one HTTP POST) with Allow/Deny action buttons that
  call back to the hub over Tailscale.
- Config per profile; never put task text or code in the push body, only the
  task id, repo and a short title.

Seen in: Corral (ntfy Allow/Deny), Vicoa (mobile apps).

## 4. Keep task content out of Discord (end-to-end privacy)

Prompts, reports, logs and approval details travel through Discord in clear
text. Fine for personal repos, a concern for work repos.

- Option A: "private" repos post only a status line + a tailnet link to the
  hub's own page (`/tasks/<tid>`) that shows the full content.
- Option B: a small web UI on the hub (tailnet only) for prompts/approvals,
  Discord just pings.
- Look at Happy's E2E design for ideas.

Seen in: Happy.

## 5. Small web UI on the hub (mobile-friendly)

A tailnet-only page listing tasks, live log tail, approvals and Push — the
same actions as the Discord control panel. Pairs with 3 and 4, and gives
agent-pool's canvas a `/api/tasks?since=` to poll.

Seen in: Codeman, lfg (PWA), Paseo.

## Notes

- Features of other projects are taken from their READMEs, not tested.
- Sources: DisCode, OpenACP, Vicoa, Corral, Codeman, lfg, Paseo, Happy,
  Vibe Kanban, Claude Squad.
