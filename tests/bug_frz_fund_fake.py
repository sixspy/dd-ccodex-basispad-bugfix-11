"""BUGFIX-11 红测乙：费率页把影子冻结簿支付当成已计提假绿（旁路修红）。

冻结修锚（乙路径）：冻结簿支付只进影子台账，正式已实现零改。
甲路径落地后系统不会为冻结簿新写正式账，但历史/旁路数据（含冻结前
留下的旧 ledger、或任何影子口径）在费率页仍可能被渲染成「已计提」绿标。
本红测钉死：
  1. /api/funding/ledgers 每行必须带 sleeve_status 与 formal 口径位，
     冻结簿行 formal=False，禁止冒充已计提；
  2. 前端资金费率页必须据口径位区分正式/影子，禁止只改页角标动画；
  3. 前端策略纸面簿页必须显式标识冻结簿「禁费率计提」。
本文件只属于 basispad-bugfix-11，禁止邻修挪用。
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("BASISPAD_TEST", "1")

import db as dbmod  # noqa: E402

DB_FILE = ROOT / "data" / "test_bugfix11_fake.db"


@pytest.fixture()
def client():
    dbmod.DB_PATH = DB_FILE
    if DB_FILE.exists():
        DB_FILE.unlink()
    dbmod.init_db()
    from app import app

    with TestClient(app) as c:
        yield c


def _login(client, username="trader", password="trader123"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_ledger_rows_carry_sleeve_status_and_formal_flag(client):
    """旁路数据接口：冻结簿的费率行不得被标成正式已计提。"""
    h = _login(client)
    with dbmod.connect() as conn:
        frozen_id = conn.execute(
            "SELECT id FROM sleeves WHERE status='frozen' ORDER BY id LIMIT 1"
        ).fetchone()["id"]
        active_id = conn.execute(
            "SELECT id FROM sleeves WHERE status='active' ORDER BY id LIMIT 1"
        ).fetchone()["id"]
        snap = conn.execute("SELECT id FROM funding_snapshots ORDER BY id LIMIT 1").fetchone()
        sid = snap["id"] if snap else 1
        if not snap:
            conn.execute(
                "INSERT INTO funding_snapshots(code,instrument_id,rate,mark_price,status,"
                "period_start,period_end,created_at,note) VALUES(?,?,?,?,?,?,?,?,?)",
                ("FND-FAKE-01", 1, 0.0001, 50000.0, "accrued", time.time() - 100, time.time(), time.time(), ""),
            )
            sid = conn.execute("SELECT id FROM funding_snapshots ORDER BY id DESC LIMIT 1").fetchone()["id"]
        now = time.time()
        # 冻结簿旁路/历史支付行（模拟冻结前残留或影子口径）
        conn.execute(
            "INSERT INTO funding_ledgers(code,snapshot_id,sleeve_id,instrument_id,position_qty,payment,status,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            ("FLG-FAKE-FRZ", sid, frozen_id, 1, 2.0, -10.0, "accrued", now),
        )
        # 活跃簿正式行
        conn.execute(
            "INSERT INTO funding_ledgers(code,snapshot_id,sleeve_id,instrument_id,position_qty,payment,status,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            ("FLG-FAKE-ACT", sid, active_id, 1, 1.0, -5.0, "accrued", now),
        )
        conn.commit()

    rows = client.get("/api/funding/ledgers", headers=h).json()
    frz = [r for r in rows if r["code"] == "FLG-FAKE-FRZ"]
    act = [r for r in rows if r["code"] == "FLG-FAKE-ACT"]
    assert frz and act

    # 冻结簿行：必须可识别且 formal 口径为 False —— 禁止假绿
    frz_row = frz[0]
    assert frz_row["sleeve_status"] == "frozen", "台账行必须联查策略簿状态"
    assert frz_row["formal"] is False, "冻结簿支付属影子/非正式口径，禁止标成已计提"
    # 活跃簿正式行口径为真
    assert act[0]["sleeve_status"] == "active"
    assert act[0]["formal"] is True

    # snapshot_id 过滤同样带口径位（费率页按快照查台账的实际路径）
    filtered = client.get(f"/api/funding/ledgers?snapshot_id={sid}", headers=h).json()
    assert all("formal" in r and "sleeve_status" in r for r in filtered)
    assert all(r["formal"] is False for r in filtered if r["sleeve_status"] == "frozen")


def test_funding_frontend_distinguishes_shadow_from_formal():
    """前端资金费率页：必须按 formal 口径渲染，影子/冻结行不得显示已计提绿。"""
    view = (ROOT / "frontend" / "js" / "views" / "funding_view.js").read_text(encoding="utf-8")
    # 必须消费后端口径位与簿状态，而不是只看 ledger 自身 status 字段
    assert "formal" in view, "资金费率页必须识别 formal 口径位"
    assert "sleeve_status" in view, "资金费率页必须展示策略簿状态"
    assert "frozen" in view, "冻结/影子行必须有区别于正式计提的渲染"
    # 禁止只改页角标动画：台账表本身要随口径变化
    assert "ledgers" in view


def test_sleeves_frontend_marks_frozen_accrue_blocked():
    """前端策略纸面簿页：冻结簿必须显式标识禁费率计提，不得只给状态上色。"""
    view = (ROOT / "frontend" / "js" / "views" / "sleeves_view.js").read_text(encoding="utf-8")
    assert "frozen" in view
    assert "计提" in view, "冻结簿必须明示「禁费率计提」，禁止只改 tag 动画"
