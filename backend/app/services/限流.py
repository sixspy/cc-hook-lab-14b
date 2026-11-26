"""限流降速续传：对端回限流信号后降速续传，不得立刻进死信。

工程形态（择定）：切流账册轨。
- 降速间隔锁进「切流账册」，信号号为主键，同一信号号并发/重复到达一律幂等，
  后到的一笔不得覆盖先落账的降速间隔；
- 信号解除（拒回）才把端点刷回原速，解除前当前间隔不得回原速；
- 被限流的尝试以「限流降速」落影子账，不计失败、不参与死信晋升对账。

另一形态（只读归档双写两轨）未采用：被限流尝试甩只读归档、发送器改读降速
读集合。本形态的读引用点集中在端点当前间隔与账册，见 投递.投递一次。
"""
from __future__ import annotations
import sqlite3
from app.db import 连接
from app.services import 校验
from app.services.时间 import 此刻


def _间隔(名: str, 值) -> int:
    try:
        n = int(值)
    except (TypeError, ValueError):
        raise ValueError(f"{名}必须是正整数秒")
    if n <= 0:
        raise ValueError(f"{名}必须是正整数秒")
    return n


def 收信号(body: dict) -> dict:
    """登记一条对端限流信号并降速。同信号号幂等，间隔只认首笔落账。"""
    端点键 = 校验.非空("端点键", body.get("端点键"))
    信号号 = 校验.非空("信号号", body.get("信号号"))
    降速 = _间隔("降速间隔秒", body.get("降速间隔秒"))
    t = 此刻()
    conn = 连接()
    try:
        ep = conn.execute("SELECT * FROM 投递端点 WHERE 端点键=?", (端点键,)).fetchone()
        if not ep:
            raise ValueError("无此端点")
        原速 = int(ep["原速间隔秒"])
        try:
            # IMMEDIATE：并发两路在此排队，同信号号靠主键约束只落首笔
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO 切流账册(信号号,端点键,降速间隔秒,原速间隔秒,限流状态,落账时) "
                "VALUES (?,?,?,?,'降速中',?)",
                (信号号, 端点键, 降速, 原速, t),
            )
            首笔 = True
        except sqlite3.IntegrityError:
            conn.rollback()
            首笔 = False
            旧 = conn.execute("SELECT * FROM 切流账册 WHERE 信号号=?", (信号号,)).fetchone()
            if 旧["端点键"] != 端点键:
                raise ValueError("信号号已属其他端点")
            if 旧["限流状态"] == "降速中":
                # 重复信号：间隔锁死，不覆盖、不回原速
                return _端点视图(conn, 端点键)
            降速 = int(旧["降速间隔秒"])
        conn.execute(
            "UPDATE 投递端点 SET 当前间隔秒=?, 限流状态='降速中' WHERE 端点键=?",
            (降速, 端点键),
        )
        conn.execute(
            "INSERT INTO 操作留痕(时刻,操作,事件号,详情) VALUES (?,?,?,?)",
            (t, "限流降速" if 首笔 else "限流信号重复", 信号号, f"{端点键} 间隔{降速}秒"),
        )
        conn.commit()
        return _端点视图(conn, 端点键)
    finally:
        conn.close()


def 解除信号(body: dict) -> dict:
    """拒回：信号解除，端点刷回原速。解除前不允许回原速。"""
    端点键 = 校验.非空("端点键", body.get("端点键"))
    信号号 = 校验.非空("信号号", body.get("信号号"))
    t = 此刻()
    conn = 连接()
    try:
        账 = conn.execute("SELECT * FROM 切流账册 WHERE 信号号=?", (信号号,)).fetchone()
        if not 账:
            raise ValueError("无此限流信号")
        if 账["端点键"] != 端点键:
            raise ValueError("信号号与端点不符")
        conn.execute("BEGIN IMMEDIATE")
        if 账["限流状态"] == "降速中":
            conn.execute(
                "UPDATE 切流账册 SET 限流状态='已恢复', 解除时=? WHERE 信号号=?",
                (t, 信号号),
            )
            conn.execute(
                "INSERT INTO 操作留痕(时刻,操作,事件号,详情) VALUES (?,?,?,?)",
                (t, "限流解除", 信号号, f"{端点键} 回原速{账['原速间隔秒']}秒"),
            )
        # 仅当没有其他仍在降速的账册时才刷回原速
        在降 = conn.execute(
            "SELECT COUNT(*) AS c FROM 切流账册 WHERE 端点键=? AND 限流状态='降速中'",
            (端点键,),
        ).fetchone()["c"]
        if 在降 == 0:
            conn.execute(
                "UPDATE 投递端点 SET 当前间隔秒=原速间隔秒, 限流状态='已恢复' WHERE 端点键=?",
                (端点键,),
            )
        conn.commit()
        return _端点视图(conn, 端点键)
    finally:
        conn.close()


def 账册(端点键: str | None = None) -> list:
    conn = 连接()
    try:
        if 端点键 is None:
            rows = conn.execute("SELECT * FROM 切流账册 ORDER BY 落账时 DESC").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM 切流账册 WHERE 端点键=? ORDER BY 落账时 DESC", (端点键,)
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def 在降速(端点键: str) -> bool:
    conn = 连接()
    try:
        return conn.execute(
            "SELECT 1 FROM 切流账册 WHERE 端点键=? AND 限流状态='降速中' LIMIT 1",
            (端点键,),
        ).fetchone() is not None
    finally:
        conn.close()


def 对账晋升() -> dict:
    """死信晋升对账：影子尝试（限流降速）不计失败，不参与晋升。"""
    conn = 连接()
    try:
        规 = conn.execute("SELECT 值 FROM 签名规 WHERE 键='最大重试'").fetchone()
        最大 = int(规["值"]) if 规 else 3
        rows = conn.execute(
            """
            SELECT 事件号, COUNT(*) AS 真失败
              FROM 投递尝试
             WHERE 状态='失败'
             GROUP BY 事件号
            HAVING COUNT(*) >= ?
            """,
            (最大,),
        ).fetchall()
        晋升 = []
        for r in rows:
            事件号 = r["事件号"]
            已在匣 = conn.execute("SELECT 1 FROM 死信 WHERE 事件号=?", (事件号,)).fetchone()
            仍降速 = conn.execute(
                """
                SELECT 1 FROM 投递尝试 t
                 JOIN 切流账册 z ON z.端点键 = t.端点键
                WHERE t.事件号=? AND t.状态='限流降速' AND z.限流状态='降速中'
                LIMIT 1
                """,
                (事件号,),
            ).fetchone()
            if 已在匣 or 仍降速:
                continue
            晋升.append(事件号)
        return {"最大重试": 最大, "晋升事件": 晋升, "条数": len(晋升)}
    finally:
        conn.close()


def _端点视图(conn, 端点键: str) -> dict:
    return dict(conn.execute(
        "SELECT 端点键, 原速间隔秒, 当前间隔秒, 限流状态 FROM 投递端点 WHERE 端点键=?",
        (端点键,),
    ).fetchone())
