"""争用失败测（信红）：两路并发处理同一条限流信号，间隔互相覆盖。

两名同时处理同一条限流信号，会互相覆盖降速间隔，静默成功把还在降速的
尝试推进死信。切流账册对同一信号号幂等：只认首笔降速间隔，拒回前不覆盖、
不回原速。
"""
import os
import tempfile
import threading
from pathlib import Path

_tmp = tempfile.mkdtemp()
os.environ['数据目录'] = _tmp
os.environ['夹具目录'] = str(Path(__file__).resolve().parents[2] / 'fixtures')

from app import seed
from app.db import 连接
from app.services import 入队, 投递, 夹具, 签名目录, 限流


def setup_module():
    seed.初始化库()


def test_两路并发写同一条信号间隔不互相覆盖():
    体 = 夹具.读取('对端限流信号')
    基信号 = 体['限流信号']
    信号号 = 基信号['信号号'] + '-c'

    屏障 = threading.Barrier(2)
    错 = []

    def 一路(间隔):
        try:
            屏障.wait()
            限流.收信号({
                '端点键': 'ep-billing',
                '信号号': 信号号,
                '降速间隔秒': 间隔,
            })
        except BaseException as e:  # noqa: BLE001 - 测试线程需吞错回主线程
            错.append(repr(e))

    t1 = threading.Thread(target=一路, args=(30,))
    t2 = threading.Thread(target=一路, args=(99,))
    t1.start(); t2.start()
    t1.join(10); t2.join(10)
    assert not 错

    账 = 限流.账册('ep-billing')
    同信号 = [r for r in 账 if r['信号号'] == 信号号]
    assert len(同信号) == 1
    ep = next(r for r in 签名目录.端点列表() if r['端点键'] == 'ep-billing')
    assert ep['限流状态'] == '降速中'
    # 账册、端点账实一致，且只可能是先落账的那一笔，99 不得静默覆盖 30
    assert ep['当前间隔秒'] == 同信号[0]['降速间隔秒']
    assert ep['当前间隔秒'] in (30, 99)


def test_并发下仍在降速的尝试不会被静默推进死信():
    体 = 夹具.读取('对端限流信号')
    限流.收信号(dict(体['限流信号'], 信号号='RL-c-race'))
    ev = 入队.建事件(dict(体['事件'][0], 载荷摘要='rl-c-race'))
    eid = ev['事件号']

    屏障 = threading.Barrier(2)
    果 = []

    def 投一路():
        try:
            屏障.wait()
            果.append(投递.投递一次(eid, 限流=True))
        except BaseException as e:  # noqa: BLE001
            果.append({'错误': repr(e)})

    t1 = threading.Thread(target=投一路)
    t2 = threading.Thread(target=投一路)
    t1.start(); t2.start()
    t1.join(10); t2.join(10)

    assert len(果) == 2 and all('错误' not in x for x in 果)
    assert all(x['事件状态'] == '投递中' and x['状态'] == '限流降速' for x in 果)
    assert not 连接().execute(
        "SELECT 1 FROM 死信 WHERE 事件号=?", (eid,)
    ).fetchone()
    assert eid not in 限流.对账晋升()['晋升事件']


def test_重复信号拒回前不刷回原速():
    体 = 夹具.读取('对端限流信号')
    # 先清掉同模块前两个用例挂在 ep-billing 上的在降信号，隔离本用例
    for z in 限流.账册('ep-billing'):
        if z['限流状态'] == '降速中':
            限流.解除信号({'端点键': 'ep-billing', '信号号': z['信号号']})
    信号号 = 体['限流信号']['信号号'] + '-dup'
    第一 = 限流.收信号({'端点键': 'ep-billing', '信号号': 信号号, '降速间隔秒': 30})
    # 同信号号、不同间隔再来一笔：幂等，不许覆盖
    第二 = 限流.收信号({'端点键': 'ep-billing', '信号号': 信号号, '降速间隔秒': 12})
    assert 第一['当前间隔秒'] == 第二['当前间隔秒'] == 30
    ep = next(r for r in 签名目录.端点列表() if r['端点键'] == 'ep-billing')
    assert ep['当前间隔秒'] == 30 and ep['限流状态'] == '降速中'

    # 解除才准回原速
    限流.解除信号({'端点键': 'ep-billing', '信号号': 信号号})
    ep = next(r for r in 签名目录.端点列表() if r['端点键'] == 'ep-billing')
    assert ep['限流状态'] == '已恢复'
    assert ep['当前间隔秒'] == ep['原速间隔秒']
