from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import anyio
import pytest
from pydantic import JsonValue
from tests.channel_submission_fixtures import ChannelDatabase

from app.db.pool import close_pool, init_pool
from app.records.zalo_personal import ZaloConnection
from app.services.channels import zalo_personal_child as child_module
from app.services.channels.zalo_personal_protocol import ChildFrame, SendResult

BRIDGE = r"""
import base64,json,sys,psycopg
from datetime import datetime,timezone,timedelta
init=json.loads(sys.stdin.readline())
assert init['type']=='init' and init['credentials'] is None
token=init['token']
def emit(kind,identifier=None,**fields):
    print(json.dumps(dict(type=kind,id=identifier or kind,token=token,**fields)),flush=True)
emit('qr',value=base64.b64encode(b'\x89PNG\r\n\x1a\nimage').decode(),
     expires_at=(datetime.now(timezone.utc)+timedelta(seconds=100)).isoformat())
emit('creds_set',creds='opaque-session')
sent=False
messages_pending=False
for line in sys.stdin:
    frame=json.loads(line)
    assert frame['token']==token
    match frame['type']:
        case 'result':
            assert frame['request_id']=='creds_set' and frame['ok']
            with psycopg.connect(sys.argv[1]) as db:
                sealed=db.execute('SELECT ciphertext FROM zalo_personal_auth').fetchone()[0]
                assert b'opaque-session' not in sealed
            emit('identity',account_id='123456789')
            emit('ready')
            messages_pending=sys.argv[2]=='messages'
        case 'send':
            assert not sent and frame['thread_id']=='987654321' and frame['text']=='reply'
            with psycopg.connect(sys.argv[1]) as db:
                row=db.execute('SELECT state,text FROM zalo_personal_sends WHERE command_id=%s',
                               (frame['command_id'],)).fetchone()
                assert row==('dispatch_started','reply')
            sent=True
            emit('send_result',command_id=frame['command_id'],message_id='sdk-message',outcome='accepted')
        case 'shutdown':
            emit('closed',reason='shutdown')
            break
        case 'lease':
            assert frame['lease_ms']==30000
            if messages_pending:
                # A ready frame is not an acknowledgement. Intake rejects events older than committed activation.
                with psycopg.connect(sys.argv[1]) as db:
                    active=db.execute("SELECT activated_at FROM zalo_personal_connections").fetchone()[0]
                if active is None:
                    continue
                messages_pending=False
                message=dict(message_id='incoming-1',sender_id='987654321',thread_id='987654321',
                             from_me=False,timestamp=int(active.timestamp()),text='hello')
                emit('message','unbound',**dict(message,message_id='unbound-1'))
                emit('message','original',**message)
                emit('message','replay',**message)
        case 'typing':
            assert frame['thread_id']=='987654321'
        case _:
            raise AssertionError(frame['type'])
"""

# A paired bridge scripted by its first argument. Every mode but `successor` announces its drain on the first command
# and refuses a second one; they differ in how they answer and how they end. `rotate` also refreshes its login while
# draining and must see it acknowledged before it is asked to close. `nonzero` closes drained and then exits with an
# error status, `hangs` closes drained and then never exits. `successor` takes the one reply it expects and the login
# it must start with.
ROTATING_BRIDGE = r"""
import json,os,sys
init=json.loads(sys.stdin.readline())
mode=sys.argv[1]
assert init['type']=='init' and init['credentials']==(sys.argv[3] if mode=='successor' else 'opaque-session')
token=init['token']
def emit(kind,**fields):
    print(json.dumps(dict(type=kind,id=kind,token=token,**fields)),flush=True)
emit('identity',account_id='123456789')
emit('ready')
sent=0
unacked=False
for line in sys.stdin:
    frame=json.loads(line)
    assert frame['token']==token
    match frame['type']:
        case 'send':
            sent+=1
            if mode=='successor':
                assert frame['text']==sys.argv[2]
            else:
                assert sent==1,'a retiring bridge was handed a second command'
                emit('drain')
                if mode=='rotate':
                    unacked=True
                    emit('creds_set',creds='refreshed-session')
            if mode=='crash':
                os._exit(1)
            if mode!='silent':
                emit('send_result',command_id=frame['command_id'],message_id='sdk-'+frame['text'],outcome='accepted')
            if mode=='unasked':
                emit('closed',reason='drained')
                break
        case 'result':
            assert frame['request_id']=='creds_set' and frame['ok']
            unacked=False
        case 'shutdown':
            assert not unacked,'the login refreshed while draining was never acknowledged'
            if mode=='killed':
                os._exit(1)
            emit('closed',reason='shutdown' if mode in ('successor','refuses','silent') else 'drained')
            break
        case 'lease':
            assert frame['lease_ms']==30000
        case 'typing':
            pass
        case _:
            raise AssertionError(frame['type'])
if mode=='nonzero':
    os._exit(2)
if mode=='hangs':
    sys.stdin.read()
"""


def frames_written(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, JsonValue]]:
    """Every frame any child writes to its bridge, which still receives it."""
    frames: list[dict[str, JsonValue]] = []
    write = child_module.ZaloChild.write

    async def recorded(self: child_module.ZaloChild, value: dict[str, JsonValue]) -> None:
        frames.append(value)
        await write(self, value)

    monkeypatch.setattr(child_module.ZaloChild, "write", recorded)
    return frames


def results_seen(monkeypatch: pytest.MonkeyPatch, count: int) -> anyio.Event:
    """Set once the child has recorded the test's `count`th send result."""
    seen = 0
    recorded = anyio.Event()
    original = child_module.handle_frame

    async def observed(connection: ZaloConnection, frame: ChildFrame) -> None:
        nonlocal seen
        await original(connection, frame)
        if isinstance(frame, SendResult):
            seen += 1
            if seen == count:
                recorded.set()

    monkeypatch.setattr(child_module, "handle_frame", observed)
    return recorded


@asynccontextmanager
async def pooled(f: ChannelDatabase) -> AsyncGenerator[None]:
    await init_pool(conninfo=f.db.conninfo, min_size=1, max_size=4)
    try:
        yield
    finally:
        await close_pool()
