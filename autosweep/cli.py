import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

from .discovery import discover
from .git import InspectionError, Repository
from .policy import Policy
from .preview import busy_paths, items
from .settings import DAYS, MODES, PATHS, PORTABLE, STORAGE, Rule, Settings, canonical

MESSAGES = {
    "managed": ("Managed", "管理対象"),
    "pending": ("Needs approval", "登録承認待ち"),
    "unavailable": ("Unavailable", "確認不能"),
    "excluded": ("Excluded", "対象外"),
    "automatic": ("Automatic candidate", "自動削除候補"),
    "keep": ("Keep", "保持"),
    "review": ("Manual review", "手動確認"),
    "incomplete": ("Incomplete evidence", "確認情報が不足"),
    "protected": ("Protected", "保護対象"),
    "locked": ("Locked", "ロック中"),
    "linked": ("Required by a checkout", "作業環境が使用中"),
    "primary": ("Primary checkout", "主作業ディレクトリ"),
    "working_copy": ("Retained checkout", "作業環境を保持"),
    "usage_unknown": ("Cannot verify usage", "使用状況を確認できません"),
    "busy": ("In use", "使用中"),
    "operation": ("Git operation in progress", "Git 操作中"),
    "filter": ("Git filter in use", "Git フィルター使用中"),
    "index": ("Special index state", "インデックスの確認が必要"),
    "dirty": ("Local changes", "未保存の変更あり"),
    "files": ("Files outside Git", "Git 管理外のファイルあり"),
    "tree_only": ("Idle checkout only, keep branch", "未使用の作業環境のみ整理、ブランチは保持"),
    "detached": ("Detached commit reachable elsewhere", "別の参照から復元可能"),
    "detached_keep": ("Retain detached checkout", "ブランチに属さない作業環境を保持"),
    "github_offline": ("GitHub check required (--github)", "GitHub 照合が必要 (--github)"),
    "github_error": ("GitHub evidence unavailable", "GitHub 情報を確認できません"),
    "multiple_remotes": ("Ambiguous remotes", "リモートが複数存在"),
    "unknown_base": ("Unknown default branch", "デフォルトブランチ不明"),
    "shallow": ("Incomplete clone history", "履歴が一部のみ"),
    "stale": ("Tracking refs differ from GitHub", "追跡情報が GitHub と不一致"),
    "open": ("Open or draft PR", "未完了の PR あり"),
    "mismatch": ("PR and local work differ", "PR と手元の作業が不一致"),
    "closed": ("PR closed without merge", "未マージで終了した PR"),
    "other_base": ("Unverified merge target", "マージ先を確認できません"),
    "merged": ("Merged", "マージ済み"),
    "grace": ("Grace period", "猶予期間内"),
    "gone": ("Upstream missing", "上流ブランチが見つかりません"),
    "discarded": ("Explicitly discarded", "明示的に破棄済み"),
    "unused": ("No independent changes", "作成後の変更なし"),
    "unknown_date": ("Merge time unknown", "マージ時刻不明"),
    "undone": ("All changes undone", "変更取り消し済み"),
    "inactive": ("Inactive branch", "長期間未使用"),
    "unique": ("Unique history", "独自の履歴あり"),
}


def parser(ja):
    def text(en, jp):
        return jp if ja else en

    cli = argparse.ArgumentParser(
        prog="git autosweep",
        description=text("Read-only Git cleanup preview", "Git の整理候補を表示します（削除なし）"),
        allow_abbrev=False,
    )
    cli.add_argument("--lang", choices=["en", "ja"], help=text("display language", "表示言語"))
    commands = cli.add_subparsers(dest="command")
    setup = commands.add_parser("setup", help=text("choose repository scope", "管理範囲の設定"))
    setup.add_argument("mode", choices=MODES)
    setup.add_argument("paths", type=canonical, nargs="*")
    setup.add_argument("--storage", choices=STORAGE, default="all")
    setup.add_argument(
        "--exclude-local",
        action="store_true",
        help=text("skip local-only repositories", "リモートがない場合は除外"),
    )
    approve = commands.add_parser(
        "approve", help=text("approve a checkout", "検出したリポジトリを登録")
    )
    approve.add_argument("path", type=Path)
    for action, description in (
        ("protect", text("protect an exception", "保護を追加")),
        ("unprotect", text("remove a custom rule", "追加した保護を解除")),
    ):
        cmd = commands.add_parser(action, help=description)
        cmd.add_argument("kind", choices=PORTABLE + PATHS)
        cmd.add_argument("value")
        if action == "protect":
            cmd.add_argument("--days", type=int)
    grace = commands.add_parser("grace", help=text("change a waiting period", "猶予期間を変更"))
    grace.add_argument("rule", choices=DAYS)
    grace.add_argument("days", type=int)
    commands.add_parser("config", help=text("print settings", "設定を確認"))
    scan = commands.add_parser(
        "preview", help=text("list candidates without deleting", "削除せず候補を表示")
    )
    scan.add_argument(
        "--github", action="store_true", help=text("query GitHub via gh", "gh で GitHub を照合")
    )
    scan.add_argument(
        "--json",
        action="store_true",
        help=text("one JSON object per repository", "1行1リポジトリの JSON"),
    )
    scan.add_argument(
        "--discard",
        nargs=3,
        metavar=("CHECKOUT", "BRANCH", "FULL_TIP"),
        help=text(
            "mark this exact tip as discarded for this preview only (primary checkout path)",
            "主作業ディレクトリ・ブランチ名・完全な先端 ID を指定し、今回のみ破棄済みとして判定",
        ),
    )
    return cli


