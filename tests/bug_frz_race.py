"""BUGFIX-11 红测丙：两路并发抢「冻结簿计提互斥」双成（锁修红）。

埋点互斥「冻结簿计提互斥」：同一费率快照的正式计提是写口临界区，
并发双请求只允许一成一败——胜方正式入账，败方只留争用痕（抢锁 409 +
contend 审计 trace），禁止双成、禁止 500 崩在唯一约束上。

并发双请求统一走 duel_frz_accrue_pack：用持锁闸门让胜方在整个计提
事务期间占着资源锁，败方在胜方持锁窗口内到达，确定性地撞锁失败，
消除线程调度随机性，使红/绿结论可复现。
本文件只属于 basispad-bugfix-11，禁止邻修挪用。
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod  # noqa: E402
import funding_svc  # noqa: E402

DB_FILE = ROOT / "data" / "test_bugfix11_race.db"


@pytest.fixture()
def client():
    dbmod.DB_PATH = DB_FILE
    if DB_FILE.exists():
        DB_FILE.unlink()
    dbmod.init_db()
    from app import app

    # 500 也要作为响应返回，才能断言「败方必须是干净 409 而非崩库」
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def _login(client, username, password):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def duel_frz_accrue_pack(client, sid: int, headers_a: dict, headers_b: dict):
    """并发双请求：胜方提交后、释放锁前停住，败方在锁仍持有时抢同一写口。

    胜方正式账已 commit、连接无在途写事务，仅锁行未释放；败方此时：
      - 只读 SELECT 即读到持锁 -> 干净 409；
      - 写争用审计能拿到写锁 -> contend 痕可靠落库。
    确定性地一成一败，消除线程调度随机性。
    """
    committed = threading.Event()  # 胜方已提交、停在释放锁前
    release = threading.Event()    # 放行胜方释放锁
    f_acquire = funding_svc.acquire_lock
    f_release = funding_svc.release_lock

    def gated_release(conn, resource, holder):
        if holder == "admin":
            committed.set()
            release.wait(timeout=15)
        return f_release(conn, resource, holder)

    funding_svc.release_lock = gated_release
    outcomes: list[dict] = []

    def _hit(actor: str, headers: dict):
        r = client.post(f"/api/funding/snapshots/{sid}/accrue", headers=headers)
        outcomes.append({"actor": actor, "status": r.status_code, "body": r.text})

    t_winner = threading.Thread(target=_hit, args=("admin", headers_a))
    t_loser = threading.Thread(target=_hit, args=("trader", headers_b))
    t_winner.start()
    assert committed.wait(timeout=15), "胜方未能走到提交后持锁点"
    # 胜方正式账已落库但锁未释放，败方起跑必撞锁
    t_loser.start()
    t_loser.join(timeout=15)
    release.set()
    t_winner.join(timeout=15)

    funding_svc.acquire_lock = f_acquire
    funding_svc.release_lock = f_release
    return outcomes


def test_duel_accrue_mutually_exclusive(client):
    h_admin = _login(client, "admin", "admin123")
    h_trader = _login(client, "trader", "trader123")

    with dbmod.connect() as conn:
        frozen_id = conn.execute(
            "SELECT id FROM sleeves WHERE status='frozen' ORDER BY id LIMIT 1"
        ).fetchone()["id"]
        active_id = conn.execute(
            "SELECT id FROM sleeves WHERE status='active' ORDER BY id LIMIT 1"
        ).fetchone()["id"]
        now = time.time()
        conn.execute(
            "INSERT INTO positions(sleeve_id,instrument_id,qty,avg_entry,realized_pnl,updated_at)"
            " VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(sleeve_id,instrument_id) DO UPDATE SET"
            " qty=excluded.qty, avg_entry=excluded.avg_entry,"
            " realized_pnl=excluded.realized_pnl, updated_at=excluded.updated_at",
            (frozen_id, 1, 2.0, 100.0, 7.0, now),
        )
        conn.execute(
            "INSERT INTO positions(sleeve_id,instrument_id,qty,avg_entry,realized_pnl,updated_at)"
            " VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(sleeve_id,instrument_id) DO UPDATE SET"
            " qty=excluded.qty, avg_entry=excluded.avg_entry,"
            " realized_pnl=excluded.realized_pnl, updated_at=excluded.updated_at",
            (active_id, 1, 1.0, 100.0, 3.0, now),
        )
        cur = conn.execute(
            "INSERT INTO funding_snapshots(code,instrument_id,rate,mark_price,status,"
            "period_start,period_end,created_at,note) VALUES(?,?,?,?,?,?,?,?,?)",
            ("FND-RACE-01", 1, 0.0001, 50000.0, "draft", now - 100, now, now, ""),
        )
        sid = cur.lastrowid
        conn.commit()

    outcomes = duel_frz_accrue_pack(client, sid, h_admin, h_trader)
    by_actor = {o["actor"]: o["status"] for o in outcomes}

    # 互斥：胜方 200，败方干净 409；不许 500/双 200
    assert len(outcomes) == 2
    assert by_actor == {"admin": 200, "trader": 409}, (
        f"冻结簿计提互斥失败，结局={by_actor}（须 admin 成 200、trader 抢锁败 409）"
    )

    with dbmod.connect() as conn:
        # 正式账只被写一次：active 一行，frozen 零行，无重复 code
        rows = conn.execute(
            "SELECT sleeve_id, COUNT(*) c, COUNT(DISTINCT code) dc FROM funding_ledgers"
            " WHERE snapshot_id=? GROUP BY sleeve_id",
            (sid,),
        ).fetchall()
        per_sleeve = {r["sleeve_id"]: (r["c"], r["dc"]) for r in rows}
        assert frozen_id not in per_sleeve, "冻结簿正式 ledger 必须零增"
        assert per_sleeve.get(active_id) == (1, 1), "胜方只准写一笔正式账，禁止重复"

        frozen_realized = conn.execute(
            "SELECT realized_pnl FROM positions WHERE sleeve_id=? AND instrument_id=1",
            (frozen_id,),
        ).fetchone()["realized_pnl"]
        assert frozen_realized == pytest.approx(7.0), "冻结簿已实现零改"

        assert conn.execute(
            "SELECT status FROM funding_snapshots WHERE id=?", (sid,)
        ).fetchone()["status"] == "accrued"

        # 败方只争用痕：恰好一条争用审计，actor 必须是败方本人 trader
        traces = conn.execute(
            "SELECT actor, COUNT(*) c FROM audit_logs WHERE entity='funding_snapshot'"
            " AND entity_id=? AND detail LIKE '%contend%' GROUP BY actor",
            (str(sid),),
        ).fetchall()
        assert len(traces) == 1, "败方只争用痕：恰好一条抢锁 409 争用审计"
        assert traces[0]["actor"] == "trader"
        assert traces[0]["c"] == 1
        # 锁正常释放，无残留
        assert conn.execute(
            "SELECT COUNT(*) c FROM write_locks WHERE resource=?", (f"funding:{sid}",)
        ).fetchone()["c"] == 0
