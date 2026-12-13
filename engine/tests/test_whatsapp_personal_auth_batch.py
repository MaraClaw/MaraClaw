import json
import sys
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import anyio
import pytest
from fastapi import HTTPException
from tests.channel_submission_fixtures import channel_db, receipt_db
from tests.test_whatsapp_personal_surfaces import personal_pool

from app.dao.whatsapp_personal_auth_dao import AuthMutation, list_auth_ids, write_auth
from app.dao.whatsapp_personal_dao import claim, get_personal
from app.db.errors import CheckViolationError
from app.db.session import transaction
from app.services.channels.whatsapp_personal_child import PersonalChild
from app.services.channels.whatsapp_personal_control import start
from app.services.channels.whatsapp_personal_protocol import AUTH_LIST_ID_MAX_BYTES

__all__ = ["channel_db", "receipt_db"]

_PRELUDE = """
import json,sys
init=json.loads(sys.stdin.readline())
token=init['token']
def emit(value):
 value.update(token=token)
 print(json.dumps(value),flush=True)
def verdict(ident):
 for line in sys.stdin:
  frame=json.loads(line)
  if frame['type']=='result' and frame['id']==ident:
   return frame['ok']
 return None
"""


async def claimed(f):
    async with transaction(f.db.first):
        await start(f.config.agent_id, f.db.user.id, None)
        row = await get_personal(f.config.agent_id)
        assert row is not None
        owned = await claim(row.config_id)
        assert owned is not None
        await write_auth(owned, AuthMutation("session", {"a": "before", "old": "before"}))
        return owned


async def stored(f) -> dict[tuple[str, str], bytes]:
    async with transaction(f.db.second):
        rows = await f.db.second.fetchall("SELECT category,key_id,ciphertext FROM whatsapp_personal_auth")
    return {(row["category"], row["key_id"]): bytes(row["ciphertext"]) for row in rows}


async def test_child_auth_set_commits_every_category_and_null_delete_before_ack(channel_db):
    # Given a claimed session holding two keys and a child sending one multi-category auth_set.
    f = channel_db
    owner = await claimed(f)
    before = await stored(f)
    script = (
        _PRELUDE
        + """
emit({'type':'auth_set','id':'set','batches':[
 {'category':'session','values':{'a':{'type':'Buffer','data':[1]},'old':None}},
 {'category':'future-category','values':{'b':'x'}}]})
assert verdict('set') is True
emit({'type':'closed','id':'closed','reason':'shutdown'})
"""
    )
    # When the parent acknowledges it.
    child = PersonalChild(owner)
    async with personal_pool(f):
        with anyio.fail_after(10):
            await child.run((sys.executable, "-u", "-c", script))
    # Then both categories are committed together and the null entry is deleted.
    after = await stored(f)
    assert child.process is not None
    assert child.process.returncode == 0
    assert set(after) == {("session", "a"), ("future-category", "b")}
    assert after[("session", "a")] != before[("session", "a")]


async def test_failed_second_category_rolls_back_first_and_never_acks_success(channel_db, tmp_path: Path):
    # Given a database that rejects only the second category of one auth_set.
    f = channel_db
    owner = await claimed(f)
    async with transaction(f.db.first):
        await f.db.first.execute(
            "ALTER TABLE whatsapp_personal_auth ADD CONSTRAINT test_only_reject CHECK (category <> 'poison')"
        )
    before = await stored(f)
    marker = tmp_path / "acked"
    script = (
        _PRELUDE
        + f"""
emit({{'type':'auth_set','id':'set','batches':[
 {{'category':'session','values':{{'a':'after','old':None}}}},
 {{'category':'poison','values':{{'b':'x'}}}}]}})
open({str(marker)!r},'w').write(repr(verdict('set')))
"""
    )
    # When the child waits on the ACK.
    child = PersonalChild(owner)
    async with personal_pool(f):
        with anyio.fail_after(10), pytest.raises(ExceptionGroup) as caught:
            await child.run((sys.executable, "-u", "-c", script))
    # Then the first category is unchanged and no successful result was ever delivered.
    assert caught.group_contains(CheckViolationError)
    assert await stored(f) == before
    assert marker.read_text() != "True"


async def pages_of(f, owner, category: str, limit: int) -> list[list[str]]:
    pages: list[list[str]] = []
    after = None
    while True:
        async with transaction(f.db.second):
            page = await list_auth_ids(owner, category, after, limit)
        pages.append(page)
        if len(page) < limit:
            return pages
        after = page[-1]


async def insert_raw_row(f, config_id, epoch, category: str, key_id: str) -> None:
    await f.db.first.execute(
        "INSERT INTO whatsapp_personal_auth(config_id,auth_epoch,category,key_id,ciphertext) "
        "VALUES(%(config)s,%(epoch)s,%(category)s,%(key)s,%(ciphertext)s)",
        {"config": config_id, "epoch": epoch, "category": category, "key": key_id, "ciphertext": b"not-ciphertext"},
    )