def configure(args, cfg, now):
    if args.command == "config":
        print(json.dumps(asdict(cfg), indent=2))
        return
    if args.command == "setup":
        cfg.paths = args.paths
        cfg.mode = args.mode
        cfg.storage = args.storage
        cfg.include_local = not args.exclude_local
        cfg.approvals.clear()
        cfg.write()
    elif args.command == "approve":
        if cfg.mode != "approve":
            raise ValueError("setup approve")
        repo = Repository.open(args.path)
        cfg.approvals[str(repo.path)] = repo.identity
        cfg.write()
    elif args.command == "grace":
        cfg.days[args.rule] = args.days
        cfg.write(shared=True)
    else:
        kind = args.kind
        value = canonical(args.value) if kind in PATHS else args.value
        if kind == "clone":
            saved = any(r.kind == kind and r.value == value for r in cfg.rules)
            if args.command == "protect" or (not saved and (Path(value) / ".git").exists()):
                value = str(Repository.open(Path(value)).path)
        cfg.rules = [r for r in cfg.rules if (r.kind, r.value) != (kind, value)]
        if args.command == "protect":
            if args.days is not None and args.days < 1:
                raise ValueError("--days")
            cfg.rules.append(Rule(kind, value, now + args.days * 86400 if args.days else 0))
        cfg.write(shared=kind in PORTABLE)


def preview(cfg, now, online, machine, ja, *, discard=None):
    try:
        busy = busy_paths()
    except OSError:
        busy = None
    discard_path = canonical(discard[0]) if discard else None
    failed = False
    if not machine:
        print(
            "プレビューのみ。削除は行いません。" if ja else "Preview only. Nothing will be removed."
        )
    for found in discover(cfg, now):
        report = {"path": str(found.path), "status": found.state, "items": []}
        if found.repo:
            try:
                policy = Policy(found.repo, cfg, now, online)
                if discard and discard_path == str(found.repo.path):
                    policy.discard = (discard[1], discard[2])
                report["items"] = [asdict(item) for item in items(found.repo, policy, busy)]
                if policy.problem:
                    report["status"] = policy.problem
            except (InspectionError, OSError, ValueError):
                report["status"] = "incomplete"
        status = report["status"]
        if status not in ("managed", "pending", "excluded", "github_offline") or any(
            item["reason"] in ("unavailable", "incomplete", "usage_unknown")
            for item in report["items"]
        ):
            failed = True
        if machine:
            print(json.dumps(report, sort_keys=True))
            continue
        print(f"{MESSAGES[status][ja]}  {report['path']!r}")
        for item in report["items"]:
            name = item["branch"] or "HEAD"
            if item["path"]:
                name += " @ " + item["path"]
            print(f"  {MESSAGES[item['action']][ja]}  {name!r}  {MESSAGES[item['reason']][ja]}")
            for path in item["files"]:
                print(f"    {path!r}")
    return int(failed)


def main(argv=None):
    locale = os.getenv("LC_ALL") or os.getenv("LC_MESSAGES") or os.getenv("LANG", "")
    language = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    language.add_argument("--lang", default=locale)
    options, _ = language.parse_known_args(argv)
    ja = options.lang.startswith("ja")
    args = parser(ja).parse_args(argv)
    try:
        cfg = Settings.load()
        now = int(time.time())
        if args.command in (None, "preview"):
            return preview(
                cfg,
                now,
                getattr(args, "github", False),
                getattr(args, "json", False),
                ja,
                discard=getattr(args, "discard", None),
            )
        configure(args, cfg, now)
        return 0
    except (
        InspectionError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        subprocess.SubprocessError,
    ) as exc:
        print(
            "確認できませんでした" if ja else "Unable to complete", repr(str(exc)), file=sys.stderr
        )
        return 2
