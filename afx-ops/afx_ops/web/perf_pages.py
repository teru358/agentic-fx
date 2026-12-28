"""資金推移の画面 (/performance)。今の資金保護の状態・資金推移の図・数字・印の表を出す。

daemon の応答のうち、ここで名指しした field だけを表示する。上位の型は request の
`_check_reply_shape` が見ており、個々の値の異常はここで「不明」にする (正常には倒さない)。
"""
from __future__ import annotations

import html
import math
import re
from collections.abc import Mapping

from afx_ops import display_time
from afx_ops.display_zone import zone_of
from afx_ops.web import marks, render, svg, tabs

PATH = "/performance"
RANGES = ("7d", "30d", "90d", "all")
DEFAULT_RANGE = "30d"
RANGE_LABELS = {"7d": "7 日", "30d": "30 日", "90d": "90 日", "all": "全期間"}

MAX_MARKS = 20
MAX_PAPER_DD_MARKS = 20   # 作動 (paper_dd) の印は他の印とは別枠 (daemon と同じ)
# 資金推移の画面の合計と、印の表の部品の予算 (UTF-8 byte)
PAGE_BUDGET_BYTES = 60 * 1024
MARKS_BUDGET_BYTES = 7 * 1024
# 戦略別の画面の合計と、戦略の表の部品の予算 (UTF-8 byte)
STRATEGY_PAGE_BUDGET_BYTES = 48 * 1024
STRATEGY_TABLE_BUDGET_BYTES = 22 * 1024

UNKNOWN = "不明"
EQUITY_EMPTY = ("この期間の記録はありません。期間を広げるか、daemon が動いているかを "
                "Status 画面で確かめてください")
NONE_TEXT = "–"
BIG = 1e12
COUNT_LIMIT = 10 ** 15
_CURRENCY = re.compile(r"[A-Za-z0-9_.-]{1,16}\Z")

FILL_HOLD_NOTE = {
    "kill_switch": "kill switch が作動中、または解除の途中です",
    "unknown": "状態を読めないため、止まっていないとは言えません",
    "stale": "最新の記録が古いため止まっています",
    "drawdown": "DD が作動の水準に届いています",
    "account_record": "口座記録の故障 (DD 記録を含む) のため止まっています",
    "account_unverified": "起動後の口座確認待ちのため止まっています (故障ではありません)",
    "none": "止める理由は見つかっていません",
}
MARK_KINDS = {"latched": ("✕", "作動"), "released": ("↑", "解除"),
              "rebase": ("▽", "HWM の付け直し"), "cashflow": ("◇", "入出金"),
              "unknown_hwm_drop": ("△", "不明な HWM 下降"),
              "paper_dd": ("◆", "作動 (記録のみ)")}
TIME_SOURCES = {"state": "今の状態の記録", "ledger": "付け直しの台帳", "event_ts": "通知の記録",
                "trip_ledger": "作動の台帳",
                "snapshot": "口座の記録"}
MARK_HEADERS = ("種別", "位置", "実時刻", "記録時刻", "台帳の位置", "操作時刻", "世代", "出所")


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _number(value: object) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _unsigned_zero(text: str) -> str:
    """書式で 0 になった値 (-0.00 など) から符号を落とす。"""
    return text[1:] if text.startswith("-") and not any(c in "123456789" for c in text) else text


def _amount(value: object) -> str:
    number = _number(value)
    if number is None:
        return UNKNOWN
    return f"{number:.2e}" if abs(number) >= BIG else _unsigned_zero(f"{number:.2f}")


def _percent(value: object) -> str:
    number = _number(value)
    if number is None:
        return UNKNOWN
    return f"{number:.2e}%" if abs(number) >= BIG else _unsigned_zero(f"{number:.1f}") + "%"


def _count(value: object) -> str:
    if type(value) is not int or value < 0:
        return UNKNOWN
    if value < COUNT_LIMIT:
        return str(value)
    try:
        return f"{float(value):.2e}"
    except OverflowError:
        return UNKNOWN


