# agentic-fx

決定論的な資金保護コアと、取引判断・改善の二つの agent loop を組み合わせた FX 自動トレードシステムです。まずはペーパー運用で、設定と未完の手順を確認しながら育てます。

停止中の設定・記録を診断するときは `afx status`、稼働中 daemon の状態と未完の手順を見るときは `afx ctl status` を使います。daemon の生きた状態が必要かで入口を選ぶ全体の規則は、[CLI の置き場の原則](docs/operations/ops-api-2026-10-09.md#cli-placement-principle)を参照してください。

前提は Ubuntu 22 以降、Python 3.12 と uv、systemd user session、Node.js と `claude` または `codex` CLI、または llama-swap です。改善ループの隔離には Linux 6.18 以降 (Landlock ABI 8) が必要です。同梱 web の資金推移・戦略別の画面 (`GET /v1/performance`) を使うには、daemon が使う Python の SQLite が 3.42 以上である必要があります (Ubuntu 22.04 の標準は 3.37 なので、uv が入れる Python を使うか SQLite を更新します)。

```bash
git clone <repository-url> agentic-fx
cd agentic-fx
uv sync
uv run afx init
```

`afx init` が設定、user unit の設置、起動後確認までを案内します。やり直すときは `scripts/first-run-reset.sh` を使ってください。

どのディレクトリからも `afx` を打てるようにするには、clone 先で `uv tool install --editable <clone 先のパス>` を実行します (`~/.local/bin/afx` ができます。PATH に無いときは `uv tool update-shell`)。bash の補完は `afx completion bash > ~/.local/share/bash-completion/completions/afx` で置くと効きます (bash-completion が遅延読込します。無い環境では `~/.bashrc` に `eval "$(afx completion bash)"` でもよいですが、shell 起動ごとに afx を起動します)。作業 root は `--root <dir>`、環境変数 `AFX_ROOT`、今いる場所とその親の `config/settings.yaml` の順で決まります。詳しくは [初回起動の手順書](docs/operations/first-run-acceptance.md) を参照してください。

日常の確認は `afx ctl status` から始めます。操作 API の運用は [操作 API と afx ctl の運用](docs/operations/ops-api-2026-10-09.md) を参照してください。

## ニュース源

利用者が選んだ源を `afx news list`、`afx news add <name> <url>`、`afx news enable <name>`、`afx news disable <name>`、`afx news test <name>` で管理します。更新が止まった源は Discord (bot) に 1 回知らせ、`afx news list` に「更新なし <日数> 日」と出ます。自動では無効にしません。

| 名前 | URL | 取得方式 |
| --- | --- | --- |
| `nhk-keizai` | `https://www3.nhk.or.jp/rss/news/cat5.xml` | `feed` |
| `fxstreet-news` | `https://www.fxstreet.com/rss/news` | `feed` |

これは例であって推奨でも保証でもなく、各源の利用規約の確認は運用者の責任です。ニュース源を追加するかは運用者の判断です。User-Agent の URL は連絡先であり、責任の引き受けを意味しません。鍵を含む URL は `afx news add <name> -` で標準入力から渡せますが、DB には原文が平文で残り、引数なら shell 履歴に残ります。path に鍵を置く URL は `web` 方式で RAG に出るため、扱いは利用者の責任です。

設計は [全体設計](docs/superpowers/specs/archive/2026-07-25-agentic-fx-design.md) と [初期設定ウィザード設計](docs/superpowers/specs/archive/2026-10-12-first-run-wizard-design.md) にあります。秘密は `.env` のみに置きます。Anthropic API の従量課金は使いません。
