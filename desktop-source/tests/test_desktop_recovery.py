from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import asyncio
import pytest
from codex_telegram_bridge import desktop_recovery as m
from codex_telegram_bridge.config import BridgeConfig
from codex_telegram_bridge.desktop_client import DesktopConversation, DesktopTurn
from codex_telegram_bridge.state import BridgeState


def test_new_process_grace_flag_and_cooldown():
    d={'healthy_pid':1,'offline_since':100}
    assert m.restart_candidate(d,(2,'/app'),200,90)
    for process in [None,(1,'/app'),(2,'/app --remote-debugging-port=9229')]:
        assert not m.restart_candidate(d,process,200,90)
    assert not m.restart_candidate({},(2,'/app'),200,90)
    assert not m.restart_candidate(d,(2,'/app'),180,90)
    assert not m.restart_candidate({**d,'attempted_pid':2},(2,'/app'),200,90)
    assert not m.restart_candidate({**d,'last_attempt':150},(2,'/app'),200,90)
    assert m.restart_candidate({**d,'last_attempt':150},(3,'/app'),4000,90)


def test_opt_in_config_and_attempt_survive_restart(tmp_path):
    assert not BridgeConfig().desktop_auto_recover
    for value in [0,29,float('nan'),float('inf')]:
        with pytest.raises(ValueError):BridgeConfig(desktop_recovery_grace_seconds=value)
    p=tmp_path/'state.json';s=BridgeState();s.desktop_recovery={'attempted_pid':123,'last_attempt':500};s.save(p)
    assert BridgeState.load(p).desktop_recovery==s.desktop_recovery


@pytest.mark.asyncio
@pytest.mark.parametrize('status,expected',[('completed',True),('inProgress',False),(None,False)])
async def test_active_or_unknown_registered_work_blocks(status,expected):
    c=NS(latest_turn=DesktopTurn('t',status))
    app=NS(routing=NS(titles={'a':'Agent'}),desktop=NS(read_thread=AsyncMock(return_value=c)))
    assert await m.DesktopRecoveryMixin._registered_agents_idle(app)==expected


@pytest.mark.asyncio
async def test_failure_releases_and_does_not_retry(monkeypatch,tmp_path):
    calls=[]
    class Booking:
        def __init__(self,*a,**kw):pass
        def try_claim(self):calls.append('claim');return True
        def verify(self):calls.append('verify')
        def release(self):calls.append('release')
    monkeypatch.setattr(m,'DesktopBooking',Booking)
    monkeypatch.setattr(m,'app_identity',lambda p:('/app','bundle'))
    monkeypatch.setattr(m,'process_identity',AsyncMock(return_value=(2,'/app')))
    monkeypatch.setattr(m,'endpoint_ready',AsyncMock(return_value=False))
    monkeypatch.setattr(m.time,'time',lambda:5000)
    app=NS(state=BridgeState(),config=NS(desktop=NS(app_path=tmp_path,remote_debugging_port=9229),bridge=BridgeConfig(desktop_auto_recover=True)),desktop=NS(_ui_lock=asyncio.Lock()),_save_state=AsyncMock(),_registered_agents_idle=AsyncMock(return_value=True),_recovery_notice=AsyncMock(),_graceful_relaunch=AsyncMock(side_effect=RuntimeError('quit refused')))
    app.state.desktop_recovery={'healthy_pid':1,'offline_since':100}
    with pytest.raises(RuntimeError):await m.DesktopRecoveryMixin._desktop_recovery_once(app)
    assert calls==['claim','verify','release']
    assert app.state.desktop_recovery['attempted_pid']==2
    assert app.state.desktop_recovery['result']=='failed'
    await m.DesktopRecoveryMixin._desktop_recovery_once(app)
    assert app._graceful_relaunch.await_count==1
    # Refused reservations must never attempt to release another owner.
    app.state.desktop_recovery={'healthy_pid':1,'offline_since':100}
    monkeypatch.setattr(Booking,'try_claim',lambda self: False)
    monkeypatch.setattr(Booking,'cancel_reservation',lambda self: calls.append('cancel'),raising=False)
    calls.clear()
    await m.DesktopRecoveryMixin._desktop_recovery_once(app)
    assert calls==['cancel']


@pytest.mark.asyncio
async def test_healthy_connection_establishes_baseline(monkeypatch,tmp_path):
    monkeypatch.setattr(m,'app_identity',lambda p:('/app','bundle'))
    monkeypatch.setattr(m,'process_identity',AsyncMock(return_value=(2,'/app --remote-debugging-port=9229')))
    monkeypatch.setattr(m,'endpoint_ready',AsyncMock(return_value=True))
    app=NS(state=BridgeState(),config=NS(desktop=NS(app_path=tmp_path)),_save_state=AsyncMock())
    await m.DesktopRecoveryMixin._desktop_recovery_once(app)
    assert app.state.desktop_recovery=={'healthy_pid':2}
    app._save_state.assert_awaited_once()
