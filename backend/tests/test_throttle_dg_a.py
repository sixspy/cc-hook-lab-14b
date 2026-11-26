"""失败测甲（限红）：一收到限流信号就进死信。

骨签：限流后降速续传不得立刻进死信。
复现夹具键：对端限流信号。
"""
import os
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp()
os.environ['数据目录'] = _tmp
os.environ['夹具目录'] = str(Path(__file__).resolve().parents[2] / 'fixtures')

from app import seed
from app.db import 库路径, 连接
from app.services import 入队, 投递, 死信, 夹具, 签名目录, 限流


def setup_module():
    seed.初始化库()


def _读端点(端点键):
    return next(r for r in 签名目录.端点列表() if r['端点键'] == 端点键)


def test_收到限流信号即降速续传不进死信():
    体 = 夹具.读取('对端限流信号')
    信号 = 体['限流信号']
    ev = 入队.建事件(体['事件'][0])
    eid = ev['事件号']

    rep = 限流.收信号(信号)
    assert rep['限流状态'] == '降速中'
    assert rep['当前间隔秒'] == 30

    # 带着限流信号投递：降速续传，不许直接打进死信
    r = 投递.投递一次(eid, 限流=True)
    assert r['状态'] == '限流降速'
    assert r['事件状态'] == '投递中'
    assert r['降速间隔秒'] == 30
    assert 签名目录.事件一条(eid)['状态'] != '死信'
    assert 死信.列表() == [] or all(x['事件号'] != eid for x in 死信.列表())

    # 连续限流也始终是降速续传，绝不晋升死信
    for _ in range(5):
        r = 投递.投递一次(eid, 限流=True)
        assert r['事件状态'] == '投递中'
        assert r['状态'] == '限流降速'
    assert not 连接().execute(
        "SELECT 1 FROM 死信 WHERE 事件号=?", (eid,)
    ).fetchone()


def test_端点上写出当前间隔():
    体 = 夹具.读取('对端限流信号')
    信号 = dict(体['限流信号'])
    信号['信号号'] = 'RL-billing-间隔'
    信号['降速间隔秒'] = 45
    限流.收信号(信号)

    ep = _读端点('ep-billing')
    assert ep['限流状态'] == '降速中'
    assert ep['当前间隔秒'] == 45
    assert ep['原速间隔秒'] < 45


def test_信号解除前不能恢复原速():
    ep = _读端点('ep-billing')
    assert ep['限流状态'] == '降速中'
    assert ep['当前间隔秒'] != ep['原速间隔秒']

    账 = 限流.账册('ep-billing')
    assert 账 and 账[0]['限流状态'] == '降速中'


def test_页面写降速续传未进死信():
    from app.factory import create_app
    c = create_app().test_client()
    c.post('/api/登录', json={'账号': 'admin', '密码': '123456'})
    页 = c.get('/端点名册.html').get_data(as_text=True)
    assert '降速续传' in 页
    死信页 = c.get('/死信匣.html').get_data(as_text=True)
    assert '降速续传' in 死信页

    rows = c.get('/api/死信').get_json()
    体 = 夹具.读取('对端限流信号')
    eids = {e['事件号'] for e in 签名目录.事件列表()
            if e['载荷摘要'] == 体['事件'][0]['载荷摘要']}
    assert all(r['事件号'] not in eids for r in rows)
