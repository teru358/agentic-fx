# ハーネスから afx を読む

claude / codex / opencode に、稼働中の afx を読む道具 (`afx mcp`) と手順書 (`skills/`) を足す。
道具は読取と、承認の確認 (`afx_confirm`) である。**成績と金額は、使うハーネスの提供元へ送られる。**

## 承認の確認画面

`afx_confirm` は、afx が作った材料と質問をハーネスの確認画面に出し、利用者が「承認して配備する」か「却下する」を
選んだときだけ決定を送る。ほかの操作はできない。

- 確認画面 (MCP の elicitation) に対応したハーネスだけで使える。非対応なら Discord か端末で決める。
- 材料は数画面に分かれ、画面ごとに「続ける」を選ぶ。Claude Code では → で開いて「続ける」を選び、Accept を押す。
- 端末の幅は 80 桁以上にする。狭いと文が切れる。
- **自動応答 (Elicitation の hook など) を設定しない。** afx は人の答えと区別できない。
- 同じ利用者の権限で鍵を読める process は、確認画面を通さずに決定を送れる。決定は Discord の知らせと `afx_health` で確かめる。

## 準備 (一度だけ)

1. daemon を止める。
2. `afx keys enroll supervisor` を実行する。
3. daemon を起動する。

`afx` はハーネスから実行できる場所 (PATH) に置く。以下の `<root>` は `config/settings.yaml` のある作業 root。

旧い版の afx へ戻す前は、下の「旧い版へ戻すとき」を先に行う。

## claude (plugin)

`harness/` が plugin の root である。

```sh
AFX_ROOT=<root> claude --plugin-dir <repository>/harness
```

plugin の MCP は `afx mcp` を起動する。作業 root は `AFX_ROOT`、無ければ起動した場所から上に探す。

## codex

```sh
codex mcp add afx -- afx --root <root> mcp
```

手順書は `skills/afx-check`・`skills/afx-review` を `$CODEX_HOME/skills/` (既定 `~/.codex/skills/`) へ
directory ごと複写する。

## opencode

```sh
opencode mcp add --global afx -- afx --root <root> mcp
```

手順書の置き場は **未確認**。`~/.claude/skills/` を読む可能性があるが、確かめていない。

## 確かめた範囲

| 項目 | 確かめ方 |
|---|---|
| claude の `--plugin-dir` | `claude --help` |
| claude の plugin manifest | `claude plugin validate` |
| claude の plugin が持つ MCP と手順書の認識 | `claude plugin validate` の一覧 (MCP `afx`、手順書 2 本)、`claude --plugin-dir ... mcp list` に `plugin:afx:afx` が出る |
| claude の `.mcp.json` の起動、道具の呼び出し | 未確認 (`mcp list` は folder の信用前は起動を確かめない) |
| `codex mcp add` の書式 | `codex mcp add --help` |
| codex の手順書の置き場 | 同梱 binary 内の文字列のみ。読み込みは未確認 |
| `opencode mcp add` の書式 | `opencode mcp add --help` |
| opencode の手順書の置き場と接続 | 未確認 |

## 旧い版へ戻すとき

`supervisor` を知らない版は、鍵の manifest にこの名前があると (失効済みでも) 操作 API を開かない。
`afx keys revoke supervisor` だけでは足りない。手順は `docs/operations/ops-api-2026-10-09.md` の 2.6 節。
