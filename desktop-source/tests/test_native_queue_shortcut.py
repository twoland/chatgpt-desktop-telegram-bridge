"""Native alternate Queue gesture: capability proof, receipts, and uncertainty."""
import hashlib
import json
import shutil
import subprocess
from unittest.mock import AsyncMock

import pytest

import codex_telegram_bridge.current_desktop as module
from codex_telegram_bridge.desktop_client import DesktopQueueModeError, DesktopQueuedReceipt
from codex_telegram_bridge.state import BridgeState
from test_chat_isolation import app, message
from test_current_desktop import TASK, idle_client, log
from test_bridge import make_conversation, make_turn


SOURCE = 'native-alternate-fixture'
PARENT = 'native-parent-fixture'


def verified():
    return {'ok': True, 'modifiers': 2, 'handlerSource': SOURCE, 'parentSource': PARENT}


@pytest.mark.parametrize('changes,expected', [
    ({}, 2), ({'behavior': 'cmdAlways'}, 10), ({'behavior': 'cmdIfMultiline'}, 10),
    ({'behavior': 'newline'}, None), ({'behavior': 'unknown'}, None),
    ({'tipSafe': False}, None), ({'canQueue': False}, None),
    ({'activeResponse': False}, None), ({'defaultQueue': True}, None),
    ({'disabled': True}, None), ({'ariaDisabled': True}, None),
    ({'hidden': True}, None), ({'inert': True}, None),
    ({'duplicateSteer': True}, None), ({'duplicateCache': True}, None),
    ({'duplicateAuth': True}, None), ({'text': 'another draft'}, None),
    ({'activeThread': 'foreign-task'}, None),
    ({'wrappedParent': True}, None), ({'unknownParent': True}, None),
])
@pytest.mark.skipif(shutil.which('node') is None, reason='Node executes the actual capability probe')
async def test_actual_probe_is_read_only_and_requires_positive_native_queue_capability(idle_client, changes, expected):
    client, _ = idle_client
    client._eval_json = AsyncMock(return_value={'ok': False})
    client._call_cdp = AsyncMock()
    with pytest.raises(DesktopQueueModeError):
        await client._queue_with_native_shortcut(TASK, 'follow-up')
    expression = client._eval_json.call_args.args[0]
    fixture = r'''
const input=JSON.parse(require('fs').readFileSync(0,'utf8'));
let focusCalls=0, callbackCalls=0;
const button={disabled:input.disabled,getAttribute:k=>k==='aria-label'?'Steer':k==='aria-disabled'&&input.ariaDisabled?'true':null,
 getBoundingClientRect:()=>({width:input.hidden?0:20,height:20}),closest:()=>input.inert?{}:null};
const controls={querySelectorAll:()=>input.duplicateSteer?[button,button]:[button]};
const composer={getBoundingClientRect:()=>({width:200,height:50}),
 pmViewDesc:{node:{type:{name:'doc'},content:{size:input.text.length},textBetween:()=>input.text}},
 closest:()=>controls,focus:()=>{focusCalls++;document.activeElement=composer;}};
const controller={view:{dom:composer},getEnterBehavior:()=>input.behavior};
const auth={userId:'current-user',accountId:'account',authMethod:'chatgpt',requiresAuth:false};
const cache=Array(54);cache[19]=input.canQueue;cache[20]=controller;cache[21]=input.behavior;
cache[22]=input.defaultQueue;cache[23]=input.activeResponse;cache[51]=controller;
cache[28]=function(){callbackCalls++;};cache[28].toString=()=>input.handlerSource;
const authFiber={memoizedProps:{value:auth}};
if(input.duplicateAuth)authFiber.child={memoizedProps:{value:{...auth,userId:'other-user'}}};
const fiber={memoizedProps:{activeThreadId:input.activeThread,value:controller},child:authFiber,
 updateQueue:{memoCache:{data:input.duplicateCache?[cache,cache]:[cache]}}};
fiber.type=function(){};fiber.type.toString=()=>input.parentSource;
fiber.elementType=input.wrappedParent?{type:fiber.type}:fiber.type;
if(input.unknownParent)fiber.type={};
const root={__reactContainerTest:{stateNode:{current:fiber}}};
global.document={activeElement:null,getElementById:()=>root,querySelectorAll:s=>s.includes('contenteditable')?[composer]:[]};
global.getComputedStyle=()=>({visibility:'visible',display:'block'});
global.localStorage={getItem:k=>input.tipSafe&&k.endsWith(':shown')?'1':null};
const result=eval(input.expression);
process.stdout.write(JSON.stringify({result,focusCalls,callbackCalls,text:input.text}));
'''
    values = dict(behavior='enter', tipSafe=True, canQueue=True, activeResponse=True,
                  defaultQueue=False, disabled=False, ariaDisabled=False, hidden=False,
                  inert=False, duplicateSteer=False, duplicateCache=False, duplicateAuth=False,
                  text='follow-up', activeThread=TASK, handlerSource=SOURCE, parentSource=PARENT,
                  wrappedParent=False, unknownParent=False, expression=expression)
    values.update(changes)
    run = subprocess.run([shutil.which('node'), '-e', fixture], input=json.dumps(values),
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    outcome = json.loads(run.stdout)
    assert outcome['callbackCalls'] == 0
    assert outcome['text'] == values['text']
    if expected is None:
        assert not outcome['result']['ok']
        assert outcome['focusCalls'] == 0
    else:
        assert outcome['result'] == {'ok': True, 'modifiers': expected, 'handlerSource': SOURCE, 'parentSource': PARENT}
        assert outcome['focusCalls'] == 0
    client._call_cdp.assert_not_awaited()


async def test_handler_fingerprint_change_fails_closed_without_key_dispatch(idle_client):
    client, _ = idle_client
    client._eval_json = AsyncMock(return_value=verified())
    client._call_cdp = AsyncMock()
    with pytest.raises(DesktopQueueModeError):
        await client._queue_with_native_shortcut(TASK, 'follow-up')
    client._call_cdp.assert_not_awaited()


async def test_alternate_gesture_keeps_verify_checkpoint_and_requires_actual_native_receipt(idle_client, monkeypatch):
    client, _ = idle_client
    monkeypatch.setattr(module, 'QUEUE_ALTERNATE_HANDLER_SHA256', hashlib.sha256(SOURCE.encode()).hexdigest())
    monkeypatch.setattr(module, 'QUEUE_PARENT_COMPONENT_SHA256', hashlib.sha256(PARENT.encode()).hexdigest())
    client._eval_json = AsyncMock(side_effect=[
        {'ok': False, 'error': 'choose-queue-follow-up-behavior-in-app-settings'}, verified(), verified()])
    client._call_cdp = AsyncMock()
    client.read_thread = AsyncMock(return_value=make_conversation(TASK, turns=[make_turn('busy', 'inProgress')]))
    client._visible_native_queue = AsyncMock(return_value=[{'id': 'real-native-id', 'text': 'follow-up'}])
    phases=[]
    async def checkpoint(value):phases.append(value)
    result = await client._submit_and_wait(TASK, 'follow-up', {'busy'}, checkpoint=checkpoint, queue_if_busy=True)
    assert result == DesktopQueuedReceipt('real-native-id')
    assert phases == ['verify']
    assert [(c.args[1]['type'], c.args[1]['modifiers']) for c in client._call_cdp.call_args_list] == [('keyDown', 2), ('keyUp', 0)]
    assert all(c.kwargs['_allow_reconnect'] is False for c in client._call_cdp.call_args_list)


async def test_unknown_alternate_submission_reconciles_exact_queue_after_restart_without_resend(app, idle_client, monkeypatch):
    client, _ = idle_client
    monkeypatch.setattr(module, 'QUEUE_ALTERNATE_HANDLER_SHA256', hashlib.sha256(SOURCE.encode()).hexdigest())
    monkeypatch.setattr(module, 'QUEUE_PARENT_COMPONENT_SHA256', hashlib.sha256(PARENT.encode()).hexdigest())
    client._eval_json = AsyncMock(side_effect=[
        {'ok': False, 'error': 'choose-queue-follow-up-behavior-in-app-settings'}, verified(), verified()])
    native=[]
    async def uncertain(method, values, **kwargs):
        if values['type'] == 'keyDown':
            native.append({'id': 'actually-queued', 'text': submitted[0]})
            raise OSError('Acknowledgment lost')
    client._call_cdp = AsyncMock(side_effect=uncertain)
    submitted=[]
    async def send(task, text, *, checkpoint, **kwargs):
        submitted.append(text)
        return await client._submit_and_wait(TASK, text, {'old-a'}, checkpoint=checkpoint, queue_if_busy=True)
    app.desktop.supports_native_queue = True
    app.desktop.send_message = AsyncMock(side_effect=send)
    await app._handle_telegram_message(message('/ask Queue this exact request', message_id=10))
    saved=BridgeState.load(app.config.bridge.state_path)
    assert saved.threads['task-a'].queued_inputs[0].phase == 'verify'
    assert 'Telegram message ID: 10' in submitted[0]
    app.state=saved
    thread=app.state.threads['task-a']
    thread.queued_inputs[0].next_attempt_at=0
    app.desktop.read_native_queue=AsyncMock(return_value=native)
    await app._attempt_queued_input(thread)
    assert thread.input_receipts['-1001:10'] == {'status': 'queued', 'queue_id': 'actually-queued'}
    assert thread.reaction_deliveries['-1001:10']['stage'] == 'queued'
    assert not thread.relay_turn_ids
    app.desktop.send_message.assert_awaited_once()
    assert [c.args[1]['type'] for c in client._call_cdp.call_args_list] == ['keyDown','keyUp']


async def test_unchanged_handler_with_changed_parent_layout_never_dispatches(idle_client, monkeypatch):
    client, _ = idle_client
    monkeypatch.setattr(module, 'QUEUE_ALTERNATE_HANDLER_SHA256', hashlib.sha256(SOURCE.encode()).hexdigest())
    monkeypatch.setattr(module, 'QUEUE_PARENT_COMPONENT_SHA256', hashlib.sha256(PARENT.encode()).hexdigest())
    client._eval_json=AsyncMock(return_value={**verified(), 'parentSource': 'same-handler-new-parent-layout'})
    client._call_cdp=AsyncMock()
    with pytest.raises(DesktopQueueModeError):
        await client._queue_with_native_shortcut(TASK, 'follow-up')
    client._call_cdp.assert_not_awaited()
    client._eval_json.assert_awaited_once()


@pytest.mark.parametrize('drift', [{'modifiers': 10}, {'parentSource': 'changed-parent'}, {'ok': False}])
async def test_final_focus_revalidates_capability_and_preference(idle_client, monkeypatch, drift):
    client, _ = idle_client
    monkeypatch.setattr(module, 'QUEUE_ALTERNATE_HANDLER_SHA256', hashlib.sha256(SOURCE.encode()).hexdigest())
    monkeypatch.setattr(module, 'QUEUE_PARENT_COMPONENT_SHA256', hashlib.sha256(PARENT.encode()).hexdigest())
    client._eval_json=AsyncMock(side_effect=[verified(), {**verified(), **drift}])
    client._call_cdp=AsyncMock()
    with pytest.raises(DesktopQueueModeError):
        await client._queue_with_native_shortcut(TASK, 'follow-up')
    client._call_cdp.assert_not_awaited()
