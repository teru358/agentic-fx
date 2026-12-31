# ハーネスから afx を読む

claude / codex / opencode に、稼働中の afx を読む道具 (`afx mcp`) と手順書 (`skills/`) を足す。
道具は読取と、改善の監理 (`afx_improve_run`)、依頼 (`afx_request`)、利用者の確認 (`afx_confirm`) である。**成績と金額は、使うハーネスの提供元へ送られる。**

## 相場の見取り図

`afx_market` は、主な通貨の強弱の順・銘柄ごとの日足と 4 時間足と 1 時間足の流れ・取引の多い価格帯 (近似。建玉ではない) の最新を返す。
今の状態の説明で、予測ではなく未採点。設定の `market_map.symbols` が空なら作られない。

## 改善の監理

`afx_improve` で指示の残りと各回の結果を読み、`afx_improve_run` で開始・続き・中止を送る。開始は、利用者が
目的 (1,000 字まで)・期限 (7 日以内) を決めたときだけである。回数 (1〜1000) は任意で、省くと期限まで続く。
ただし 1 回の呼び出しで次の回を始めるのは 24 時間までで (走行中の回は最後まで走る)、期限が先の指示は残り、続きを頼める。
有効な指示は 1 件で、期限・回数・連続 2 回の失敗・枠切れで afx が止める。開始時に `idle_limit` を指定すると、backtest も提出も無い回が指定回数続いても止める。省けば空振りでは止めない。始めた回は afx が走らせるので、
ハーネスは動き続けなくてよい。目的と補足に鍵などの秘密を書かない。

## 依頼

`afx_request` は、戦略の停止・取引方針の追加と書き換えと削除・ニュース源の追加と有効・無効・設定の反映の依頼を作る。作っただけでは何も
変わらない。頼まれて作った依頼は、続けて確認画面を開く。利用者は確認画面か Discord で決める (ニュース源の追加と設定の反映の承認は確認画面だけ)。
ニュース源の追加は、afx が URL を 1 回取得して確かめてから依頼にする。鍵の付いた URL は受けないので、会話に貼らず端末の `afx news add` で足す。課題の追加と取下げ (合わせて 24 時間に 20 件)、配備中の戦略の
再評価 (3 件) は確認なしで行う。対象は `afx_config` (方針・ニュース源・課題。URL は出ない) と `afx_strategies` で選ぶ。

## 確認画面

`afx_confirm` は、承認の番号か依頼の番号 (`r12`) を受ける。afx が作った材料と質問をハーネスの確認画面に出し、
利用者が承認か却下を選んだときだけ決定を送る。依頼の画面で `書いた文` と付いた行は、人やハーネスが書いた文、`外部の文` と付いた行は取得先の文である。

- 確認画面 (MCP の elicitation) に対応したハーネスだけで使える。非対応なら Discord か端末で決める (ニュース源の追加は端末の `afx news add` で足す)。
- 材料は 1〜数画面に分かれ、最後の画面で決める。確認済みの Claude Code では途中は Accept で進み、欄の無い最後の画面は Accept で承認、Decline は保留。選択肢が出る画面では選んでから Accept を押す。
- 端末の幅は 80 桁以上にする。狭いと文が切れる。
- **自動応答 (Elicitation の hook など) を設定しない。** afx は人の答えと区別できない。
- 同じ利用者の権限で鍵を読める process は、確認画面を通さずに決定を送れる。決定は Discord の知らせと `afx_health` で確かめる。

Claude Code を更新したら、repo で次を実行する (本番の afx にはつながない。1〜2 分)。

```sh
uv run --with pyte python harness/check_confirm_screen.py
```

合格したら、その版を `src/agentic_fx/ops/mcp_confirm.py` の `ONE_STEP_CLIENTS` に足す。足すまでは、選択肢の画面のまま動く。

## 準備 (一度だけ)

1. daemon を止める。
2. `afx keys enroll supervisor` を実行する。
3. daemon を起動する。

`afx` はハーネスから実行できる場所 (PATH) に置く。以下の `<root>` は `config/settings.yaml` のある作業 root。

旧い版の afx へ戻す前は、下の「旧い版へ戻すとき」を先に行う。

## 登録

登録は使うハーネスごとに一度だけ行う。その後は、どの folder で起動しても使える。登録の前に開いていた session には出ない。

