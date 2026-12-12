"""状態の印とカード。値の分類 (割当表) と、印・カードの描画を分けて持つ。

分類は daemon の応答から取り出した生の値と厳密な型だけで行う。表に無い値・欠損・None・型違いは
必ず「? 不明」(色なし) で、正常には倒さない。翻訳や代替表示は分類の後に行い、置き換えた後の値は
分類に使わない。この表示は判断には使わない (決定論のコアは daemon 側)。
"""
from __future__ import annotations

import html
from collections.abc import Mapping, Sequence

OK, WARN, DANGER, NEUTRAL, UNKNOWN = "ok", "warn", "danger", "neutral", "unknown"
_SYMBOL = {OK: "○", WARN: "△", DANGER: "✕", NEUTRAL: "–", UNKNOWN: "?"}
_CLASS = {OK: "st ok", WARN: "st warn", DANGER: "st danger", NEUTRAL: "st", UNKNOWN: "st"}
UNKNOWN_WORD = "不明"

Verdict = tuple[str, str]  # (level, 語)


def mark(level: str, text: str) -> str:
    """level ごとの記号 + 語の印。level が不正・語が空なら不明の印にする。

    記号は文字として出す (CSS に頼らない)。不明の印は渡された語 (「不明 (<語>)」など) を残す。
    """
    if level not in _SYMBOL or not text:
        level, text = UNKNOWN, UNKNOWN_WORD
    return f'<span class="{_CLASS[level]}">{_SYMBOL[level]} {html.escape(text, quote=True)}</span>'


def render_verdict(verdict: Verdict) -> str:
    return mark(*verdict)


def cards(items: Sequence[tuple[str, str]]) -> str:
    """見出しと値 1 つのカードの列。値が空の項目は出さず、全部空なら列ごと出さない。

    値は escape 済みの HTML を渡す。見出しは固定の語。
    """
    shown = [f"<div><strong>{html.escape(label, quote=True)}</strong>{value}</div>"
             for label, value in items if value]
    return '<div class="kpi">' + "".join(shown) + "</div>" if shown else ""


_UNKNOWN: Verdict = (UNKNOWN, UNKNOWN_WORD)

# --- 語 → level の割当表。語の集合は語彙の写し (render・plugin_text など) と test が突き合わせる ---

# data (daemon の datafeed outage の state。定義は agentic_fx.datafeed.outage.DATA_STATES の写し)
DATA_STATES = {"ready": OK, "degraded": WARN, "restricted": WARN}
# data の案内の phase (定義は agentic_fx.datafeed.guidance_text.PHASES の写し)。停止・制限・待ちは
# DATA_STATES と同じく warn、読めないものは不明 (正常には倒さない)
DATA_PHASES = {"ready": OK, "resume_requested": WARN, "resume_rejected": WARN,
               "awaiting_resume": WARN, "stopped": WARN, "restricted": WARN,
               "recovering": WARN, "starting": WARN, "unknown": UNKNOWN}
DATA_PHASE_TEXT = {"ready": "停止なし", "resume_requested": "再開要求の判定待ち",
                   "resume_rejected": "再開要求が拒否", "awaiting_resume": "再開操作待ち",
                   "stopped": "停止中", "restricted": "制限中", "recovering": "自動解除の確認中", "starting": "起動待ち",
                   "unknown": UNKNOWN_WORD}
# bot の gateway health・calendar・worker・容量の語彙は、この表のキーが唯一の定義 (render が写さず導く)
BOT_HEALTH = {"healthy": OK, "unhealthy": DANGER, "stalled": DANGER, "stale": WARN, "unknown": WARN,
              "not_configured": NEUTRAL, "permanent-failure": DANGER}
CALENDAR = {"unknown": NEUTRAL, "fresh": OK, "stale": WARN}
WORKER = {"alive": OK, "stopped": DANGER, "start_failed": DANGER, "not_started": NEUTRAL,
          "unknown": NEUTRAL}
CAPACITY = {"ok": OK, "warn": WARN, "full": DANGER}


# plugin (一覧の配備列・詳細のカード)。語は plugin_text の写しと突き合わせる
DEPLOY = {"symlink": OK, "plain": OK, "unreadable": DANGER, "absent": NEUTRAL}
ADMISSION = {"loaded": OK, "excluded": WARN, "unapproved": WARN, "none": NEUTRAL,
             "unknown": NEUTRAL}
# improve (一覧の結果列・詳細のカード)
IMPROVE_RESULT = {"submitted": OK, "report": OK, "gate_failed": WARN, "failed": DANGER,
                  "observation": NEUTRAL}
# 承認詳細の status
APPROVAL_STATUS = {"approved": OK, "pending": WARN, "rejected": NEUTRAL, "expired": NEUTRAL,
                   "invalidated": NEUTRAL}


# performance (今の資金保護の状態)。語は daemon の performance 応答の写し
FILL_HOLD = {"kill_switch": DANGER, "unknown": UNKNOWN, "stale": WARN, "drawdown": DANGER,
             "account_record": DANGER, "account_unverified": WARN, "none": OK}
FRESHNESS = {"fresh": OK, "stale": WARN, "unknown": UNKNOWN}

# --- 表示の語。daemon の生の語を使う人の言葉に替える (分類はこの語に依らない)。Status と
# Performance はどちらもここから出す ---