def _elapsed(value: object) -> str:
    """経過の長さ。60 秒以上は大きい単位 (日・時間・分) を先に出し、秒は括弧に残す。"""
    number = _number(value)
    if number is None or number < 0:
        return UNKNOWN
    if number >= BIG:
        return f"{number:.2e} 秒"
    seconds = round(number)
    if seconds < 60:
        return f"{seconds} 秒"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    parts = [f"{n} {unit}" for n, unit in ((days, "日"), (hours, "時間"), (rest // 60, "分")) if n]
    return " ".join(parts) + f" ({seconds} 秒)"


def _time(value: object, tz: str) -> str:
    converted = display_time.convert_time(value, tz, display_time.PRECISION_SECOND)
    return _esc(converted.text) if converted.ok else UNKNOWN


def _optional_time(value: object, tz: str) -> str:
    return NONE_TEXT if value is None else _time(value, tz)


def _currency(data: Mapping[str, object]) -> str:
    value = data.get("account_currency")
    return value if type(value) is str and _CURRENCY.fullmatch(value) else ""


def _dict(value: object) -> dict:
    return value if type(value) is dict else {}


def range_href(tab: str, range_key: str) -> str:
    """期間の link。既定の tab と既定の期間は query に出さない。"""
    item = next(i for i in tabs.TABS[PATH] if i.name == tab)
    carry = {"range": range_key} if range_key != DEFAULT_RANGE else None
    return tabs._href(PATH, item, carry or {}, omit_default=True)


def _range_links(tab: str, range_key: str) -> str:
    links = []
    for key in RANGES:
        label = RANGE_LABELS[key]
        if key == range_key:
            links.append(f'<a href="{range_href(tab, key)}" aria-current="page">'
                         f"<strong>{label}</strong></a>")
        else:
            links.append(f'<a href="{range_href(tab, key)}">{label}</a>')
    return "<p>期間: " + " / ".join(links) + "</p>"


# --- 注意 -----------------------------------------------------------------------------

def _warnings(data: Mapping[str, object]) -> str:
    lines = []
    other = data.get("other_sources")
    if type(other) is int and other > 0:
        lines.append(f"paper 以外の記録が {_count(other)} 行あります。この画面は paper だけを描いています")
    quality = _dict(data.get("quality"))
    drops = quality.get("unknown_hwm_drops")
    if type(drops) is int and drops > 0:
        lines.append(f"不明な HWM 下降が {_count(drops)} 件あります。台帳にも入出金にも説明できない下降です")
    if quality.get("partial") is True:
        lines.append("一部の記録を読めていません。集計は読めた分だけです")
    bad = [(label, quality.get(key)) for label, key in
           (("口座の記録", "invalid_snapshots"), ("印", "invalid_marks"))]
    shown = [f"{label} {_count(value)} 件" for label, value in bad if type(value) is int and value > 0]
    if shown:
        lines.append("読めない記録は除外しました (" + "、".join(shown) + ")")
    return "".join(f'<p><span class="st warn">△ 注意</span> {_esc(line)}</p>' for line in lines)


# --- 今の状態 ---------------------------------------------------------------------------

def _word_card(table: Mapping[str, str], raw: object,
               shown: Mapping[str, str]) -> tuple[str, str | None]:
    """表にある語だけ分類し、表示の語に替えた印を返す。表に無い値は不明 (正常に倒さない)。"""
    known = raw if type(raw) is str and raw in table else None
    return marks.render_verdict(marks.classify_word(table, raw, shown)), known


def _supports_none(current: Mapping[str, object], tz: str) -> bool:
    """「止める理由なし」と出してよいのは、kill switch が解除と読め、最新記録が新鮮で、
    必要な 2 つの時刻が読め、応答の中の経過秒数・DD・equity が停止条件に反しないときだけ。
    欠ける・矛盾するなら不明に倒す。判定の作り直しはここまでで、以上は daemon を正とする。"""
    record_only = current.get("record_only") is True
    ks_ok = (marks.OK, "記録のみ") if record_only else (marks.OK, "解除")
    if record_only and _dict(current.get("account_record")).get("state") != "ok":
        return False
    if not (marks.classify_kill_switch(current.get("kill_switch")) == ks_ok
            and current.get("snapshot_freshness") == "fresh"
            and _time(current.get("snapshot_at"), tz) != UNKNOWN
            and _time(current.get("state_fetched_at"), tz) != UNKNOWN):
        return False
    age = _number(current.get("snapshot_age_sec"))
    limit = _number(current.get("snapshot_max_age_min"))
    dd = _number(current.get("dd_pct"))
    threshold = _number(current.get("kill_pct"))
    level = _number(current.get("kill_level"))
    headroom = _number(current.get("headroom"))
    if None in (age, limit, dd, threshold, level, headroom):
        return False
    if record_only:  # DD では止めないので、閾値との比較は条件に入れない
        return age <= limit * 60 and level + headroom > 0
    return age <= limit * 60 and dd < threshold and level + headroom > 0


def _current(data: Mapping[str, object], tz: str) -> str:
    current = _dict(data.get("current"))
    unit = _currency(data)
    suffix = f" {unit}" if unit else ""
    kill_switch = current.get("kill_switch")
    record_only = current.get("record_only") is True
    generation = _dict(kill_switch).get("generation")
    raw_hold = current.get("fill_hold")
    contradicted = raw_hold == "none" and not _supports_none(current, tz)
    hold, hold_word = _word_card(marks.FILL_HOLD, None if contradicted else raw_hold,
                                 marks.FILL_HOLD_TEXT)
    if hold_word is not None:
        hold += " " + _esc(FILL_HOLD_NOTE[hold_word])
    elif contradicted:
        hold += " " + _esc("他の値と合わず、止める理由がないとは言えません")
    fresh, _ = _word_card(marks.FRESHNESS, current.get("snapshot_freshness"), marks.WORD_TEXT)

    def money(value: object) -> str:
        text = _amount(value)
        return text if text == UNKNOWN else _esc(text + suffix)

    items = [
        ("kill switch", marks.render_verdict(marks.classify_kill_switch(kill_switch))),
        ("新規の約定", hold),
        ("DD", _esc(_percent(current.get("dd_pct")))),
        ("閾値 (DD)", _esc(_percent(current.get("kill_pct")))),
        (("次の作動の水準", money(current.get("kill_level"))) if record_only
         else ("作動の水準", money(current.get("kill_level")))),
        (("次の作動まで", money(current.get("headroom"))) if record_only
         else ("余裕", money(current.get("headroom")))),
        ("最新記録の鮮度", fresh),
        ("最新記録からの経過", _esc(_elapsed(current.get("snapshot_age_sec")))),
        ("世代", _count(generation)),
    ]
    limit = _number(current.get("snapshot_max_age_min"))
    if type(current.get("snapshot_max_age_min")) is bool or limit is None or limit <= 0:
        stale = "最新記録が古い場合は古い記録として扱います。"
    else:
        stale = f"{limit:g} 分を超えた最新記録は古い記録として扱います。"
    if record_only:
        notes = ("<p>paper は DD で取引を止めません。作動の水準に届くと作動を記録して HWM を付け直します"
                 "(次の作動まで = equity と作動の水準の差)。新規の約定が止まっているかどうかは"
                 "「新規の約定」の欄が示します。" + stale + "</p>")
    else:
        notes = ("<p>余裕が正でも解除されたとは限りません。新規の約定が止まっているかどうかは"
                 "「新規の約定」の欄が示します。" + stale + "</p>")
    notice = (f"<p>状態の取得時刻: {_time(current.get('state_fetched_at'), tz)} / "
              f"最新記録の時刻: {_time(current.get('snapshot_at'), tz)}</p>"
              "<p>この画面は自動で更新しません。今の状態は再読み込みか Status 画面 (自動で更新) で"
              '確かめてください (<a href="/">Status 画面を開く</a>)</p>')
    return '<section class="now"><h2>今の状態</h2>' + notice + marks.cards(items) + notes + "</section>"


# --- 数字で読む ------------------------------------------------------------------------

def _stats(data: Mapping[str, object], tz: str) -> str:
    stats = _dict(data.get("stats"))
    if "first_at" in stats and "last_at" in stats and stats["first_at"] is None \
            and stats["last_at"] is None:
        return ""
    unit = _currency(data)
    rows = []
    for label, name in (("equity", "equity"), ("balance", "balance")):
        cells = [_amount(stats.get(f"{name}_{key}")) for key in ("first", "last", "min", "max")]
        rows.append(f"<tr><td>{label}</td>" + "".join(f"<td>{_esc(c)}</td>" for c in cells)
                    + "</tr>")
    table = ('<table class="num"><thead><tr><th>項目</th><th>期間の初め</th><th>期間の終わり</th>'
             "<th>最小</th><th>最大</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>")
    first, last = _time(stats.get("first_at"), tz), _time(stats.get("last_at"), tz)
    scope = UNKNOWN if first == last == UNKNOWN else f"{first} 〜 {last}"
    span = (f"<p>記録の範囲: {scope}" + (f" (単位: {_esc(unit)})" if unit else "") + "</p>")
    def peak_line(label: str, value: object, at: object) -> str:
        peak, peak_at = _esc(_percent(value)), _time(at, tz)
        if peak == UNKNOWN:
            peak_text = UNKNOWN
        else:
            peak_text = f"{peak} ({peak_at})" if peak_at != UNKNOWN else f"{peak} (時刻は不明)"
        return f"<p>{label}: {peak_text}</p>"
    if "equity_dd_max" in stats:  # HWM の付け直しに依らない値と、HWM 基準の値を別のラベルで並べる
        drawdown = (peak_line("最大 DD (equity の実高値から)", stats.get("equity_dd_max"),
                              stats.get("equity_dd_max_at"))
                    + peak_line("最大 DD (記録上の HWM 基準。HWM を付け直すと小さく出ます)",
                                stats.get("dd_max"), stats.get("dd_max_at")))
    else:  # 旧 daemon
        drawdown = peak_line("最大 DD", stats.get("dd_max"), stats.get("dd_max_at"))
    return "<section><h2>数字で読む</h2>" + table + span + drawdown + "</section>"


def _cuts(data: Mapping[str, object]) -> str:
    """HWM の cut の累積。自動の作動と手動の付け直しの台帳を別枠で出し、合算は警告の判定だけ。
    旧 daemon (cuts が無い) では出さない。"""
    if "cuts" not in data:
        return ""
    cuts = _dict(data.get("cuts"))
    trips, manual, cumulative = (_dict(cuts.get(k)) for k in ("trips", "manual_rebases",
                                                               "cumulative"))
    rows = [("paper の作動 (自動、記録のみ)", trips), ("手動の HWM 付け直し", manual)]
    body = "".join(
        f"<tr><td>{_esc(label)}</td><td>{_count(item.get('count'))}</td>"
        f"<td>{_esc(_percent(item.get('rate_sum')))}</td></tr>" for label, item in rows)
    table = ('<table class="num"><thead><tr><th>台帳</th><th>回数</th><th>各回率の合計</th></tr>'
             "</thead><tbody>" + body + "</tbody></table>")
    verdict = marks.render_verdict(marks.classify_cut_warning(
        {"cumulative": cumulative} if cumulative else None))
    total = (f"<p>累積 cut 率 (2 つの台帳の合計): {_esc(_percent(cumulative.get('rate_sum')))} / "
             f"警告の水準 (今の閾値の 3 倍): {_esc(_percent(cumulative.get('limit_pct')))} {verdict}</p>")
    note = ("<p>累積の警告は止めません。各回率は閾値に近いので、3〜4 回目以降は警告が出続けるのが"
            "通常です。</p>")
    return "<section><h2>HWM の cut の累積</h2>" + table + total + note + "</section>"


# --- 印の表 ------------------------------------------------------------------------------

def _kind_cell(kind: object) -> str:
    if type(kind) is str and kind in MARK_KINDS:
        symbol, word = MARK_KINDS[kind]
        return _esc(f"{symbol} {word}")
    return _esc(f"? {UNKNOWN}")


def _generation_cell(value: object) -> str:
    return NONE_TEXT if value is None else _count(value)


def _mark_row(item: Mapping[str, object], tz: str) -> str:
    source = item.get("time_source")
    cells = [_kind_cell(item.get("kind")), _time(item.get("plot_at"), tz),
             _optional_time(item.get("occurred_at"), tz),
             _optional_time(item.get("recorded_at"), tz),
             _optional_time(item.get("book_at"), tz),
             _optional_time(item.get("applied_at"), tz), _generation_cell(item.get("generation")),
             _esc(TIME_SOURCES[source]) if type(source) is str and source in TIME_SOURCES
             else UNKNOWN]
    return "<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"


def _mark_items(data: Mapping[str, object]) -> list[dict]:
    raw = data.get("marks")
    return [item for item in raw if type(item) is dict] if type(raw) is list else []


def _shown_marks(data: Mapping[str, object]) -> tuple[list[dict], int]:
    """表と図に出す印と、この関数で省いた数。作動 (paper_dd) とそれ以外を別々の上限で切る。"""
    items = _mark_items(data)
    others = [m for m in items if m.get("kind") != "paper_dd"][:MAX_MARKS]
    trips = [m for m in items if m.get("kind") == "paper_dd"][:MAX_PAPER_DD_MARKS]
    keep = {id(m) for m in others} | {id(m) for m in trips}
    shown = [m for m in items if id(m) in keep]
    return shown, len(items) - len(shown)


def _marks_section(data: Mapping[str, object], tz: str, *, table: bool = True) -> str:
    shown, omitted = _shown_marks(data)
    daemon_omitted = data.get("marks_omitted")
    if type(daemon_omitted) is int and daemon_omitted > 0:
        omitted += daemon_omitted
    more = f"<p>ほか {_count(omitted)} 件</p>" if omitted > 0 else ""
    heading = "<section><h2>印</h2>"
    if not shown:
        return heading + "<p>印はありません</p>" + more + "</section>"
    omitted_note = f"<p>印の表 ({len(shown)} 件) は表示の上限を超えたため省きました</p>"
    if table:
        body = ("<table><thead><tr>" + "".join(f"<th>{name}</th>" for name in MARK_HEADERS)
                + "</tr></thead><tbody>" + "".join(_mark_row(item, tz) for item in shown)
                + "</tbody></table>")
        # 表の部品の予算は、見出しと省略数の注記を含めた byte 数で見る
        if len((heading + body + more + "</section>").encode("utf-8")) <= MARKS_BUDGET_BYTES:
            return heading + body + more + "</section>"
    return heading + omitted_note + more + "</section>"


# --- 図 ------------------------------------------------------------------------------------

def _figure(data: Mapping[str, object], tz: str, *, draw: bool = True) -> str:
    """資金推移の図の枠。描けない・予算を超えた図は説明文にし、固定文と注記は必ず残す。"""
    stats = _dict(data.get("stats"))
    empty = "first_at" in stats and "last_at" in stats and stats["first_at"] is None \
        and stats["last_at"] is None
    if draw:
        chart = svg.draw_equity(data, tz, _shown_marks(data)[0])
    else:
        chart = svg.Chart("", None, (svg.NOTE_LINES_OVER,))
    if chart.svg:
        lines = list(chart.notes)
    else:
        lines = [EQUITY_EMPTY if empty and not chart.span else chart.notes[0]]
    body = ('<div class="scroll">' + chart.svg + "</div>" if chart.svg else "") + "".join(f"<p>{_esc(line)}</p>" for line in lines)
    if chart.svg and chart.span is not None:
        unit = _currency(data)
        body += (f"<p>横軸: 表示 tz の時刻 ({_esc(chart.span[0])} 〜 {_esc(chart.span[1])})、"
                 "縦軸: 口座通貨の金額" + (f" ({_esc(unit)})" if unit else "") + "</p>")
    omissions = _dict(data.get("omissions"))
    omitted = [(label, omissions.get(key)) for label, key in (("線の点", "equity_points"),
                                                              ("HWM の段", "hwm_steps"))]
    shown = [f"{label} {_count(value)}" for label, value in omitted
             if type(value) is int and value > 0]
    if shown:
        body += ("<p>図は一部を間引いています (" + _esc("、".join(shown))
                 + ")。下の数字は間引く前の集計です</p>")
    body += "<p>線は時間で束ねた表示で、判定の根拠ではありません。</p>"
    return "<section><h2>資金推移の図</h2>" + body + "</section>"


# --- 注記 ----------------------------------------------------------------------------------

def _notes(data: Mapping[str, object], tz: str) -> str:
    since = data.get("marks_since")
    if since is None:
        history = "kill switch の印は記録がある分だけです。event の記録はありません"
    else:
        history = f"kill switch の印は記録がある分だけです。event の記録は {_time(since, tz)} 以降です"
    items = [
        "kill switch は、equity が作動の水準以下のときに建てる判断が出ると作動します。"
        "線を割っただけでは印は付きません",
        history,
        "期間内にも履歴の欠けがあり得ます",
        "同じ時間の中で equity が作動の水準をいつ割ったかまでは描いていません",
        "event だけから分かる印は、作動 / 解除を記録した時刻です。通知の時刻を状態が変わった時刻とは"
        "断定しません",
    ]
    if _dict(data.get("current")).get("record_only") is True:
        items.append("◆ 作動 (記録のみ) は paper の DD 作動の地点です。止めずに記録して HWM を付け直した"
                     "地点で、kill switch の作動 (✕) とは別です。HWM を付け直すので、記録上の HWM "
                     "基準の DD は実際の下落より小さく出ます (equity の実高値からの最大 DD を併記)")
    return "<section><h2>注記</h2><ul>" + "".join(f"<li>{line}</li>" for line in items) + "</ul></section>"


# --- 画面 --------------------------------------------------------------------------------------

def render_performance(data: Mapping[str, object], tab: str = "equity",
                       range_key: str = DEFAULT_RANGE) -> bytes:
    if tab == "strategy":
        return _render_strategy(data, range_key)
    return _render_equity(data, range_key)


def _render_equity(data: Mapping[str, object], range_key: str) -> bytes:
    """資金推移の画面。合計の予算を超えるときは、印の表、次に図を説明文に置き換える (各 1 段)。"""
    tab = "equity"
    tz = zone_of(data)
    bar = tabs.bar(PATH, tab, carry={"range": range_key} if range_key != DEFAULT_RANGE else None,
                   omit_default=True)
    head = "<p>paper の記録です</p>" + _warnings(data)
    current = _current(data, tz) + _range_links(tab, range_key)
    stats = _stats(data, tz)
    cuts = _cuts(data)
    tail = _notes(data, tz)

    def build(figure: str, marks_part: str) -> bytes:
        return render._document("Performance",
                                head + current + figure + stats + cuts + marks_part + tail,
                                tz, current=PATH, tabs=bar, refresh=False)
    figure = _figure(data, tz)
    document = build(figure, _marks_section(data, tz))
    if len(document) <= PAGE_BUDGET_BYTES:
        return document
    replaced = _marks_section(data, tz, table=False)
    document = build(figure, replaced)
    if len(document) <= PAGE_BUDGET_BYTES:
        return document
    return render._page("Performance", head + current + _figure(data, tz, draw=False) + stats
                        + cuts + replaced + tail, tz, current=PATH, tabs=bar, refresh=False)


# --- 戦略別 ------------------------------------------------------------------------------------

STRATEGY_INTRO = ("その戦略のシグナルで起きた判断の成績です。建てる・決済する判断は LLM が行うので、"
                  "戦略そのものの成績 (backtest) とは違います")
STRATEGY_NOTES = (
    "累積損益の合計は equity の変化と一致しません (含み損益、期間の外で決済した取引、"
    "スワップを含まないため)",
    "同じ名前の plugin の版が変わっても、同じ行に数えます",
)
CRON_LABEL = f"{svg.CRON_NAME} (cron、戦略に属さない)"
UNKNOWN_LABEL = "帰属不明"
REASON_LABELS = (("llm_close", "判断"), ("sl", "SL"), ("tp", "TP"), ("other", "その他"))
STRATEGY_HEADERS = ("起動理由", "件数", "勝 / 負 / 分", "勝率", "PF", "平均 R (手数料込み)",
                    "損益の合計", "決済の内訳", "保有中")
NOTE_STRATEGIES_UNKNOWN = "戦略別の成績を読めません。数字は不明です"
NOTE_ROWS_DROPPED = "読めない行が {} 件あります。表と図には読めた行だけを出しています"
NOTE_CLOSED_UNKNOWN = "決済の件数を読めない行があります"
NO_STRATEGY_FIGURE = "この期間に決済した取引はありません。期間を広げると出ることがあります"
NOTE_TABLE_OVER = "戦略の表は表示の上限を超えたため省きました"
_ORIGIN = re.compile(r"signal:[a-z][a-z0-9_]{0,63}\Z")

# --- 機械採点 (配備中の戦略ごと) --------------------------------------------------------------

# 機械採点の節の予算 (UTF-8 byte)。実取引の部分の予算とは別に数える
FORWARD_TABLE_BUDGET_BYTES = 12 * 1024
# daemon 側 (agentic_fx.store.signal_forward) の定義の写し。test が突き合わせる
FORWARD_WINDOW_WEEKS = 12
FORWARD_HEADING = "機械採点 (配備中の戦略ごと)"
FORWARD_CAVEATS = ("機械採点は実約定を含まないので楽観側に出ます",
                   "採否に至らなかった signal は含みません")
FORWARD_SCOPE = (f"実取引の表とは集計の範囲が違います。上の表は選んだ期間・すべての版の取引、"
                 f"この表は今の版に限り、今の配備世代の開始から最大 {FORWARD_WINDOW_WEEKS} 週 "
                 "(期間の切替の影響は受けません) の、採否できた signal を採否時点から仮想的に採点したものです")
FORWARD_HEADERS = ("戦略", "配備世代の開始", "窓の始点", "N (R 既知)", "勝 / 負 / 分", "平均 R", "PF",
                   "採否", "risk gate 通過", "signal 到達率", "穴", "集中度",
                   "到達率 直近 4 週 / 前 4 週")
FORWARD_SIDE_HEADERS = ("戦略", "採否", "N (R 既知)", "勝 / 負 / 分", "平均 R", "PF")
FORWARD_SIDE_HEADING = "採否別 (採用した側と見送った側を分けた成績)"
FORWARD_SIDES = (("accept", "accept (採用)"), ("reject", "reject (見送り)"))
NOTE_FORWARD_UNKNOWN = "機械採点を読めません。数字は不明です"
NOTE_FORWARD_NONE = "配備中の戦略はありません"
NOTE_FORWARD_ENTRIES = ("読めない配備の entry が {} 件あります "
                        "(戦略かどうか決められないので、この表に含まれない戦略があるかもしれません)")
NOTE_FORWARD_ENTRIES_UNKNOWN = "読めない配備の entry が不明です (この表に含まれない戦略があるかもしれません)"
NOTE_FORWARD_OVER = "機械採点の表は表示の上限を超えたため省きました"
ABANDON_LABELS = {
    "freshness_expired": "鮮度切れ", "requeued_expired": "再投入の期限切れ",
    "retry_exhausted": "再試行の上限", "source_inactive": "元の戦略が停止",
    "normalization_failed": "正規化の失敗", "deploy_op": "配備操作", "deploy_linked": "配備に連動"}
FORWARD_REASONS = {
    "no_generation_record": "配備の記録がありません",
    "generation_mismatch": "最後の切替の記録が今の版と合いません",
    "time_unreadable": "配備時刻を読めません",
    "journal_unreadable": "切替の記録を読めません",
    "strategy_unreadable": "配備中の entry を読めない、または同名が複数あります",
    "summary_failed": "集計できませんでした"}
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_HEX = re.compile(r"[0-9a-f]{12,64}\Z")


def _signed_amount(value: object) -> str:
    text = _amount(value)
    number = _number(value)
    return "+" + text if number is not None and text != UNKNOWN and not text.startswith("-") \
        and number > 0 and any(c in "123456789" for c in text) else text


def _signed_r(value: object) -> str:
    number = _number(value)
    if number is None:
        return UNKNOWN
    if abs(number) >= BIG:
        return f"{number:+.2e}"
    text = f"{number:+.2f}"
    return "0.00" if not any(c in "123456789" for c in text) else text


def _thresholds(data: Mapping[str, object]) -> tuple[int, int] | None:
    """daemon が返す、率を出す最小の件数と「(参考)」が外れる件数。読めなければ None (率は不明)。"""
    raw = _dict(data.get("thresholds"))
    low, high = raw.get("min_count"), raw.get("reference_count")
    if type(low) is int and type(high) is int and 0 < low <= high:
        return low, high
    return None


def _rated(value: str, count: object, limits: tuple[int, int] | None) -> str:
    """母数が少ない率は「–」、基準に満たなければ「(参考)」を添える。"""
    if limits is None or type(count) is not int or count < 0:
        return UNKNOWN
    if count < limits[0]:
        return NONE_TEXT
    return value if count >= limits[1] or value == UNKNOWN else value + " (参考)"


def _rate_note(limits: tuple[int, int] | None) -> str:
    """率が「–」や「(参考)」になる規則。件数の基準は daemon が返した値。"""
    if limits is None:
        return "件数の基準を読めないため、勝率・PF・平均 R は不明にしました"
    return (f"勝率・PF・平均 R は、もとになる件数 (勝率・PF は損益の分かる決済、平均 R は R を算出できた"
            f"決済) が {limits[0]} 件未満だと出しません (–)。{limits[1]} 件未満は参考の値です")


def _origin_cell(row: Mapping[str, object]) -> str:
    origin = row.get("origin")
    if origin == "cron":
        return _esc(CRON_LABEL)
    if origin == "unknown":
        return _esc(UNKNOWN_LABEL)
    if origin == "other":
        return _esc(f"ほか {_count(row.get('origin_count'))} 件")
    if type(origin) is str and _ORIGIN.match(origin):
        return _esc(origin)
    return UNKNOWN


def _ratio_percent(value: object) -> str:
    number = _number(value)
    return UNKNOWN if number is None or not 0 <= number <= 1 else _percent(number * 100)


def _profit_factor(row: Mapping[str, object], limits: tuple[int, int] | None) -> str:
    """PF。null の理由は daemon の `pf_state` で決め、値と状態が噛み合わないものは「不明」。"""
    known = row.get("pnl_known_count")
    state, raw = row.get("pf_state"), row.get("pf")
    value = _number(raw)
    if state == "no_losses" and raw is None:
        text = "損失なし"
    elif state == "computed" and value is not None:
        text = f"{value:.2f}" if value < BIG else f"{value:.2e}"
    else:
        text = UNKNOWN
    return _rated(text, known, limits)


def _average_r(row: Mapping[str, object], limits: tuple[int, int] | None) -> str:
    known = row.get("r_known_count")
    value = "–" if row.get("avg_r") is None and known == 0 else _signed_r(row.get("avg_r"))
    cell = _esc(_rated(value, known, limits))
    closed = row.get("closed_count")
    if type(known) is int and type(closed) is int and known == closed:
        return cell
    return cell + f"<br>R 算出 {_count(known)} / 決済 {_count(closed)} 件"


def _reasons_cell(row: Mapping[str, object]) -> str:
    reasons = _dict(row.get("close_reasons"))
    shown = []
    for key, label in REASON_LABELS:
        value = reasons.get(key)
        if type(value) is int and value == 0:
            continue
        shown.append((label, _count(value)))
    if shown and all(count == UNKNOWN for _, count in shown):
        return UNKNOWN
    return _esc(" / ".join(f"{label} {count}" for label, count in shown)) if shown else NONE_TEXT


def _holding_cell(row: Mapping[str, object]) -> str:
    text = _count(row.get("open_count"))
    pending = row.get("close_pending_count")
    if text == UNKNOWN and _count(pending) == UNKNOWN:
        return UNKNOWN
    if type(pending) is not int or pending != 0:
        text += f" (決済未確定 {_count(pending)})"
    return _esc(text)


def _closed_cell(row: Mapping[str, object]) -> str:
    """件数。損益が不明な決済が無いと分かるときは件数だけ、差があるか読めないときは内訳を添える。"""
    closed = _count(row.get("closed_count"))
    known, unknown = _count(row.get("pnl_known_count")), _count(row.get("pnl_unknown_count"))
    if unknown == "0":
        return closed
    if known == unknown == UNKNOWN:
        return closed if closed == UNKNOWN else f"{closed} (損益の内訳は不明)"
    return f"{closed} (損益既知 {known} / 損益不明 {unknown})"


def _strategy_row(row: Mapping[str, object], limits: tuple[int, int] | None) -> str:
    known = row.get("pnl_known_count")
    closed = _closed_cell(row)
    wins, losses, flats = (_count(row.get(k)) for k in ("wins", "losses", "flats"))
    total = NONE_TEXT if row.get("total_pnl") is None and known == 0 \
        else _signed_amount(row.get("total_pnl"))
    cells = [_origin_cell(row), _esc(closed), _esc(f"{wins} / {losses} / {flats}"),
             _esc(_rated(_ratio_percent(row.get("win_rate")), known, limits)),
             _esc(_profit_factor(row, limits)), _average_r(row, limits), _esc(total),
             _reasons_cell(row), _holding_cell(row)]
    return "<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"


def strategy_rows(data: Mapping[str, object]) -> list[dict]:
    raw = data.get("strategies")
    return [item for item in raw if type(item) is dict] if type(raw) is list else []


def _strategy_table(data: Mapping[str, object], *, table: bool = True) -> str:
    rows = strategy_rows(data)
    raw = data.get("strategies")
    unit = _currency(data)
    heads = list(STRATEGY_HEADERS)
    if unit:
        heads[6] += f" ({unit})"
    heading = "<section><h2>起動理由ごとの表</h2>"
    if type(raw) is not list or (raw and not rows):
        return heading + f"<p>{NOTE_STRATEGIES_UNKNOWN}</p></section>"
    dropped = len(raw) - len(rows)
    dropped_note = f"<p>{NOTE_ROWS_DROPPED.format(dropped)}</p>" if dropped else ""
    if not rows:
        return heading + "<p>この期間に決済した取引も、保有中の取引もありません</p></section>"
    counts = [r.get("closed_count") for r in rows]
    if any(type(c) is not int or c < 0 for c in counts):
        empty = f"<p>{NOTE_CLOSED_UNKNOWN}</p>"
    elif not any(counts):
        empty = "<p>この期間に決済した取引はありません</p>"
    else:
        empty = ""
    omitted = _dict(data.get("omissions")).get("strategy_rows")
    merged = (f"<p>行数が多いため、{_count(omitted)} 件の起動理由を「ほか」の行にまとめました</p>"
              if type(omitted) is int and omitted > 0 else "")
    if table:
        limits = _thresholds(data)
        body = ('<div class="scroll"><table class="num"><thead><tr>'
                + "".join(f"<th>{_esc(name)}</th>" for name in heads)
                + "</tr></thead><tbody>" + "".join(_strategy_row(r, limits) for r in rows)
                + "</tbody></table></div>")
        text = heading + empty + dropped_note + body + merged + "</section>"
        if len(text.encode("utf-8")) <= STRATEGY_TABLE_BUDGET_BYTES:
            return text
    return heading + empty + dropped_note + f"<p>{NOTE_TABLE_OVER}</p>" + merged + "</section>"


def _forward_name(row: Mapping[str, object]) -> str:
    name, digest = row.get("name"), row.get("content_hash")
    text = _esc(name) if type(name) is str and _NAME.match(name) else UNKNOWN
    if type(digest) is str and _HEX.match(digest):
        text += f"<br>{_esc(digest[:12])}"
    return text


def _forward_limits(row: Mapping[str, object]) -> tuple[int, int] | None:
    return _thresholds({"thresholds": row.get("thresholds")})


def _forward_series(row: Mapping[str, object], key: str) -> dict:
    return _dict(_dict(row.get("series")).get(key))


def _forward_win_loss(series: Mapping[str, object]) -> str:
    text = " / ".join(_count(series.get(k)) for k in ("wins", "losses", "flats"))
    if "legacy_rule_count" in series:
        text += f" (旧規則 {_count(series['legacy_rule_count'])}件は除く)"
    return _esc(text)


def _forward_average_r(series: Mapping[str, object], limits) -> str:
    return _average_r({"r_known_count": series.get("n"), "avg_r": series.get("avg_r"),
                       "closed_count": series.get("scored")}, limits)


def _forward_profit_factor(series: Mapping[str, object], limits) -> str:
    return _esc(_profit_factor({"pnl_known_count": series.get("n"), "pf_state": series.get("pf_state"),
                                "pf": series.get("pf")}, limits))


def _rate_text(part: object) -> str:
    part = _dict(part)
    decided, total, rate = part.get("decided"), part.get("signals"), part.get("rate")
    if rate is None and total == 0:
        return NONE_TEXT
    return f"{_count(decided)} / {_count(total)} ({_ratio_percent(rate)})"


def _forward_gap(series: Mapping[str, object]) -> str:
    """欠けを飛ばした採点と欠けなしの件数・平均 R。欠けが無ければ空。"""
    gap = _dict(series.get("gap"))
    if not gap:
        return ""
    parts = []
    for key, label in (("with", "欠けを飛ばした採点"), ("without", "欠けなし")):
        group = _dict(gap.get(key))
        level = group.get("level")
        if level == "none":
            avg = NONE_TEXT
        elif level in ("reference", "normal"):
            avg = _signed_r(group.get("avg_r")) + (" (参考)" if level == "reference" else "")
        else:
            avg = UNKNOWN
        parts.append(f"{label} {_count(group.get('n'))} 件 (平均 {avg})")
    return "、".join(parts)


def _forward_holes(row: Mapping[str, object]) -> str:
    holes = _dict(row.get("holes"))
    parts = []
    abandoned = _dict(holes.get("abandoned"))
    for key in sorted(abandoned):
        label = ABANDON_LABELS.get(key, "その他")
        if type(abandoned[key]) is int and abandoned[key] == 0:
            continue
        parts.append(f"abandoned {label} {_count(abandoned[key])}")
    for key, label in (("no_fill", "約定なし"), ("data_insufficient", "データ不足"),
                       ("unterminated", "未終端"), ("as_of_unknown", "時点不明"),
                       ("r_unknown", "R 不明"), ("time_unreadable", "時刻不明")):
        value = holes.get(key)
        if type(value) is int and value == 0:
            continue
        text = f"{label} {_count(value)}"
        if key == "data_insufficient":
            words = render.reason_words(holes.get("data_insufficient_reasons"))
            if words:
                text += f" ({words})"
        if key == "unterminated" and holes.get("oldest_unterminated_sec") is not None:
            text += f" (最古 {_elapsed(holes.get('oldest_unterminated_sec'))})"
        parts.append(text)
    if "abandoned" not in holes and not parts:
        return UNKNOWN
    text = _esc(" / ".join(parts)) if parts else _esc("なし")
    gap = _forward_gap(_forward_series(row, "all"))
    return text + (f"<br>{_esc(gap)}" if gap else "")


def _forward_concentration(row: Mapping[str, object]) -> str:
    conc = _dict(row.get("concentration"))
    share = conc.get("max_day_share")
    return _esc(f"{_count(conc.get('days'))} 日 / 日別最大 {_count(conc.get('max_day_count'))} 件 "
                f"({NONE_TEXT if share is None else _ratio_percent(share)})")


def _forward_row(row: Mapping[str, object], tz: str) -> str:
    if row.get("state") == "undetermined" or row.get("state") == "failed":
        words = FORWARD_REASONS.get(row.get("reason"), UNKNOWN)
        label = "判定不能" if row.get("state") == "undetermined" else "集計不可"
        return (f"<tr><td>{_forward_name(row)}</td><td colspan=\"{len(FORWARD_HEADERS) - 1}\">"
                f"{_esc(label)} ({_esc(words)})</td></tr>")
    if row.get("state") != "ok":
        return (f"<tr><td>{_forward_name(row)}</td><td colspan=\"{len(FORWARD_HEADERS) - 1}\">"
                f"{UNKNOWN}</td></tr>")
    limits = _forward_limits(row)
    allv = _forward_series(row, "all")
    decisions = _dict(row.get("decisions"))
    comparison = _dict(row.get("comparison"))
    cells = [
        _forward_name(row), _optional_time(_dict(row.get("generation")).get("started_at"), tz),
        _optional_time(_dict(row.get("window")).get("start"), tz), _esc(_count(allv.get("n"))),
        _forward_win_loss(allv), _forward_average_r(allv, limits),
        _forward_profit_factor(allv, limits),
        _esc(f"accept {_count(decisions.get('accept'))} / reject {_count(decisions.get('reject'))}"),
        _esc(_count(decisions.get("gate_passed"))), _esc(_rate_text(row.get("reach"))),
        _forward_holes(row), _forward_concentration(row),
        _esc(_rate_text(comparison.get("recent")) + " / " + _rate_text(comparison.get("previous"))
             + ("" if comparison.get("comparable") is True else " (比較不能)"))]
    return "<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"


def _forward_side_rows(row: Mapping[str, object]) -> str:
    """accept・reject それぞれの成績の行。数値を持たない戦略は出さない。"""
    if row.get("state") != "ok":
        return ""
    limits = _forward_limits(row)
    out = []
    for key, label in FORWARD_SIDES:
        series = _forward_series(row, key)
        cells = [_forward_name(row), _esc(label), _esc(_count(series.get("n"))),
                 _forward_win_loss(series), _forward_average_r(series, limits),
                 _forward_profit_factor(series, limits)]
        out.append("<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>")
    return "".join(out)


def _forward_side_table(rows: list[dict]) -> str:
    body = "".join(_forward_side_rows(r) for r in rows)
    if not body:
        return ""
    return (f"<h3>{_esc(FORWARD_SIDE_HEADING)}</h3>"
            '<div class="scroll"><table class="num"><thead><tr>'
            + "".join(f"<th>{_esc(name)}</th>" for name in FORWARD_SIDE_HEADERS)
            + "</tr></thead><tbody>" + body + "</tbody></table></div>")


def _forward_section(data: Mapping[str, object], tz: str) -> str:
    """配備中の戦略ごとの機械採点。読めない値は「不明」にし、正常には倒さない。"""
    heading = f"<section><h2>{_esc(FORWARD_HEADING)}</h2>"
    notes = ("<ul>" + "".join(f"<li>{_esc(line)}</li>" for line in (*FORWARD_CAVEATS, FORWARD_SCOPE))
             + "</ul>")
    forward = _dict(data.get("forward"))
    raw = forward.get("strategies")
    if forward.get("state") != "ok" or type(raw) is not list:
        return heading + notes + f"<p>{NOTE_FORWARD_UNKNOWN}</p></section>"
    rows = [item for item in raw if type(item) is dict]
    entries = forward.get("unreadable_entries")
    if type(entries) is int and entries > 0:
        entries_note = f"<p>{_esc(NOTE_FORWARD_ENTRIES.format(entries))}</p>"
    elif "unreadable_entries" in forward and (type(entries) is not int or entries < 0):
        entries_note = f"<p>{_esc(NOTE_FORWARD_ENTRIES_UNKNOWN)}</p>"
    else:
        entries_note = ""
    if not raw:
        return heading + notes + (entries_note or f"<p>{NOTE_FORWARD_NONE}</p>") + "</section>"
    if not rows:
        return heading + notes + f"<p>{NOTE_FORWARD_UNKNOWN}</p></section>"
    notes += entries_note
    omitted = forward.get("omitted")
    tail = (f"<p>ほか {_count(omitted)} 件の戦略は表に出していません</p>"
            if type(omitted) is int and omitted > 0 else "")
    dropped = len(raw) - len(rows)
    dropped_note = f"<p>{NOTE_ROWS_DROPPED.format(dropped)}</p>" if dropped else ""
    body = ('<div class="scroll"><table class="num"><thead><tr>'
            + "".join(f"<th>{_esc(name)}</th>" for name in FORWARD_HEADERS)
            + "</tr></thead><tbody>" + "".join(_forward_row(r, tz) for r in rows)
            + "</tbody></table></div>") + _forward_side_table(rows)
    text = heading + notes + dropped_note + body + tail + "</section>"
    if len(text.encode("utf-8")) <= FORWARD_TABLE_BUDGET_BYTES:
        return text
    return heading + notes + f"<p>{NOTE_FORWARD_OVER}</p>" + tail + "</section>"


def _strategy_figure(data: Mapping[str, object], tz: str, *, draw: bool = True) -> str:
    limits = svg.series_limits(data)
    chosen, skipped = svg.series_rows(data.get("strategies"), limits[1] if limits else None)
    if draw:
        chart = svg.draw_strategies(data, tz, _signed_amount)
    else:
        chart = svg.Chart("", None, (svg.NOTE_STRATEGY_OVER,))
    body = '<div class="scroll">' + chart.svg + "</div>" if chart.svg else ""
    notes = chart.notes
    if notes == (svg.NOTE_NO_SERIES,) and type(data.get("strategies")) is list \
            and not data["strategies"]:
        notes = (NO_STRATEGY_FIGURE,)
    body += "".join(f"<p>{_esc(line)}</p>" for line in notes)
    if chart.svg and chart.span is not None:
        unit = _currency(data)
        body += (f"<p>横軸: 表示 tz の時刻 ({_esc(chart.span[0])} 〜 {_esc(chart.span[1])})、"
                 "縦軸: 期間の初めを 0 とした累積損益" + (f" ({_esc(unit)})" if unit else "")
                 + "</p>")
    hidden = skipped
    series_hidden = _dict(data.get("omissions")).get("strategy_series")
    if type(series_hidden) is int and series_hidden > 0:
        hidden += series_hidden
    if hidden:
        body += f"<p>ほか {_count(hidden)} 行は表のみです</p>"
    if chart.svg:
        for item in chosen:
            body += _series_start_note(item, data, tz, limits)
            if item.row.get("pnl_known_count") == 0 and item.row.get("closed_count"):
                body += f"<p>{_esc(svg.origin_name(item.origin))}: 損益が不明のため、0 の線です</p>"
    return "<section><h2>累積損益の図</h2>" + body + "</section>"


def _series_start_note(item: svg.Series, data: Mapping[str, object], tz: str,
                       limits: tuple[int, int] | None) -> str:
    """線が期間の初めから始まらない系列の、描画開始時刻と省いた古い決済の件数。"""
    points = [p for p in svg._cumulative(item.row.get("cumulative")) if p is not None]
    if not points:
        return ""
    closed = item.row.get("closed_count")
    omitted = max(closed - limits[0], 0) if type(closed) is int and limits else None
    period_start = svg._epoch(data.get("from"))
    late = period_start is not None and points[0][0] > period_start
    if not late and not omitted:
        return ""
    start = svg._full(points[0][0], tz) or UNKNOWN
    name = _esc(svg.origin_name(item.origin))
    if omitted is None:
        head = f"古い決済の件数は不明です。{_esc(start)} の始点 1 点にまとめています"
    elif omitted:
        head = f"古い決済 {_count(omitted)} 件は {_esc(start)} の始点 1 点にまとめています"
    else:
        head = f"線は {_esc(start)} から描いています"
    return f"<p>{name}: {head} (これより前の線は描いていません)</p>"


def _strategy_warnings(data: Mapping[str, object]) -> str:
    quality = _dict(data.get("quality"))
    lines = []
    if quality.get("partial") is True:
        lines.append("一部の記録を読めていません。集計は読めた分だけです")
    for key, text in (("invalid_orders", "読めない注文があります。その指標は不明にしました"),
                      ("unplaced_closed_count", "決済の時刻を読めない取引があり、期間に数えていません")):
        value = quality.get(key)
        if type(value) is int and value > 0:
            lines.append(f"{text} ({_count(value)} 件)")
    return "".join(f'<p><span class="st warn">△ 注意</span> {_esc(line)}</p>' for line in lines)


def _render_strategy(data: Mapping[str, object], range_key: str) -> bytes:
    """戦略別の画面。合計の予算を超えるときは、図、次に表を説明文に置き換える (各 1 段)。"""
    tz = zone_of(data)
    bar = tabs.bar(PATH, "strategy", carry={"range": range_key} if range_key != DEFAULT_RANGE
                   else None, omit_default=True)
    head = ("<p>paper の記録です</p>" + _strategy_warnings(data) + "<p>" + _esc(STRATEGY_INTRO)
            + "</p>" + _range_links("strategy", range_key))
    notes = (_rate_note(_thresholds(data)),) + STRATEGY_NOTES
    tail = ("<section><h2>注記</h2><ul>" + "".join(f"<li>{_esc(line)}</li>" for line in notes)
            + "</ul></section>")

    forward = _forward_section(data, tz)
    # 機械採点の節は自分の予算 (FORWARD_TABLE_BUDGET_BYTES) で収まっている。実取引の図と表の
    # 予算には数えない (大きい節が実取引の図を押し出さない)。
    allowance = len(forward.encode("utf-8"))

    def build(figure: str, table: str) -> bytes:
        return render._document("Performance", head + figure + table + forward + tail, tz,
                                current=PATH, tabs=bar, refresh=False)
    figure, table = _strategy_figure(data, tz), _strategy_table(data)
    document = build(figure, table)
    if len(document) - allowance <= STRATEGY_PAGE_BUDGET_BYTES:
        return document
    figure = _strategy_figure(data, tz, draw=False)
    document = build(figure, table)
    if len(document) - allowance <= STRATEGY_PAGE_BUDGET_BYTES:
        return document
    table = _strategy_table(data, table=False)
    return render._page("Performance", head + figure + table + forward + tail, tz, current=PATH,
                        tabs=bar, refresh=False)
