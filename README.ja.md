# Git AutoSweep

[English](README.md) · [要件定義](docs/requirements.ja.md) · [v0.1.0 の開発状況](https://github.com/Yuto-24/git-autosweep/milestone/1)

Linux・WSL で複数の Git リポジトリを調べ、ローカルブランチと worktree の整理候補を表示します。

**開発中のプレビュー版です。** ブランチ、worktree、ファイルを削除するコマンドはありません。復旧・定期実行・削除は今後実装します。

## 試す

Python 3.11 以上、Git、pipx を用意し、このリポジトリのディレクトリで実行します。

```sh
pipx install .
git autosweep --lang ja preview
```

インストールせずに試す場合はソースのディレクトリで `python3 -m autosweep --lang ja preview` を実行します。テストは `python3 -m unittest discover -v` で実行できます。

初期設定前は現在のリポジトリが対象です。標準では外部に接続せず、GitHub での確認が必要なブランチは保持します。`gh api --slurp` に対応した認証済みの GitHub CLI がある場合、`git autosweep preview --github` で対象の GitHub リポジトリとブランチ名を github.com に問い合わせます。Git の fetch や push は行いません。保護対象の追跡情報が古い場合は、手元の clone を更新してから再実行してください。

`--lang en` で英語表示を選べます。`preview --json` ではリポジトリごとの状態と判定を1行ずつ出力します。一部の調査に失敗した場合は、他の結果も表示して終了コード1を返します。設定不備などのエラーでは2を返します。

## 管理範囲を1つ選ぶ

| コマンド | 動作 |
| --- | --- |
| `git autosweep setup explicit ~/project ~/other` | 個別に作業場所を登録 |
| `git autosweep setup directories ~/src` | 指定ディレクトリ内を再帰的に探索 |
| `git autosweep setup approve` | 検出後に `git autosweep approve /path/to/repo` で個別承認 |
| `git autosweep setup auto` | 新しく見つけたリポジトリも自動で対象に追加 |

再設定すると以前の管理範囲と個別の承認をリセットします。削除は有効になりません。探索には Linux の findmnt と lsblk（util-linux）を使います。端末全体を探索する場合は、標準でローカルストレージの読み取れる場所を調べます。`--storage system` でシステム領域、`--storage other` でその他の領域に限定できます。外付け・ネットワーク領域や WSL の 9p ドライブは探索しません。登録された worktree は探索範囲外でもたどり、別の clone は独立して扱います。リモートなしのリポジトリを除外する場合は設定時に `--exclude-local` を追加します。

## 例外を設定する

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

端末間で共有する場合は `$XDG_CONFIG_HOME/git-autosweep`（標準では `~/.config/git-autosweep`）の `shared.json` だけをコピーしてください。ブランチ名のパターン、所有者、リモート名、猶予期間が入ります。パス・管理範囲・承認情報を含む `device.json` は端末ごとに管理します。猶予期間は `merged`、`unused`、`undone`、`inactive`、`detached` ごとに日数で指定できます。

## 判定の読み方

- **自動削除候補** — マージから7日経過するなど、判定条件を満たしたものです。実際の削除は行いません。
- **手動確認** — 独自の変更を残したまま90日間使われていない場合などです。用途不明のファイルや Git の無視対象は、名前のみ表示します。現段階では生成物の破棄可否を自動認定しません。
- **保持** — 作業中・変更あり・ロック中・主作業環境のほか、判定に必要な情報が足りない場合も残します。保持する worktree が使うブランチも保護します。

履歴と手元の reflog を基に判定します。ローカルの基準ブランチは `main`、`master`、`trunk` に対応し、リモートのデフォルトも参照できます。履歴不足、複数のリモート URL、プロセスの閲覧制限などで判定を見送る場合があります。信頼できる作業環境で使用してください。Linux から見えない別環境の使用状況は保証できません。