async def test_list_auth_ids_pages_by_key_over_only_the_callers_rows(channel_db):
    # Given listable ids in the caller's category, one id past the cap, and rows that belong to nobody listing.
    f = channel_db
    owner = await claimed(f)
    wanted = ["a_1", "B_1", "_x", "a1", "Z", "n" * AUTH_LIST_ID_MAX_BYTES]
    unlistable = ["m" * (AUTH_LIST_ID_MAX_BYTES + 1), "\u00e9" * (AUTH_LIST_ID_MAX_BYTES // 2 + 1)]
    foreign = uuid4()
    async with transaction(f.db.first):
        await write_auth(owner, AuthMutation("message-secret", dict.fromkeys([*wanted, *unlistable], "secret")))
        await f.db.first.execute(
            "INSERT INTO whatsapp_personal_connections(config_id,agent_id,tenant_id,owner_id,auth_epoch,generation,"
            "attempt_id) VALUES(%(config)s,%(agent)s,%(tenant)s,%(owner)s,%(epoch)s,%(generation)s,%(attempt)s)",
            {
                "config": foreign,
                "agent": uuid4(),
                "tenant": owner.tenant_id,
                "owner": owner.owner_id,
                "epoch": owner.auth_epoch,
                "generation": uuid4(),
                "attempt": uuid4(),
            },
        )
        await insert_raw_row(f, owner.config_id, uuid4(), "message-secret", "other-epoch")
        await insert_raw_row(f, foreign, owner.auth_epoch, "message-secret", "other-config")
        await insert_raw_row(f, owner.config_id, owner.auth_epoch, "message-secret", "undecryptable")
    # When the category is listed in pages of four, in one page of seven, and past its last id.
    expected = sorted([*wanted, "undecryptable"], key=lambda key: key.encode())
    # Then the ids come back in UTF-8 byte order whatever the database collation, nothing is decrypted,
    # and only this config, epoch and category is visible.
    assert await pages_of(f, owner, "message-secret", 4) == [expected[:4], expected[4:]]
    assert await pages_of(f, owner, "message-secret", 7) == [expected, []]
    assert await pages_of(f, owner, "session", 8) == [["a", "old"]]
    async with transaction(f.db.second):
        assert await list_auth_ids(owner, "message-secret", expected[-1], 4) == []
        assert await list_auth_ids(owner, "message-secret", expected[2], 2) == expected[3:5]


@pytest.mark.parametrize("field", ["claim_token", "generation", "auth_epoch"])
async def test_list_auth_ids_is_fenced_exactly_like_a_read(channel_db, field):
    f = channel_db
    owner = await claimed(f)
    stale = replace(owner, **{field: uuid4()})
    async with transaction(f.db.second):
        with pytest.raises(HTTPException) as caught:
            _ = await list_auth_ids(stale, "session", None, 10)
    assert (caught.value.status_code, caught.value.detail) == (409, "auth_store_failed")


async def test_list_auth_ids_holds_no_connection_row_lock_once_a_page_returns(channel_db):
    f = channel_db
    owner = await claimed(f)
    async with personal_pool(f):
        assert await list_auth_ids(owner, "session", None, 1) == ["a"]
    async with transaction(f.db.second):
        locked = await f.db.second.fetchval(
            "SELECT TRUE FROM whatsapp_personal_connections WHERE config_id=%(id)s FOR UPDATE NOWAIT",
            {"id": owner.config_id},
        )
    assert locked is True


async def test_child_auth_list_ids_walks_the_stored_ids_back_to_the_bridge(channel_db, tmp_path: Path):
    # Given a claimed session holding two keys and a child that pages one id at a time.
    f = channel_db
    owner = await claimed(f)
    marker = tmp_path / "pages"
    script = (
        _PRELUDE
        + """
pages=[]
after=None
while True:
 emit({'type':'auth_list_ids','id':'list%d'%len(pages),'category':'session','after':after,'limit':1})
 for line in sys.stdin:
  frame=json.loads(line)
  if frame['type']=='result' and frame['id']=='list%d'%len(pages):
   break
 pages.append(frame['value'])
 if not frame['value']:
  break
 after=frame['value'][-1]
open(MARKER,'w').write(json.dumps(pages))
emit({'type':'closed','id':'closed','reason':'shutdown'})
""".replace("MARKER", repr(str(marker)))
    )
    # When the parent answers each page request.
    child = PersonalChild(owner)
    async with personal_pool(f):
        with anyio.fail_after(10):
            await child.run((sys.executable, "-u", "-c", script))
    # Then the child saw both ids in order and then the empty page.
    assert child.process is not None
    assert child.process.returncode == 0
    assert json.loads(marker.read_text()) == [["a"], ["old"], []]
