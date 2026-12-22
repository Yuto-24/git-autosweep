# Git AutoSweep

[日本語](README.ja.md) · [Requirements](docs/requirements.md) · [v0.1.0 milestone](https://github.com/Yuto-24/git-autosweep/milestone/1)

Git AutoSweep is a planned CLI for keeping local Git branches and worktrees tidy across repositories. It will run on Linux and WSL, whether you create worktrees by hand or with a coding agent.

**Status** — The first release is in development. There is no installable release yet.

Choose which repositories to manage, preview the results, then enable automatic cleanup. The default schedule is once every 24 hours. You can protect exceptions and inspect what was removed, what needs review and what was kept.

For example, a merged branch can be removed after seven days if no work is at risk. A branch with unmerged changes and 90 days of inactivity is offered for review. Its age alone never authorizes deletion.

The first release will preserve recovery information for 30 days. This covers commits, branch names and worktree checkout locations. It does not back up files outside Git or delete remote branches.
