"""BUGFIX-11 红测甲：frozen 簿仍被费率计提（写口修红）。

冻结修锚（甲路径）：冻结策略簿禁止费率计提入账——
  1. 冻结簿在正式 funding_ledgers 中零增；
  2. 冻结簿 positions.realized_pnl 正式零改；
  3. 仅 active 簿入账并改已实现；
  4. 计提企图留痕：审计服务可查拒写痕，时间线可见，标记价盯市不把
     冻结簿仓位当正式计提口径。
本文件只属于 basispad-bugfix-11，禁止与负余额拒写等邻修共用。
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

DB_FILE = ROOT / "data" / "test_bugfix11_accrue.db"


@pytest.fixture()
def client():
    """每测一份干净库，避免与其它红测/冒烟串数据。"""
    dbmod.DB_PATH = DB_FILE
    if DB_FILE.exists():
        DB_FILE.unlink()
    dbmod.init_db()
    from app import app

    with TestClient(app) as c:
        yield c


def _login(client, username, password):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _frozen_sleeve_id(conn):
    row = conn.execute("SELECT id FROM sleeves WHERE status='frozen' ORDER BY id LIMIT 1").fetchone()
    return row["id"]


def _add_position(conn, sleeve_id: int, instrument_id: int, qty: float, realized: float = 0.0):
    """幂等建仓：撞 (sleeve_id,instrument_id) 唯一约束时改为覆盖更新。"""
    conn.execute(
        "INSERT INTO positions(sleeve_id,instrument_id,qty,avg_entry,realized_pnl,updated_at)"
        " VALUES(?,?,?,?,?,?)"
        " ON CONFLICT(sleeve_id,instrument_id) DO UPDATE SET"
        " qty=excluded.qty, avg_entry=excluded.avg_entry,"
        " realized_pnl=excluded.realized_pnl, updated_at=excluded.updated_at",
        (sleeve_id, instrument_id, qty, 100.0, realized, time.time()),
    )
    conn.commit()


def _draft_snapshot(client, h, code: str, instrument_id: int, rate: float = 0.0001, mark: float = 50000.0):
    now = time.time()
    r = client.post(
        "/api/funding/snapshots",
        headers=h,
        json={
            "code": code,
            "instrument_id": instrument_id,
            "rate": rate,
            "mark_price": mark,
            "period_start": now - 28800,
            "period_end": now,
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


# ---------- 红测甲：冻结簿计提整笔拒写，正式 ledger 零增、已实现零改 ----------


def test_frozen_sleeve_accrue_writes_nothing(client):
    h = _login(client, "trader", "trader123")
    with dbmod.connect() as conn:
        frozen_id = _frozen_sleeve_id(conn)
        active_id = conn.execute(
            "SELECT id FROM sleeves WHERE status='active' ORDER BY id LIMIT 1"
        ).fetchone()["id"]
        # 同一标的上，冻结簿与活跃簿都有仓位
        _add_position(conn, frozen_id, 1, 2.0, realized=7.0)
        _add_position(conn, active_id, 1, 1.0, realized=3.0)

    sid = _draft_snapshot(client, h, "FND-FRZ-RED-A", instrument_id=1, rate=0.0001, mark=50000.0)
    r = client.post(f"/api/funding/snapshots/{sid}/accrue", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()

    # 冻结簿：正式 ledger 零增
    with dbmod.connect() as conn:
        frozen_ledgers = conn.execute(
            "SELECT COUNT(*) c FROM funding_ledgers WHERE snapshot_id=? AND sleeve_id=?",
            (sid, frozen_id),
        ).fetchone()["c"]
        active_ledgers = conn.execute(
            "SELECT COUNT(*) c FROM funding_ledgers WHERE snapshot_id=? AND sleeve_id=?",
            (sid, active_id),
        ).fetchone()["c"]
        frozen_realized = conn.execute(
            "SELECT realized_pnl FROM positions WHERE sleeve_id=? AND instrument_id=1",
            (frozen_id,),
        ).fetchone()["realized_pnl"]
        active_realized = conn.execute(
            "SELECT realized_pnl FROM positions WHERE sleeve_id=? AND instrument_id=1",
            (active_id,),
        ).fetchone()["realized_pnl"]

    assert frozen_ledgers == 0, "冻结簿禁止费率计提入账，正式 funding_ledgers 必须零增"
    # 冻结簿已实现零改
    assert frozen_realized == pytest.approx(7.0), "冻结簿正式已实现盈亏必须零改"
    # 仅 active 入账并改已实现
    assert active_ledgers == 1, "仅 active 策略簿允许正式计提"
    expected_pay = -1.0 * 50000.0 * 0.0001  # funding_payment(qty, rate, mark)
    assert active_realized == pytest.approx(3.0 + expected_pay)
    # 返回体需区分：入账行与冻结拒写行（不得把冻结簿伪装成已计提）
    assert "skipped_frozen" in body, "计提响应必须显式列出被拒写的冻结簿"
    assert frozen_id in body["skipped_frozen"]
    assert len(body["ledgers"]) == active_ledgers


def test_frozen_sleeve_attempt_leaves_audit_trace(client):
    """计提企图留痕：审计服务必须能查到 frozen 拒写痕（败方只争用痕）。"""
    h = _login(client, "admin", "admin123")
    with dbmod.connect() as conn:
        frozen_id = _frozen_sleeve_id(conn)
        _add_position(conn, frozen_id, 2, 3.0)
    sid = _draft_snapshot(client, h, "FND-FRZ-RED-B", instrument_id=2)

    r = client.post(f"/api/funding/snapshots/{sid}/accrue", headers=h)
    assert r.status_code == 200, r.text

    audit_rows = client.get("/api/audit?limit=500", headers=h).json()
    traces = [
        a
        for a in audit_rows
        if a["entity"] == "funding_snapshot"
        and str(a["entity_id"]) == str(sid)
        and "frozen" in a["detail"]
    ]
    assert traces, "冻结簿计提企图必须在审计服务留痕（拒写痕），不得静默吞掉"
    # 留痕不产生正式账：本次新建快照下仍无任何 ledger
    with dbmod.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) c FROM funding_ledgers WHERE snapshot_id=? AND sleeve_id=?",
            (sid, frozen_id),
        ).fetchone()["c"] == 0, "冻结簿在本次快照下正式 ledger 必须零增"


def test_frozen_block_visible_across_services(client):
    """跨服务消缺：时间线与标记价盯市口径不得把冻结簿计提当正式入账。"""
    h = _login(client, "trader", "trader123")
    with dbmod.connect() as conn:
        frozen_id = _frozen_sleeve_id(conn)
        _add_position(conn, frozen_id, 1, 2.0)
    sid = _draft_snapshot(client, h, "FND-FRZ-RED-C", instrument_id=1)
    client.post(f"/api/funding/snapshots/{sid}/accrue", headers=h)

    # 历史服务：时间线里该快照仍可追溯（状态 accrued，但不含冻结账）
    events = client.get("/api/history/timeline", headers=h).json()
    snap_events = [e for e in events if e["kind"] == "funding" and e["id"] == sid]
    assert snap_events and snap_events[0]["status"] == "accrued"

    # 标记价服务：盯市行需带 sleeve_status，冻结簿仓位不得标 formal 计提口径
    mtm = client.get("/api/marks/mtm", headers=h).json()
    frozen_rows = [m for m in mtm if m["sleeve_id"] == frozen_id]
    assert frozen_rows, "冻结簿仓位仍应出现在盯市，但其口径必须可识别"
    assert all(m["sleeve_status"] == "frozen" for m in frozen_rows)
    assert all(m.get("formal_funding") is False for m in frozen_rows)

    # 策略簿服务：冻结簿详情不得出现假绿（无正式费率账、状态可识别）
    detail = client.get(f"/api/sleeves/{frozen_id}", headers=h).json()
    assert detail["status"] == "frozen"
    assert detail["formal_funding_ledgers"] == 0
    assert detail["accrue_blocked"] is True
