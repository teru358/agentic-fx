"""ops 層の固定エラーと versioned な認可データ。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum


class ErrorCode(StrEnum):
    INVALID_ARGUMENT = "invalid_argument"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    REQUEST_TIMEOUT = "request_timeout"
    IDEMPOTENCY_MISMATCH = "idempotency_mismatch"
    OUTCOME_UNKNOWN = "outcome_unknown"
    JOB_RUNNING = "job_running"
    INVALID_STATE = "invalid_state"
    ATTEMPT_CHANGED = "attempt_changed"
    ALREADY_DECIDED = "already_decided"
    PAYLOAD_CHANGED = "payload_changed"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    UNSUPPORTED_KIND = "unsupported_kind"
    PLUGIN_BUSY = "plugin_busy"
    MISSION_BUSY = "mission_busy"
    IMPROVE_RUNNING = "improve_running"
    SETTINGS_RESTART = "settings_restart"
    DECISION_IN_PROGRESS = "decision_in_progress"
    GENERATION_MISMATCH = "generation_mismatch"
    NOT_LATCHED = "not_latched"
    PREVIEW_CHANGED = "preview_changed"
    MARKET_CLOSED = "market_closed"
    DATABASE_BUSY = "database_busy"
    UNAVAILABLE = "unavailable"
    INTERNAL = "internal"


_MESSAGES = {code: code.value.replace("_", " ") for code in ErrorCode}


class OpsError(Exception):
    """固定 code の失敗。例外文は code だけで、内部の詳細を載せない。"""

    def __init__(self, code: ErrorCode, *, detail: str | None = None) -> None:
        super().__init__(code.value)
        self.code = code
        self.detail = detail

    def __repr__(self) -> str:
        return f"OpsError({self.code.value})"

    @property
    def message(self) -> str:
        return _MESSAGES[self.code]


class Scope(StrEnum):
    STATUS_READ = "status.read"
    EVENTS_READ = "events.read"
    APPROVALS_LIST = "approvals.list"
    APPROVALS_DETAIL = "approvals.detail"
    LOGS_READ = "logs.read"
    JOBS_OWN = "jobs.own"
    IMPROVE_RUN = "improve.run"
    GUIDANCE_READ = "guidance.read"
    OPERATE = "operate"
    DECIDE = "decide"
    LOCAL_GUARD = "local_guard"
    SUPERVISE_READ = "supervise.read"
    SUPERVISE_IMPROVE = "supervise.improve"
    SUPERVISE_REQUEST = "supervise.request"


class Principal(StrEnum):
    OPERATOR = "operator"
    APPROVER = "approver"
    OPS_BOT = "ops-bot"
    OPS_WEB = "ops-web"
    OPS_WEB_WRITE = "ops-web-write"
    OPS_NOTIFY = "ops-notify"
    SUPERVISOR = "supervisor"


# 初回 init が鍵を作る principal (旧形式の固定集合と同じ)。他は enroll で後から登録する。
INITIAL_PRINCIPALS: tuple[Principal, ...] = (Principal.OPERATOR, Principal.APPROVER)


class ShellCaller(StrEnum):
    """対話シェル。API principal ではないので scope 表には載せない。

    シェルは状態の閲覧と軽い操作 (``SHELL_SCOPES``) だけを行う利用者端末で、
    決定と保護の回復は行えない (認証した principal の ``afx ctl`` だけ)。監査では
    principal 欄に ``shell`` と記録する。
    """
    SHELL = "shell"


Caller = Principal | ShellCaller

# 対話シェルに許す scope。許す側を列挙し、決定 (DECIDE) と保護の回復 (LOCAL_GUARD) は含めない。
SHELL_SCOPES: frozenset[Scope] = frozenset({
    Scope.STATUS_READ, Scope.OPERATE, Scope.IMPROVE_RUN})


PRINCIPAL_SCOPES: dict[Principal, frozenset[Scope]] = {
    Principal.OPERATOR: frozenset({
        Scope.STATUS_READ, Scope.EVENTS_READ, Scope.APPROVALS_LIST,
        Scope.APPROVALS_DETAIL, Scope.LOGS_READ, Scope.JOBS_OWN, Scope.GUIDANCE_READ,
        Scope.OPERATE, Scope.IMPROVE_RUN, Scope.SUPERVISE_READ}),
    Principal.APPROVER: frozenset(Scope),
    # bot は決定と、その job を追う jobs.own だけ。operate / local_guard / logs.read は持たない。
    Principal.OPS_BOT: frozenset({
        Scope.STATUS_READ, Scope.EVENTS_READ, Scope.APPROVALS_LIST,
        Scope.APPROVALS_DETAIL, Scope.JOBS_OWN, Scope.DECIDE}),
    Principal.OPS_WEB: frozenset({
        Scope.STATUS_READ, Scope.EVENTS_READ, Scope.APPROVALS_LIST,
        Scope.APPROVALS_DETAIL, Scope.LOGS_READ}),
    # 廃止した web の書込みの鍵。名前を消すと、失効の記録がある鍵の一覧全体が読めなくなるので
    # 名前だけを残し、権限は持たせない (登録と交換は keys が断る)。
    Principal.OPS_WEB_WRITE: frozenset(),
    Principal.OPS_NOTIFY: frozenset({Scope.EVENTS_READ}),
    # 外から呼ぶ監理役。読取と、人の答えを送る決定・その job の追跡、範囲を決めた改善の指示、
    # 人の確認を待つ依頼と件数を限った作業だけ。
    # 操作・指示を介さない改善の開始・保護の回復・生の log は持たない。
    Principal.SUPERVISOR: frozenset({
        Scope.STATUS_READ, Scope.EVENTS_READ, Scope.APPROVALS_LIST,
        Scope.APPROVALS_DETAIL, Scope.SUPERVISE_READ, Scope.SUPERVISE_IMPROVE,
        Scope.SUPERVISE_REQUEST, Scope.DECIDE, Scope.JOBS_OWN}),
}

@dataclass(frozen=True, slots=True)
class ActorRule:
    """principal が申告できる外部主体の形式。値は ASCII で、byte 数の上限も持つ。"""
    pattern: re.Pattern[str]
    max_bytes: int


# 外部主体を申告できる principal と、その値の形式。表に無い principal は申告できない。
# ops-bot は Discord user ID。
ACTOR_RULES: dict[Principal, ActorRule] = {
    Principal.OPS_BOT: ActorRule(re.compile(r"discord:[0-9]{17,20}"), 28),
}
ACTOR_PRINCIPALS: frozenset[Principal] = frozenset(ACTOR_RULES)

# `GET /v1/improve/runs` の limit の既定と上限。サーバーと CLI が同じ値を使う。
IMPROVE_RUNS_DEFAULT_LIMIT = 50
IMPROVE_RUNS_MAX_LIMIT = 100


_SUPERVISE_PRINCIPALS = (Principal.OPERATOR, Principal.APPROVER, Principal.SUPERVISOR)
_IMPROVE_RUN_PRINCIPALS = (Principal.OPERATOR, Principal.APPROVER)
_SUPERVISE_IMPROVE_PRINCIPALS = (Principal.APPROVER, Principal.SUPERVISOR)
_SUPERVISE_REQUEST_PRINCIPALS = (Principal.APPROVER, Principal.SUPERVISOR)


def validate_principal_scopes(table: dict[Principal, frozenset[Scope]] = PRINCIPAL_SCOPES) -> None:
    if set(table) != set(Principal):
        raise ValueError("unknown or missing principal")
    for principal, scopes in table.items():
        if len(scopes) != len(set(scopes)):
            raise ValueError("duplicate scope")
        if Scope.LOCAL_GUARD in scopes and principal is not Principal.APPROVER:
            raise ValueError("local_guard is approver-only")
        if Scope.GUIDANCE_READ in scopes and principal not in (Principal.OPERATOR, Principal.APPROVER):
            raise ValueError("guidance.read is operator/approver-only")
        if Scope.OPERATE in scopes and principal not in (Principal.OPERATOR, Principal.APPROVER):
            raise ValueError("operate is operator/approver-only")
        if Scope.IMPROVE_RUN in scopes and principal not in _IMPROVE_RUN_PRINCIPALS:
            raise ValueError("improve.run is operator/approver-only")
        if Scope.SUPERVISE_READ in scopes and principal not in _SUPERVISE_PRINCIPALS:
            raise ValueError("supervise.read is operator/approver/supervisor-only")
        if (Scope.SUPERVISE_IMPROVE in scopes
                and principal not in _SUPERVISE_IMPROVE_PRINCIPALS):
            raise ValueError("supervise.improve is approver/supervisor-only")
        if (Scope.SUPERVISE_REQUEST in scopes
                and principal not in _SUPERVISE_REQUEST_PRINCIPALS):
            raise ValueError("supervise.request is approver/supervisor-only")


def assert_authorized(principal: Caller, scope: Scope) -> None:
    validate_principal_scopes()
    if principal is ShellCaller.SHELL:
        if scope not in SHELL_SCOPES:
            raise OpsError(ErrorCode.FORBIDDEN)
        return
    if not isinstance(principal, Principal) or scope not in PRINCIPAL_SCOPES[principal]:
        raise OpsError(ErrorCode.FORBIDDEN)


def validate_asserted_actor(principal: Caller, actor: str | None) -> str | None:
    """申告された外部主体を検査する。認可や decided_by の根拠にはしない。

    申告できるのは ``ACTOR_RULES`` に載る principal だけで、値はその principal の形式
    (ASCII、byte 数の上限、パターン全体一致)。それ以外 (空・空白・制御文字・非 ASCII を含む)
    は invalid_argument。
    """
    if actor is None:
        return None
    rule = ACTOR_RULES.get(principal) if isinstance(principal, Principal) else None
    if rule is None or not isinstance(actor, str):
        raise OpsError(ErrorCode.INVALID_ARGUMENT)
    # \d は全角数字にも一致するので [0-9] の fullmatch で決める (末尾改行も許さない)。
    if (not actor.isascii() or len(actor.encode("ascii")) > rule.max_bytes
            or rule.pattern.fullmatch(actor) is None):
        raise OpsError(ErrorCode.INVALID_ARGUMENT)
    return actor
