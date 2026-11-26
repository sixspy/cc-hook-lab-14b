"""失败测乙（流红）：降速对账把仍在降速的影子尝试误标成已失败进死信。

限流尝试是降速续传的影子，不计失败、不参与死信晋升对账；
账册间隔与端点当前间隔必须账实相符。
"""
import os
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp()
os.environ['数据目录'] = _tmp
os.environ['夹具目录'] = str(Path(__file__).resolve().parents[2] / 'fixtures')

from app import seed
from app.db import 连接
from app.services import 入队, 投递, 夹具, 签名目录, 限流


def setup_module():
    seed.初始化库()


def _限流尝试数(事件号):
    return 连接().execute(
        "SELECT COUNT(*) AS c FROM 投递尝试 WHERE 事件号=? AND 状态='限流降速'",
        (事件号,),
    ).fetchone()['c']


def _真失败数(事件号):
    return 连接().execute(
        "SELECT COUNT(*) AS c FROM 投递尝试 WHERE 事件号=? AND 状态='失败'",
        (事件号,),
    ).fetchone()['c']


def test_降速影子尝试不被对账晋升死信():
    体 = 夹具.读取('对端限流信号')
    限流.收信号(dict(体['限流信号'], 信号号='RL-b-01'))
    ev = 入队.建事件(dict(体['事件'][0], 载荷摘要='rl-b-shadow'))
    eid = ev['事件号']

    # 最大重试默认 3；连压 6 次限流信号，远超重试上限
    for _ in range(6):
        r = 投递.投递一次(eid, 限流=True)
        assert r['事件状态'] == '投递中'

    assert _限流尝试数(eid) == 6
    assert _真失败数(eid) == 0
    rep = 限流.对账晋升()
    assert eid not in rep['晋升事件']
    assert not 连接().execute(
        "SELECT 1 FROM 死信 WHERE 事件号=?", (eid,)
    ).fetchone()
    assert 签名目录.事件一条(eid)['状态'] == '投递中'


def test_账实间隔与死信晋升对得上():
    体 = 夹具.读取('对端限流信号')
    限流.收信号(dict(体['限流信号'], 信号号='RL-b-02', 降速间隔秒=30))
    ep = next(r for r in 签名目录.端点列表() if r['端点键'] == 'ep-billing')
    账 = [r for r in 限流.账册('ep-billing') if r['信号号'] == 'RL-b-02']
    assert len(账) == 1
    assert 账[0]['降速间隔秒'] == ep['当前间隔秒'] == 30
    assert ep['限流状态'] == '降速中'

    # 解除前任何对账都不得产生限流事件的死信
    rep = 限流.对账晋升()
    限流事件 = [r['事件号'] for r in 连接().execute(
        "SELECT DISTINCT 事件号 FROM 投递尝试 WHERE 状态='限流降速'"
    ).fetchall()]
    assert all(x not in rep['晋升事件'] for x in 限流事件)


def test_解除后真失败才准晋升且间隔回原速():
    体 = 夹具.读取('对端限流信号')
    # 先清掉本模块前面用例挂在 ep-billing 上的全部在降信号，端点才回原速
    for z in 限流.账册('ep-billing'):
        if z['限流状态'] == '降速中':
            限流.解除信号({'端点键': 'ep-billing', '信号号': z['信号号']})
    ep = next(r for r in 签名目录.端点列表() if r['端点键'] == 'ep-billing')
    assert ep['限流状态'] == '已恢复'
    assert ep['当前间隔秒'] == ep['原速间隔秒']

    ev = 入队.建事件({'事件类型': 'x.fail', '端点键': 'ep-billing', '载荷摘要': 'rl-b-real'})
    eid = ev['事件号']
    last = None
    for _ in range(5):
        last = 投递.投递一次(eid, 强制失败=True)
        if last.get('事件状态') == '死信':
            break
    assert last['事件状态'] == '死信'
    dl = 连接().execute("SELECT * FROM 死信 WHERE 事件号=?", (eid,)).fetchone()
    assert dl['失败次数'] == 3
    # 真失败且未入匣者，对账应报晋升（模拟入匣前的对账时点）
    conn = 连接()
    conn.execute("DELETE FROM 死信 WHERE 事件号=?", (eid,))
    conn.commit()
    conn.close()
    rep = 限流.对账晋升()
    assert eid in rep['晋升事件']
