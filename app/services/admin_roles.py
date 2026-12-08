"""Switch an account between ADMIN and ADMIN_READONLY (design gate #886 v2 §2「改角色命令」, §4).

唯一的入口是 `python -m app.cli admin-role`：HTTP 上没有任何改角色的接口（设计 §1「明确不做」）。

⚠️ **一个事务、一条加锁语句**（§2 第 1 步）：`SELECT id, role, status FROM users WHERE id = :id
OR (role = 'ADMIN' AND status = 'ACTIVE') ORDER BY id FOR UPDATE`，目标行与全部 ACTIVE ADMIN 行
按 id 升序一起上锁。两条并发降权的加锁顺序一致，不会死锁；后到的那条等前一条提交后才读到
它们，所以不会各自以为还剩对方 —— 「不让 ACTIVE ADMIN 清零」靠的就是这把锁。

⚠️ 改角色与 `USER_ROLE_CHANGED` 审计同一事务（INV-13），任何一步抛错整体回滚。前后状态恰好
一个键 `role`；**不读、不写、不返回邮箱**（§6「日志与审计」）。不吊销会话：`require_admin`
每次读库，下一次请求就按新角色判。
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import session_scope
from app.models.auth import ADMIN_ROLES, AuditAction, User, UserRole, UserStatus
from app.services.auth import RequestContext, record_audit, utc_now

# 与 `audit_logs.reason` 的列宽相同（app/models/auth.py）。超长拒绝，不截断（设计 §2）。
REASON_MAX_LENGTH: Final = 255
ENTITY_USERS: Final = "users"

# 取当前时间（不带时区的 UTC）。可注入，测试据此冻结时钟。
type Clock = Callable[[], dt.datetime]


class AdminRoleInvalid(Exception):
    """Bad arguments or target: no such user, a CUSTOMER, bad role or reason. Exit 2."""


class AdminRoleLastActiveAdmin(Exception):
    """Demoting the target would leave no ACTIVE ADMIN. Exit 1."""


@dataclass(frozen=True)
class AdminRoleChange:
    user_id: int
    before: UserRole
    after: UserRole

    @property
    def changed(self) -> bool:
        return self.before is not self.after

    def describe(self) -> str:
        """The one stdout line (design §2 第 3、6 步); never the email."""
        if self.changed:
            return f"user {self.user_id}: {self.before.value} -> {self.after.value}"
        return f"user {self.user_id}: {self.after.value} (unchanged)"


def parse_role(value: str) -> UserRole:
    """Only ADMIN and ADMIN_READONLY; a portal account and an admin never switch (§2 第 2 步)."""
    try:
        role = UserRole(value)
    except ValueError:
        raise AdminRoleInvalid(f"--role must be one of {_role_names()}.") from None
    if role not in ADMIN_ROLES:
        raise AdminRoleInvalid(f"--role must be one of {_role_names()}.")
    return role


def normalise_reason(value: str) -> str:
    """Strip surrounding whitespace; refuse empty and anything over the column width.

    审计里存的是去空白后的值（AIH-TASK-274 登记时定）。
    """
    reason = value.strip()
    if not reason:
        raise AdminRoleInvalid("--reason must not be blank.")
    if len(reason) > REASON_MAX_LENGTH:
        raise AdminRoleInvalid(f"--reason must be at most {REASON_MAX_LENGTH} characters.")
    return reason


def _role_names() -> str:
    return ", ".join(sorted(role.value for role in ADMIN_ROLES))


def change_admin_role(
    session_factory: sessionmaker[Session],
    *,
    user_id: int,
    role: str,
    reason: str,
    context: RequestContext,
    clock: Clock = utc_now,
) -> AdminRoleChange:
    """Run design §2 steps 1–6 in one transaction; return what happened.

    参数不合法、目标不存在或是 CUSTOMER：`AdminRoleInvalid`；会让 ACTIVE ADMIN 清零：
    `AdminRoleLastActiveAdmin`。两种都不写。已是目标角色：返回 `changed=False`，不写审计。
    """
    target = parse_role(role)
    cleaned = normalise_reason(reason)
    with session_scope(session_factory) as session:
        # ① ⚠️ 一条语句、按 id 升序，同时锁目标行与全部 ACTIVE ADMIN 行。
        rows = session.execute(
            select(User.id, User.role, User.status)
            .where(
                or_(
                    User.id == user_id,
                    and_(User.role == UserRole.ADMIN, User.status == UserStatus.ACTIVE),
                )
            )
            .order_by(User.id)
            .with_for_update()
        ).all()
        found = [row for row in rows if row.id == user_id]
        if not found:
            raise AdminRoleInvalid(f"No user with id {user_id}.")
        current = UserRole(found[0].role)
        # ②
        if current not in ADMIN_ROLES:
            raise AdminRoleInvalid(f"User {user_id} is not an administrator account.")
        # ③ 重跑是核对，不是第二次变更。
        if current is target:
            return AdminRoleChange(user_id=user_id, before=current, after=target)
        # ④ 只数 ACTIVE 的 ADMIN；这些行已被①锁住。
        if current is UserRole.ADMIN:
            others = [
                row
                for row in rows
                if row.id != user_id
                and UserRole(row.role) is UserRole.ADMIN
                and UserStatus(row.status) is UserStatus.ACTIVE
            ]
            if not others:
                raise AdminRoleLastActiveAdmin(
                    "Refused: this would leave the platform without an active ADMIN."
                )
        # ⑤
        now = clock().replace(microsecond=0)
        session.execute(update(User).where(User.id == user_id).values(role=target, updated_at=now))
        record_audit(
            session,
            action=AuditAction.USER_ROLE_CHANGED,
            context=context,
            now=now,
            actor=None,
            entity_type=ENTITY_USERS,
            entity_id=str(user_id),
            before_state={"role": current.value},
            after_state={"role": target.value},
            reason=cleaned,
        )
    # ⑥ 已提交。
    return AdminRoleChange(user_id=user_id, before=current, after=target)


__all__ = [
    "ENTITY_USERS",
    "REASON_MAX_LENGTH",
    "AdminRoleChange",
    "AdminRoleInvalid",
    "AdminRoleLastActiveAdmin",
    "change_admin_role",
    "normalise_reason",
    "parse_role",
]
