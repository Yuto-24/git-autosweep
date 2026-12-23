# Git AutoSweep

[日本語](README.ja.md) · [Requirements](docs/requirements.md) · [v0.1.0 milestone](https://github.com/Yuto-24/git-autosweep/milestone/1)

Preview which local branches and linked worktrees can be cleaned up across Git repositories on Linux and WSL.

**Development preview** — No command removes branches, worktrees or files. Recovery, scheduling and actual cleanup are still under development.

## Try it

With Python 3.11+, Git and pipx, run these commands from a checkout of this repository.

```sh
pipx install .
git autosweep preview
```

Without installing, run `python3 -m autosweep preview` from the source directory. Run tests with `python3 -m unittest discover -v`.

The default scope before setup is the current repository. Preview is offline by default. GitHub branches are kept pending verification. Use `git autosweep preview --github` with an authenticated GitHub CLI supporting `gh api --slurp` to look up the selected GitHub repositories and their branch names on github.com. It never fetches or pushes Git refs. If protected tracking refs are stale, update your clone and retry.

Use `git autosweep --lang ja preview` for Japanese. With `preview --json`, each line is one repository with a status and a list of decisions. An incomplete repository scan exits with code 1 after reporting other results. Invalid settings or setup errors return 2.

## Choose one scope

| Command | Behavior |
| --- | --- |
| `git autosweep setup explicit ~/project ~/other` | Register specific checkout paths |
| `git autosweep setup directories ~/src` | Find repositories recursively inside selected directories |
| `git autosweep setup approve` | Discover repositories and wait for `git autosweep approve /path/to/repo` |
| `git autosweep setup auto` | Include newly discovered repositories automatically |

Setup replaces the previous scope and clears individual approvals. It never enables deletion. Discovery uses Linux findmnt and lsblk (util-linux). Device discovery covers accessible directories on local storage by default. Restrict it with `--storage system` or `--storage other`. External and network mounts, including WSL 9p drives, are skipped. Registered worktrees can live outside scan roots. Clones remain independent. Add `--exclude-local` during setup to exclude repositories without remotes.

## Customize exceptions

```sh
git autosweep protect branch 'wip/*'
git autosweep protect owner example-org
git autosweep protect remote github.com/example-org/example-repo
git autosweep protect directory ~/archives
git autosweep protect clone ~/project
git autosweep protect worktree ~/review --days 14
git autosweep unprotect clone ~/project
git autosweep grace merged 14
git autosweep config
```

Share only `shared.json` in `$XDG_CONFIG_HOME/git-autosweep` (default `~/.config/git-autosweep`). It contains branch patterns, owners, remote names and grace periods. Keep `device.json` with paths, scope and approvals on the device. The grace settings in days are `merged`, `unused`, `undone`, `inactive` and `detached`.

## Interpret results

- **Automatic candidate** means the preview found matching evidence, such as a verified merge older than seven days. It grants no authority to delete.
- **Manual review** covers cases such as 90 days of inactivity with unique history. Unknown or ignored files are listed by name only. This build does not certify generated files as disposable.
- **Keep** protects active, dirty, locked or primary checkouts and uncertain cases. A retained worktree also protects its branch.

The preview relies on available history and local reflogs. It recognizes conventional local base names (`main`, `master`, `trunk`) and can use the remote default. Missing evidence, multiple remote URLs or restricted process visibility can prevent classification. Use trusted checkouts. The preview cannot verify every activity outside the visible Linux process namespace.