# 鮮度・状態の語 (経済指標の calendar・bot の gateway・worker・最新記録の鮮度)
WORD_TEXT = {"fresh": "新しい", "stale": "古い", "unknown": UNKNOWN_WORD}
# 新規の約定を止めている理由。停止の語は弱めない
FILL_HOLD_TEXT = {"none": "止めていない", "kill_switch": "kill switch で停止",
                  "stale": "記録が古く停止", "drawdown": "DD 到達で停止",
                  "account_record": "口座記録の故障 (DD 記録を含む) で停止",
                  "account_unverified": "起動後の口座確認待ちで停止", "unknown": UNKNOWN_WORD}


def level_of(table: Mapping[str, str], raw: object) -> str:
    """表にある語の level。表に無い値・型違いは不明 (正常に倒さない)。"""
    return table[raw] if type(raw) is str and raw in table else UNKNOWN


def classify_word(table: Mapping[str, str], raw: object,
                  shown: Mapping[str, str] | None = None) -> Verdict:
    """表にある語だけを分類する。表に無い値・型違いは不明。

    語は既定ではそのまま出し、`shown` があれば分類の後に表示だけをその語に替える
    (替えた語は分類に使わない)。"""
    if type(raw) is str and raw in table:
        return table[raw], (shown.get(raw, raw) if shown else raw)
    return _UNKNOWN


_STATE_ERROR_REASONS = {"missing": "状態ファイルがありません",
                        "unreadable": "状態ファイルが読めません"}


def state_error_of(raw: object) -> str | None:
    """部分応答の理由の語。既知の 2 語以外は None (値は出さない)。"""
    value = raw.get("state_error") if type(raw) is dict else None
    return value if type(value) is str and value in _STATE_ERROR_REASONS else None


def classify_kill_switch(raw: object) -> Verdict:
    if type(raw) is not dict:
        return _UNKNOWN
    if raw.get("state_error") is not None:
        # 状態ファイルを読めない部分応答。record_only より先に見る (paper は常に伴う)
        reason = state_error_of(raw)
        return _UNKNOWN if reason is None else (
            UNKNOWN, f"{UNKNOWN_WORD} ({_STATE_ERROR_REASONS[reason]})")
    latched, reconcile = raw.get("latched"), raw.get("reconcile_required")
    if raw.get("record_only") is True:
        # paper の記録のみ。止めないので、残ったラッチ・印は主表示に使わない (別の診断で出す)
        if type(latched) is bool and type(reconcile) is bool:
            return OK, "記録のみ"
        return _UNKNOWN
    if latched is True:
        return DANGER, "作動中"
    if latched is not False:
        return _UNKNOWN
    if reconcile is True:
        return WARN, "解除の途中 (再起動で確定)"
    if reconcile is False:
        return OK, "解除"
    return _UNKNOWN


def kill_switch_leftover(raw: object) -> Verdict | None:
    """記録のみの間に state へ残ったラッチ・解除途中の印の診断 (取引には効いていない)。"""
    if type(raw) is not dict or raw.get("record_only") is not True:
        return None
    if raw.get("latched") is True or raw.get("reconcile_required") is True:
        return WARN, "旧ラッチの残り (取引には効いていません)"
    return None


ACCOUNT_RECORD = {"ok": (OK, "正常"), "unverified": (WARN, "確認待ち"),
                  "failed": (DANGER, "故障")}


def classify_account_record(raw: object) -> Verdict:
    """paper の口座記録 (DD 記録を含む) の状態。表に無い語・型違いは不明。"""
    record = raw.get("account_record") if type(raw) is dict else None
    state = record.get("state") if type(record) is dict else None
    return ACCOUNT_RECORD[state] if type(state) is str and state in ACCOUNT_RECORD else _UNKNOWN


def classify_cut_warning(raw: object) -> Verdict:
    """累積 cut 率の警告 (止めない警告)。読めない・型違いは不明。"""
    if type(raw) is not dict or raw.get("cuts_unavailable") is True:
        return _UNKNOWN
    cumulative = raw.get("cumulative")
    warning = cumulative.get("warning") if type(cumulative) is dict else None
    invalid = cumulative.get("invalid_rows") if type(cumulative) is dict else None
    if warning is True and type(invalid) is int and invalid > 0:
        return WARN, "警告 (台帳に不正な値があり、集計を信用できない)"
    if warning is True:
        return WARN, "警告 (閾値の3倍を超過)"
    if warning is False:
        return OK, "警告なし"
    return _UNKNOWN


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def classify_health(raw: object) -> Verdict:
    if type(raw) is not dict:
        return _UNKNOWN
    latched, failures = raw.get("latched"), _count(raw.get("failures"))
    if latched is True or (failures is not None and failures >= 1):
        return WARN, (f"異常の記録 {failures} 件" if failures else "異常の記録")
    if latched is False and failures == 0:
        return OK, "正常"
    return _UNKNOWN


def classify_data(raw: object) -> Verdict:
    return classify_word(DATA_STATES, raw.get("state") if type(raw) is dict else None)


def classify_data_phase(raw: object) -> Verdict:
    """案内の phase の印。表に無い語・型違いは不明 (ready にしない)。"""
    return classify_word(DATA_PHASES, raw.get("phase") if type(raw) is dict else None,
                         DATA_PHASE_TEXT)
