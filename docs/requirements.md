# Git AutoSweep v0.1.0 requirements

[日本語](requirements.ja.md) · [Release milestone](https://github.com/Yuto-24/git-autosweep/milestone/1)

This document describes planned behavior. Preserve work first, minimize routine actions and let users configure exceptions. The same rules apply to manual and agent-created work.

## 1. Scope

- Support Linux and WSL, with English and Japanese CLI output and READMEs.
- At setup, let users choose automatic discovery, discovery with approval for each new repository, selected directories or explicit repository registration. Automatic discovery includes newly found repositories without a separate prompt.
- Default discovery covers all local storage on the device. Users can narrow storage categories. External and network drive discovery is deferred.
- Include repositories without a remote by default, with an option to exclude them. Locate linked worktrees of managed repositories even outside discovery roots. Inaccessible storage never proves that a directory is gone.
- Treat each clone independently. A shared remote does not authorize applying one clone's cleanup decisions to another.
- Use Git history for local and non-GitHub repositories and GitHub PR information where applicable. Missing evidence for a required decision means keep the item.

## 2. Settings

Support shared preferences, device settings and exceptions. Allow users to reuse preferences across devices and change routine settings through the CLI without editing files. Keep cleanup rules common across projects. Require no mandatory account for local use.

Allow exclusions or protection by directory, individual clone, shared remote across clones, owner, organization, branch name, pattern or individual worktree. Support temporary protection. A protected item remains protected when a general cleanup rule matches.

Protect the default branch, branches explicitly protected on the remote, and these names by default.

`main`, `master`, `develop`, `dev`, `production`, `prod`, `staging`, `trunk`, `stable`, `release`, `release/*`

## 3. Branch decisions

Apply protection checks before cleanup. Automatic items require all safety checks and the applicable grace period. Review items require explicit approval. Kept items are excluded from deletion. The following periods are configurable defaults.

| Evidence | Outcome | Clock |
| --- | --- | --- |
| Merged into the default branch or a protected branch, including ordinary, squash, rebase and direct merges without a PR | Automatic | 7 days from merge |
| Created but never developed, with no unique work | Automatic | 7 days from creation |
| Independent commits exist but all changes have been undone | Automatic | 30 days from last change |
| User explicitly discarded the work | Automatic | No grace period |
| PR closed without merging and the local tip still matches the abandoned work | Automatic | No grace period |
| Inactive unmerged branch with unique work | Review | 90 days from last activity |
| Remote branch disappeared without other evidence | Review | No automatic deletion |
| Only merged into a temporary, unprotected branch | Keep | No qualifying merge |
| New commits after merge or PR closure, an open or draft PR, or active work | Keep | Earlier completion evidence no longer suffices |

Never use age alone to delete unique unmerged history. A reused branch name alone cannot establish a merge or abandonment. Closing a PR does not override an open replacement PR or local work. A missing remote-tracking ref does not authorize deleting the local branch.

## 4. Worktrees and local metadata

| Situation | Outcome |
| --- | --- |
| Linked worktree whose branch qualifies for deletion | Remove together only when both are safe |
| Idle linked worktree with committed work that can be recreated from its branch | Remove the worktree after 90 days of inactivity and keep the branch |
| Detached HEAD whose commit remains reachable elsewhere, with no unique work | Remove after 7 days of inactivity |
| Unknown files, credentials, local databases or other data outside Git that cannot be proven disposable | Review the entire worktree and identify the blocking files without showing their contents |
| Worktree directory proven permanently absent | Remove only the stale registration |
| Remote branch confirmed deleted | Remove the corresponding obsolete local tracking information |

- Keep the primary checkout, locked or protected worktrees, active sessions, running previews, staged or unstaged edits, in-progress Git operations and worktrees with uncertain usage. Keep a branch needed by a retained worktree. An open or draft PR also protects against worktree-only removal.
- Automatically discard dependencies, caches and build output only when confirmed reproducible. A name such as `dist/` or an ignore rule alone is insufficient. Unknown files require review. An incomplete inspection blocks deletion.
- Do not remove remote branches, stashes or tags. Do not infer abandonment from an offline remote or unmounted volume.

## 5. Removal and recovery

Recheck the target, its identity, current use and safety conditions immediately before deletion. Skip and report changed or unverifiable targets. Preserve the information and Git objects needed for recovery before removal. If recovery cannot be secured, keep the item.

For 30 days by default, support restoring deleted local branches, their commit histories, original worktree paths and checkout states, including detached HEAD. Refuse to overwrite existing work. Recovery must survive routine Git garbage collection. Do not retain a full copy of ignored, untracked or regenerated data. Explain this limitation before approval of manual removals.

## 6. Operation

- Offer a preview, manual cleanup and optional automatic runs. Enabling automatic cleanup is a separate user choice. A preview must not delete items.
- Run every 24 hours by default with an adjustable interval. Catch up after startup if a run was missed. Avoid overlapping runs.
- Print manual results in the terminal. Log automatic results without desktop notifications. Provide CLI access to review candidates, retention reasons, removal history, recovery and reclaimed disk space. Distinguish estimates from measured savings.
- An unreadable repository must not authorize deletion or prevent reporting results for other accessible repositories.

## 7. Later scope

Defer native Windows and macOS support, discovery on external and network drives, automatic settings synchronization, detailed per-project cleanup policies, desktop notifications, provider-specific integrations beyond GitHub, agent-specific integrations, Docker cleanup and other external cleanup integrations. A GUI and full backups of files outside Git are outside the product scope.
