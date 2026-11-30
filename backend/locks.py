"""写路径资源锁。"""
from __future__ import annotations

import sqlite3
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user
from db import connect

router = APIRouter(prefix="/api/locks", tags=["locks"])


class LockBody(BaseModel):
    resource: str
    reason: str = ""
    ttl_sec: int = 120


def acquire_lock(conn, resource: str, holder: str, reason: str = "", ttl_sec: int = 120) -> None:
    """原子抢锁。

    basispad-bugfix-11「冻结簿计提互斥」：靠 write_locks.resource 唯一
    约束做 UPSERT 竞争，消除「先 SELECT 再 INSERT」的竞态窗口。
    他人持锁且未过期 -> 干净 409（败方只争用痕），不崩 500。
    过期锁清理是可选维护动作：若此刻他人正占着写事务，清理失败应静默
    跳过，绝不能把败方打成 500——竞争判定只依赖下面的只读 SELECT。
    """
    now = time.time()
    try:
        conn.execute("DELETE FROM write_locks WHERE expires_at < ?", (now,))
    except sqlite3.OperationalError:
        pass
    existing = conn.execute(
        "SELECT holder, expires_at FROM write_locks WHERE resource=?", (resource,)
    ).fetchone()
    if existing and existing["holder"] != holder and existing["expires_at"] > now:
        raise HTTPException(409, f"资源锁定中: {resource} by {existing['holder']}")
    # 同一资源原子 UPSERT：并发下唯一约束保证只一个写口能落锁
    try:
        conn.execute(
            "INSERT INTO write_locks(resource,holder,reason,expires_at) VALUES(?,?,?,?)"
            " ON CONFLICT(resource) DO UPDATE SET"
            " holder=excluded.holder, reason=excluded.reason, expires_at=excluded.expires_at",
            (resource, holder, reason, now + ttl_sec),
        )
    except sqlite3.IntegrityError:
        # 极端并发下唯一约束兜底：转成干净 409 而非 500
        raise HTTPException(409, f"资源锁定中(竞争失败): {resource}")
    except sqlite3.OperationalError:
        # 写事务被在途临界区占用：属于争用失败，统一转干净 409
        raise HTTPException(409, f"资源锁定中(写口占用): {resource}")


def release_lock(conn, resource: str, holder: str) -> None:
    conn.execute("DELETE FROM write_locks WHERE resource=? AND holder=?", (resource, holder))


@router.get("")
def list_locks(user=Depends(current_user)):
    with connect() as conn:
        rows = conn.execute("SELECT * FROM write_locks ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


@router.post("/acquire")
def api_acquire(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        acquire_lock(conn, body.resource, user["username"], body.reason, body.ttl_sec)
        conn.commit()
    return {"ok": True, "resource": body.resource, "holder": user["username"]}


@router.post("/release")
def api_release(body: LockBody, user=Depends(current_user)):
    with connect() as conn:
        release_lock(conn, body.resource, user["username"])
        conn.commit()
    return {"ok": True}