| | 道具の登録 | 登録の確認 | 解除 |
|---|---|---|---|
| Claude Code | `claude mcp add --scope user afx -- afx --root <root> mcp` | `claude mcp get afx` | `claude mcp remove afx -s user` |
| Codex | `codex mcp add afx -- afx --root <root> mcp` | `codex mcp get afx` | `codex mcp remove afx` |
| opencode | `opencode mcp add --global afx -- afx --root <root> mcp` | `opencode mcp list` | 設定 file (`~/.config/opencode/`) の `afx` の項を消す |

afx が取引判断や改善のために起動するハーネスは、この登録を読まない。

### 手順書

道具の登録では手順書 (`skills/afx-check`・`skills/afx-improve`・`skills/afx-plugin`・`skills/afx-request`・`skills/afx-review`) は入らない。symlink にすると afx の更新に追従する。

```sh
# Claude Code (Codex は ~/.claude/skills を ~/.codex/skills に替える)
mkdir -p ~/.claude/skills
ln -s <repository>/harness/skills/afx-check ~/.claude/skills/afx-check
ln -s <repository>/harness/skills/afx-improve ~/.claude/skills/afx-improve
ln -s <repository>/harness/skills/afx-plugin ~/.claude/skills/afx-plugin
ln -s <repository>/harness/skills/afx-request ~/.claude/skills/afx-request
ln -s <repository>/harness/skills/afx-review ~/.claude/skills/afx-review
```

外すときは symlink だけを消す。opencode の置き場は未確認。

### 使い方

- 「afx は正常に動いている？」と聞く → 状態・建玉・異常を読んで答える。
- 「明日の夜まで、出来高の指標を軸に 6 回まで改善して」と頼む → 範囲を確かめて始め、次に聞かれたときに結果を見て続きを決める。
- 「この戦略を止めて」「この方針を足して」「このニュースソースを追加して、URL: …」と頼む → 依頼を作り、続けて確認画面が出る。自分で選ぶ。
- 「指標を更新したから戦略を再ロックして」「この Pine script を plugin にして」と頼む → 人の候補を作って提出し、承認待ちにする。道具でなく端末の `afx plugin` を使う。
- 「承認待ちを見て」と頼む → 材料を読んで推奨を書く。「決める」と言うと確認画面が出て、自分で選ぶ。

### 登録せずに試す (Claude Code)

```sh
AFX_ROOT=<root> claude --plugin-dir <repository>/harness
```

道具と手順書の両方が、その session だけに入る。登録と併用しない (同じ道具が 2 組出る)。

## 確かめた範囲

| 項目 | 確かめ方 |
|---|---|
| claude の `--plugin-dir` | `claude --help` |
| claude の plugin manifest | `claude plugin validate` |
| claude の plugin が持つ MCP と手順書の認識 | `claude plugin validate` の一覧 (MCP `afx`、当時は手順書 2 本。現在の 5 本のうち後から足した手順書は未確認)、`claude --plugin-dir ... mcp list` に `plugin:afx:afx` が出る |
| claude の `.mcp.json` の起動、道具の呼び出し | 未確認 (`mcp list` は folder の信用前は起動を確かめない) |
| claude の `--scope user` の登録と symlink の手順書 | 新しい session で状態を聞き、`afx_health`・`afx_positions` の応答と当時の手順書 2 本の認識を確かめた (現在は 5 本) |
| 3 つのハーネスの確認画面 (`afx_confirm`) | 隔離した環境で承認・却下・取消しを確かめた。手順書は入れていない |
| 3 つのハーネスの依頼の画面 | 隔離した環境で確かめた。方針の追加の承認は 3 つとも、戦略の停止の承認は claude、却下は codex、取消しは opencode |
| 番号を数か `r12` で受ける形への変更後の承認の画面 | 隔離した環境で、却下は claude、承認は codex と opencode で確かめた |
| `codex mcp add`・`get`・`remove` の書式 | `codex mcp --help`。登録は未実施 |
| codex の手順書の置き場 | 同梱 binary 内の文字列のみ。読み込みは未確認 |
| `opencode mcp add`・`list` の書式 | `opencode mcp --help`。登録は未実施 |
| opencode の手順書の置き場 | 未確認 |

## 旧い版へ戻すとき

`supervisor` を知らない版は、鍵の manifest にこの名前があると (失効済みでも) 操作 API を開かない。
`afx keys revoke supervisor` だけでは足りない。手順は `docs/operations/ops-api-2026-10-09.md` の 2.6 節。
