"""Restart recovery evidence over real resumed OpenClaw guest rows, read through ``read_turns``.

The sessions are rows copied from lab dumps exactly as described in ``test_openclaw_interrupted_inputs``. In each, the
restarted gateway resumed the interrupted run: a restart-resume input names it in ``provenance.runId`` (2026.12.1; the
2026.11.13 input names no run) and a new run answers that input.
"""

import json
import sqlite3
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from app.services.openclaw_guest_reads import GuestReadError, TurnRead
from app.services.openclaw_interrupted_inputs import Interruption
from app.services.openclaw_recovered_inputs import MAX_RECOVERY_EVENTS, SuccessfulRecovery, read_events
from app.services.openclaw_transcript import MAX_EVENT_BYTES, TranscriptSource, open_transcript
from test_openclaw_interrupted_inputs import (
    COMPLETED,
    K_KILLED,
    KILLED_BEFORE_RESUME_STEP,
    MARKER,
    OTHER_RUN,
    QUEUED_CANCELLED,
    STOPPED_BEFORE_RESUME_STEP,
    Event,
    Session,
    as_attempt,
    edited,
    open_guest,
    read,
    seed,
)

R_STOPPED = Session(
    dump="L1/stop-none/dump-final",
    key="agent:main:hook:maraclaw:5819740d-e6e7-4ea3-ba60-280b021a8d7c",
    window="97bc2abd-f55e-492b-b166-40ffaa661922",
    messages=("93025add-b82e-4f50-9b01-2906228d30fe",),
    entry=(
        '{"sessionId":"97bc2abd-f55e-492b-b166-40ffaa661922","abortedLastRun":false,"activeWriterRu'
        'nId":"9d355be2-cd8c-4dac-bfcc-1f8355fd6164","startedAt":1796269216983,"status":"done","end'
        'edAt":1796269220969,"lastRunId":"9d355be2-cd8c-4dac-bfcc-1f8355fd6164"}'
    ),
    events=(
        Event(
            5,
            (
                '{"type":"message","id":"f350056e-8d30-4a3c-ac16-4f8175913bbb","parentId":"a73bb5ef-19d9-4b'
                '1b-891a-22611b5f7472","timestamp":"2026-12-03T03:38:55.824Z","message":{"role":"user","con'
                'tent":"L1 long turn [[hold:150]] please wait","idempotencyKey":"93025add-b82e-4f50-9b01-29'
                '06228d30fe:user","__openclaw":{"senderIsOwner":true}}}'
            ),
        ),
        Event(
            6,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"7b22396e-4e71-4153-'
                '94dc-7e33ad7494c1","parentId":"f350056e-8d30-4a3c-ac16-4f8175913bbb","timestamp":"2026-12-'
                '03T03:38:55.312Z"}'
            ),
        ),
        Event(
            7,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"bb0b'
                'a1eb-6e5a-43b8-86e2-b68f8c5d0fd3","parentId":"7b22396e-4e71-4153-94dc-7e33ad7494c1","times'
                'tamp":"2026-12-03T03:38:56.445Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"bb0ba1eb-6e5a-43b8-86e2-b68f8c5d0fd3","parentId":"7b22396e-4e71'
                '-4153-94dc-7e33ad7494c1"},"reset":{"type":"custom","id":"bb0ba1eb-6e5a-43b8-86e2-b68f8c5d0'
                'fd3"},"model":{"type":"custom","id":"bb0ba1eb-6e5a-43b8-86e2-b68f8c5d0fd3"},"modelBytes":1'
                '80348,"modelWithoutCheckpointBytes":180348,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            8,
            (
                '{"type":"message","id":"f7f98b65-70a7-4646-b670-f5c543d61cbc","parentId":"bb0ba1eb-6e5a-43'
                'b8-86e2-b68f8c5d0fd3","timestamp":"2026-12-03T03:39:03.885Z","message":{"role":"assistant"'
                ',"content":[],"stopReason":"aborted","errorCode":"OPENCLAW_RESTART_ABORT","__openclaw":{"r'
                'unId":"93025add-b82e-4f50-9b01-2906228d30fe"}}}'
            ),
        ),
        Event(
            9,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":true},"id":"cc2f0'
                '603-18a6-47bb-8a55-33a28d7118c4","parentId":"f7f98b65-70a7-4646-b670-f5c543d61cbc","timest'
                'amp":"2026-12-03T03:40:16.861Z"}'
            ),
        ),
        Event(
            10,
            (
                '{"type":"message","id":"31c890a1-dfd1-4d2c-b23a-a5a2efb25a6f","parentId":"cc2f0603-18a6-47'
                'bb-8a55-33a28d7118c4","timestamp":"2026-12-03T03:40:17.062Z","message":{"role":"user","con'
                'tent":"The Gateway restarted while you were working. Resume your work: check th","idempote'
                'ncyKey":"80714fc9-81d3-495c-a97d-66b476e1dd89","provenance":{"kind":"internal_system","sou'
                'rceTool":"restart","runId":"93025add-b82e-4f50-9b01-2906228d30fe"},"__openclaw":{"senderIs'
                'Owner":false}}}'
            ),
        ),
        Event(
            11,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"6fe08ce9-0119-4327-'
                'b819-c302eeda0c45","parentId":"31c890a1-dfd1-4d2c-b23a-a5a2efb25a6f","timestamp":"2026-12-'
                '03T03:40:16.657Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom_message","customTy'
                'pe":"openclaw.runtime-context","id":"6fe08ce9-0119-4327-b819-c302eeda0c45","parentId":"31c'
                '890a1-dfd1-4d2c-b23a-a5a2efb25a6f"},"reset":{"type":"custom_message","id":"6fe08ce9-0119-4'
                '327-b819-c302eeda0c45"},"model":{"type":"custom_message","id":"6fe08ce9-0119-4327-b819-c30'
                '2eeda0c45"},"modelBytes":5616,"modelWithoutCheckpointBytes":5616,"withoutCustomDataBytes":'
                "5616}"
            ),
        ),
        Event(
            12,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"16d8'
                '6fbe-e1f4-473e-88c1-58149c2083ce","parentId":"6fe08ce9-0119-4327-b819-c302eeda0c45","times'
                'tamp":"2026-12-03T03:40:18.571Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"16d86fbe-e1f4-473e-88c1-58149c2083ce","parentId":"6fe08ce9-0119'
                '-4327-b819-c302eeda0c45"},"reset":{"type":"custom","id":"16d86fbe-e1f4-473e-88c1-58149c208'
                '3ce"},"model":{"type":"custom","id":"16d86fbe-e1f4-473e-88c1-58149c2083ce"},"modelBytes":1'
                '63023,"modelWithoutCheckpointBytes":163023,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            13,
            (
                '{"type":"message","id":"33010f3d-ee3a-4484-988c-fc285c8e6b94","parentId":"16d86fbe-e1f4-47'
                '3e-88c1-58149c2083ce","timestamp":"2026-12-03T03:40:20.079Z","message":{"role":"assistant"'
                ',"content":[{"type":"text","text":"mock-reply #3: [Thu 2026-12-03 03:40 UTC] Note: The pre'
                'vious agent run w"}],"stopReason":"stop","__openclaw":{"runId":"9d355be2-cd8c-4dac-bfcc-1f'
                '8355fd6164"}}}'
            ),
        ),
    ),
)


R_KILLED = Session(
    dump="L1/kill-none/dump-final",
    key="agent:main:hook:maraclaw:188f0f5d-f2c1-43fa-a934-ea91f1e79501",
    window="69ed2c0f-c25d-467d-897e-81166ae473e6",
    messages=("e64495f6-6c72-4d7f-905c-7f75c98c1fc8",),
    entry=(
        '{"sessionId":"69ed2c0f-c25d-467d-897e-81166ae473e6","abortedLastRun":false,"activeWriterRu'
        'nId":"235d94e7-2cff-4c82-9a88-052841bc4394","startedAt":1796269508454,"status":"done","end'
        'edAt":1796269509173,"lastRunId":"235d94e7-2cff-4c82-9a88-052841bc4394"}'
    ),
    events=(
        Event(
            5,
            (
                '{"type":"message","id":"39b6d9f5-e4bc-4898-b655-a660cdfe70e6","parentId":"49d70c6b-24de-42'
                '0b-b139-1dc59aa5f60d","timestamp":"2026-12-03T03:44:13.730Z","message":{"role":"user","con'
                'tent":"L1 long turn [[hold:150]] please wait","idempotencyKey":"e64495f6-6c72-4d7f-905c-7f'
                '75c98c1fc8:user","__openclaw":{"senderIsOwner":true}}}'
            ),
        ),
        Event(
            6,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"e506e5cc-9409-47e5-'
                'afc4-f1dfb61152e8","parentId":"39b6d9f5-e4bc-4898-b655-a660cdfe70e6","timestamp":"2026-12-'
                '03T03:44:13.358Z"}'
            ),
        ),
        Event(
            7,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"0f52'
                'a688-84ac-4592-9ac4-3c157ed26e7b","parentId":"e506e5cc-9409-47e5-afc4-f1dfb61152e8","times'
                'tamp":"2026-12-03T03:44:14.032Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"0f52a688-84ac-4592-9ac4-3c157ed26e7b","parentId":"e506e5cc-9409'
                '-47e5-afc4-f1dfb61152e8"},"reset":{"type":"custom","id":"0f52a688-84ac-4592-9ac4-3c157ed26'
                'e7b"},"model":{"type":"custom","id":"0f52a688-84ac-4592-9ac4-3c157ed26e7b"},"modelBytes":1'
                '80348,"modelWithoutCheckpointBytes":180348,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            8,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":true},"id":"46e47'
                '4e4-6f9c-47a5-b5a1-cddf5edc8dd5","parentId":"0f52a688-84ac-4592-9ac4-3c157ed26e7b","timest'
                'amp":"2026-12-03T03:45:08.425Z"}'
            ),
        ),
        Event(
            9,
            (
                '{"type":"message","id":"d30d751d-4ea9-4754-a9f8-21a390f6b94e","parentId":"46e474e4-6f9c-47'
                'a5-b5a1-cddf5edc8dd5","timestamp":"2026-12-03T03:45:08.462Z","message":{"role":"user","con'
                'tent":"The Gateway restarted while you were working. Resume your work: check th","idempote'
                'ncyKey":"4bdbf9fb-7e13-4733-b20c-b5c28ac83c31","provenance":{"kind":"internal_system","sou'
                'rceTool":"restart","runId":"e64495f6-6c72-4d7f-905c-7f75c98c1fc8"},"__openclaw":{"senderIs'
                'Owner":false}}}'
            ),
        ),
        Event(
            10,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"96f08d41-fdf5-4f55-'
                '8f2e-9813877e3bc2","parentId":"d30d751d-4ea9-4754-a9f8-21a390f6b94e","timestamp":"2026-12-'
                '03T03:45:08.378Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom_message","customTy'
                'pe":"openclaw.runtime-context","id":"96f08d41-fdf5-4f55-8f2e-9813877e3bc2","parentId":"d30'
                'd751d-4ea9-4754-a9f8-21a390f6b94e"},"reset":{"type":"custom_message","id":"96f08d41-fdf5-4'
                'f55-8f2e-9813877e3bc2"},"model":{"type":"custom_message","id":"96f08d41-fdf5-4f55-8f2e-981'
                '3877e3bc2"},"modelBytes":5616,"modelWithoutCheckpointBytes":5616,"withoutCustomDataBytes":'
                "5616}"
            ),
        ),
        Event(
            11,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"9a4d'
                '5bd1-5f33-4d3f-8599-7fd5082f0580","parentId":"96f08d41-fdf5-4f55-8f2e-9813877e3bc2","times'
                'tamp":"2026-12-03T03:45:08.546Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"9a4d5bd1-5f33-4d3f-8599-7fd5082f0580","parentId":"96f08d41-fdf5'
                '-4f55-8f2e-9813877e3bc2"},"reset":{"type":"custom","id":"9a4d5bd1-5f33-4d3f-8599-7fd5082f0'
                '580"},"model":{"type":"custom","id":"9a4d5bd1-5f33-4d3f-8599-7fd5082f0580"},"modelBytes":1'
                '63023,"modelWithoutCheckpointBytes":163023,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            12,
            (
                '{"type":"message","id":"45733257-6e5f-4869-a25b-9d4e8685f119","parentId":"9a4d5bd1-5f33-4d'
                '3f-8599-7fd5082f0580","timestamp":"2026-12-03T03:45:09.001Z","message":{"role":"assistant"'
                ',"content":[{"type":"text","text":"mock-reply #7: [Thu 2026-12-03 03:45 UTC] Note: The pre'
                'vious agent run w"}],"stopReason":"stop","__openclaw":{"runId":"235d94e7-2cff-4c82-9a88-05'
                '2841bc4394"}}}'
            ),
        ),
    ),
)


R_TOOL_KILLED = Session(
    dump="L1/exec-kill-none/dump-final",
    key="agent:main:hook:maraclaw:970d9e71-71e0-44ad-b5db-3a4c7a5bb026",
    window="db67d317-f214-4175-a7d8-2c6ea046133e",
    messages=("4efbf29c-8488-4aee-9e32-13eefd041bbc",),
    entry=(
        '{"sessionId":"db67d317-f214-4175-a7d8-2c6ea046133e","abortedLastRun":false,"activeWriterRu'
        'nId":"0b58d510-388f-4160-a12e-754cfd49bf46","startedAt":1796274139873,"status":"done","end'
        'edAt":1796274145163,"lastRunId":"0b58d510-388f-4160-a12e-754cfd49bf46"}'
    ),
    events=(
        Event(
            5,
            (
                '{"type":"message","id":"ae41e205-bce7-4c20-bc21-852b77c91c46","parentId":"1c701a07-976e-40'
                '49-a604-05fab07eebe9","timestamp":"2026-12-03T05:00:17.027Z","message":{"role":"user","con'
                'tent":"L1 exec turn [[exec:sleep 120]] please run it","idempotencyKey":"4efbf29c-8488-4aee'
                '-9e32-13eefd041bbc:user","__openclaw":{"senderIsOwner":true}}}'
            ),
        ),
        Event(
            6,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"9404a8ed-e51a-4219-'
                'b155-5584bde90145","parentId":"ae41e205-bce7-4c20-bc21-852b77c91c46","timestamp":"2026-12-'
                '03T05:00:15.823Z"}'
            ),
        ),
        Event(
            7,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"da1d'
                '5dbb-7594-403d-b734-a9c638c7bf11","parentId":"9404a8ed-e51a-4219-b155-5584bde90145","times'
                'tamp":"2026-12-03T05:00:19.114Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"da1d5dbb-7594-403d-b734-a9c638c7bf11","parentId":"9404a8ed-e51a'
                '-4219-b155-5584bde90145"},"reset":{"type":"custom","id":"da1d5dbb-7594-403d-b734-a9c638c7b'
                'f11"},"model":{"type":"custom","id":"da1d5dbb-7594-403d-b734-a9c638c7bf11"},"modelBytes":1'
                '80349,"modelWithoutCheckpointBytes":180349,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            8,
            (
                '{"type":"message","id":"17265385-32c9-4b17-8ada-360992dcef9c","parentId":"da1d5dbb-7594-40'
                '3d-b734-a9c638c7bf11","timestamp":"2026-12-03T05:00:20.612Z","message":{"role":"assistant"'
                ',"content":[{"type":"toolCall","name":"exec"}],"stopReason":"toolUse","__openclaw":{"runId'
                '":"4efbf29c-8488-4aee-9e32-13eefd041bbc"}}}'
            ),
        ),
        Event(
            9,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":true},"id":"232e4'
                'fcf-4589-45e6-ad2e-8f52d4ff3648","parentId":"17265385-32c9-4b17-8ada-360992dcef9c","timest'
                'amp":"2026-12-03T05:02:19.681Z"}'
            ),
        ),
        Event(
            10,
            (
                '{"type":"message","id":"be807979-7694-4f36-9a0e-23f8a4895f8d","parentId":"232e4fcf-4589-45'
                'e6-ad2e-8f52d4ff3648","timestamp":"2026-12-03T05:02:19.893Z","message":{"role":"user","con'
                'tent":"The Gateway restarted while you were working. Resume your work: check th","idempote'
                'ncyKey":"906c7267-9f17-4c5a-84b7-7856db00f790","provenance":{"kind":"internal_system","sou'
                'rceTool":"restart","runId":"4efbf29c-8488-4aee-9e32-13eefd041bbc"},"__openclaw":{"senderIs'
                'Owner":false}}}'
            ),
        ),
        Event(
            11,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"17b4ddfa-7287-4431-'
                '93a5-ba529135d5b7","parentId":"be807979-7694-4f36-9a0e-23f8a4895f8d","timestamp":"2026-12-'
                '03T05:02:19.543Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom_message","customTy'
                'pe":"openclaw.runtime-context","id":"17b4ddfa-7287-4431-93a5-ba529135d5b7","parentId":"be8'
                '07979-7694-4f36-9a0e-23f8a4895f8d"},"reset":{"type":"custom_message","id":"17b4ddfa-7287-4'
                '431-93a5-ba529135d5b7"},"model":{"type":"custom_message","id":"17b4ddfa-7287-4431-93a5-ba5'
                '29135d5b7"},"modelBytes":5616,"modelWithoutCheckpointBytes":5616,"withoutCustomDataBytes":'
                "5616}"
            ),
        ),
        Event(
            12,
            (
                '{"type":"custom","customType":"openclaw.cache-ttl","data":{},"id":"317f934f-838e-4a11-980e'
                '-204fd18699bf","parentId":"17b4ddfa-7287-4431-93a5-ba529135d5b7","timestamp":"2026-12-03T0'
                '5:02:21.191Z"}'
            ),
        ),
        Event(
            13,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"d464'
                'f83a-56eb-4750-9f57-00ba318e929b","parentId":"317f934f-838e-4a11-980e-204fd18699bf","times'
                'tamp":"2026-12-03T05:02:21.762Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"d464f83a-56eb-4750-9f57-00ba318e929b","parentId":"317f934f-838e'
                '-4a11-980e-204fd18699bf"},"reset":{"type":"custom","id":"d464f83a-56eb-4750-9f57-00ba318e9'
                '29b"},"model":{"type":"custom","id":"d464f83a-56eb-4750-9f57-00ba318e929b"},"modelBytes":1'
                '63024,"modelWithoutCheckpointBytes":163024,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            14,
            (
                '{"type":"message","id":"e68072e0-e059-4343-93fc-30c3a8135c6e","parentId":"d464f83a-56eb-47'
                '50-9f57-00ba318e929b","timestamp":"2026-12-03T05:02:24.176Z","message":{"role":"assistant"'
                ',"content":[{"type":"text","text":"mock-reply #34: [Thu 2026-12-03 05:02 UTC] Note: The pr'
                'evious agent run "}],"stopReason":"stop","__openclaw":{"runId":"0b58d510-388f-4160-a12e-75'
                '4cfd49bf46"}}}'
            ),
        ),
    ),
)


R_CRASHED = Session(
    dump="L1b-A/control-12.1-crash-in-container/dump-final",
    key="agent:main:hook:maraclaw:25ec020b-a9ad-4417-a5d8-2e74fed8eb6d",
    window="e000a0e2-770d-4fb6-9ff1-53d4649bd182",
    messages=("4791f341-cf2c-4c46-beef-7f3a6bbe5c7f",),
    entry=(
        '{"sessionId":"e000a0e2-770d-4fb6-9ff1-53d4649bd182","abortedLastRun":false,"activeWriterRu'
        'nId":"20ccad4b-9ffe-40ef-9fdf-214695698508","startedAt":1796277910742,"status":"done","end'
        'edAt":1796277911431,"lastRunId":"20ccad4b-9ffe-40ef-9fdf-214695698508"}'
    ),
    events=(
        Event(
            5,
            (
                '{"type":"message","id":"b24983ab-5689-4751-9483-717e3db9b9ec","parentId":"186d6fb9-e919-45'
                'f6-b5ff-6919cb7f365c","timestamp":"2026-12-03T06:04:34.613Z","message":{"role":"user","con'
                'tent":"L1b long turn [[hold:150]] please wait","idempotencyKey":"4791f341-cf2c-4c46-beef-7'
                'f3a6bbe5c7f:user","__openclaw":{"senderIsOwner":true}}}'
            ),
        ),
        Event(
            6,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"4e2862a6-ce1d-4237-'
                '82af-9d47745581be","parentId":"b24983ab-5689-4751-9483-717e3db9b9ec","timestamp":"2026-12-'
                '03T06:04:34.218Z"}'
            ),
        ),
        Event(
            7,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"8d6f'
                '2f9d-ff42-44ec-8d91-3d772b9fd0f2","parentId":"4e2862a6-ce1d-4237-82af-9d47745581be","times'
                'tamp":"2026-12-03T06:04:34.942Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"8d6f2f9d-ff42-44ec-8d91-3d772b9fd0f2","parentId":"4e2862a6-ce1d'
                '-4237-82af-9d47745581be"},"reset":{"type":"custom","id":"8d6f2f9d-ff42-44ec-8d91-3d772b9fd'
                '0f2"},"model":{"type":"custom","id":"8d6f2f9d-ff42-44ec-8d91-3d772b9fd0f2"},"modelBytes":1'
                '80345,"modelWithoutCheckpointBytes":180345,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            8,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":true},"id":"538ec'
                '619-f8df-4556-b072-215544d71b44","parentId":"8d6f2f9d-ff42-44ec-8d91-3d772b9fd0f2","timest'
                'amp":"2026-12-03T06:05:10.713Z"}'
            ),
        ),
        Event(
            9,
            (
                '{"type":"message","id":"7f761623-36af-4c5b-a53c-d315e1d91bc1","parentId":"538ec619-f8df-45'
                '56-b072-215544d71b44","timestamp":"2026-12-03T06:05:10.748Z","message":{"role":"user","con'
                'tent":"The Gateway restarted while you were working. Resume your work: check th","idempote'
                'ncyKey":"237ddc4e-2ac6-4717-945b-4fa68004602a","provenance":{"kind":"internal_system","sou'
                'rceTool":"restart","runId":"4791f341-cf2c-4c46-beef-7f3a6bbe5c7f"},"__openclaw":{"senderIs'
                'Owner":false}}}'
            ),
        ),
        Event(
            10,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"ea4b3ae4-b207-489a-'
                'b786-37e48f6542bf","parentId":"7f761623-36af-4c5b-a53c-d315e1d91bc1","timestamp":"2026-12-'
                '03T06:05:10.662Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom_message","customTy'
                'pe":"openclaw.runtime-context","id":"ea4b3ae4-b207-489a-b786-37e48f6542bf","parentId":"7f7'
                '61623-36af-4c5b-a53c-d315e1d91bc1"},"reset":{"type":"custom_message","id":"ea4b3ae4-b207-4'
                '89a-b786-37e48f6542bf"},"model":{"type":"custom_message","id":"ea4b3ae4-b207-489a-b786-37e'
                '48f6542bf"},"modelBytes":5616,"modelWithoutCheckpointBytes":5616,"withoutCustomDataBytes":'
                "5616}"
            ),
        ),
        Event(
            11,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"2cf5'
                '7907-8dcd-49a3-acc6-6875e5c93d7c","parentId":"ea4b3ae4-b207-489a-b786-37e48f6542bf","times'
                'tamp":"2026-12-03T06:05:10.855Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"2cf57907-8dcd-49a3-acc6-6875e5c93d7c","parentId":"ea4b3ae4-b207'
                '-489a-b786-37e48f6542bf"},"reset":{"type":"custom","id":"2cf57907-8dcd-49a3-acc6-6875e5c93'
                'd7c"},"model":{"type":"custom","id":"2cf57907-8dcd-49a3-acc6-6875e5c93d7c"},"modelBytes":1'
                '63020,"modelWithoutCheckpointBytes":163020,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            12,
            (
                '{"type":"message","id":"6d7fa35d-6bcf-48b0-9131-dcb3c4ebbbc5","parentId":"2cf57907-8dcd-49'
                'a3-acc6-6875e5c93d7c","timestamp":"2026-12-03T06:05:11.303Z","message":{"role":"assistant"'
                ',"content":[{"type":"text","text":"mock-reply #7: [Thu 2026-12-03 06:05 UTC] Note: The pre'
                'vious agent run w"}],"stopReason":"stop","__openclaw":{"runId":"20ccad4b-9ffe-40ef-9fdf-21'
                '4695698508"}}}'
            ),
        ),
    ),
)


R_IN_PROCESS = Session(
    dump="L1b-B/rpc-force-12.1/dump-final",
    key="agent:main:hook:maraclaw:69a0b256-ae4b-4444-9dfa-21bce99d4b85",
    window="6de528cb-48dc-4fdc-a1fa-5d1af21be0f4",
    messages=("4b893208-ec9e-4d86-a2a3-36c38bc1d1dc",),
    entry=(
        '{"sessionId":"6de528cb-48dc-4fdc-a1fa-5d1af21be0f4","abortedLastRun":false,"activeWriterRu'
        'nId":"837c1a22-0daf-4679-870a-0fe5be0bbc9e","startedAt":1796280306516,"status":"done","end'
        'edAt":1796280307030,"lastRunId":"837c1a22-0daf-4679-870a-0fe5be0bbc9e"}'
    ),
    events=(
        Event(
            5,
            (
                '{"type":"message","id":"4aa28db6-b95e-4c3e-9d4d-feb401577af5","parentId":"ed614b0d-6612-4b'
                'af-a70d-35d0d228695d","timestamp":"2026-12-03T06:44:43.397Z","message":{"role":"user","con'
                'tent":"L1b long turn [[hold:150]] please wait","idempotencyKey":"4b893208-ec9e-4d86-a2a3-3'
                '6c38bc1d1dc:user","__openclaw":{"senderIsOwner":true}}}'
            ),
        ),
        Event(
            6,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"537f6a00-c604-42a0-'
                'b6b8-c2bf103bf474","parentId":"4aa28db6-b95e-4c3e-9d4d-feb401577af5","timestamp":"2026-12-'
                '03T06:44:43.262Z"}'
            ),
        ),
        Event(
            7,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"2afd'
                '7a54-b164-46c0-9e85-c7c3b2848336","parentId":"537f6a00-c604-42a0-b6b8-c2bf103bf474","times'
                'tamp":"2026-12-03T06:44:43.522Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"2afd7a54-b164-46c0-9e85-c7c3b2848336","parentId":"537f6a00-c604'
                '-42a0-b6b8-c2bf103bf474"},"reset":{"type":"custom","id":"2afd7a54-b164-46c0-9e85-c7c3b2848'
                '336"},"model":{"type":"custom","id":"2afd7a54-b164-46c0-9e85-c7c3b2848336"},"modelBytes":1'
                '80345,"modelWithoutCheckpointBytes":180345,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            8,
            (
                '{"type":"message","id":"ed49f463-5889-4490-82ef-9685b026c0b0","parentId":"2afd7a54-b164-46'
                'c0-9e85-c7c3b2848336","timestamp":"2026-12-03T06:44:52.297Z","message":{"role":"assistant"'
                ',"content":[],"stopReason":"aborted","errorCode":"OPENCLAW_RESTART_ABORT","__openclaw":{"r'
                'unId":"4b893208-ec9e-4d86-a2a3-36c38bc1d1dc"}}}'
            ),
        ),
        Event(
            9,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":true},"id":"5d111'
                '7f2-37d7-4c31-9397-3140f9ff360c","parentId":"ed49f463-5889-4490-82ef-9685b026c0b0","timest'
                'amp":"2026-12-03T06:45:06.495Z"}'
            ),
        ),
        Event(
            10,
            (
                '{"type":"message","id":"cad4549d-91a9-4f9d-8692-96c727299acf","parentId":"5d1117f2-37d7-4c'
                '31-9397-3140f9ff360c","timestamp":"2026-12-03T06:45:06.520Z","message":{"role":"user","con'
                'tent":"The Gateway restarted while you were working. Resume your work: check th","idempote'
                'ncyKey":"ba93a01f-835d-4dd3-a8d7-e8f10d22c1c2","provenance":{"kind":"internal_system","sou'
                'rceTool":"restart","runId":"4b893208-ec9e-4d86-a2a3-36c38bc1d1dc"},"__openclaw":{"senderIs'
                'Owner":false}}}'
            ),
        ),
        Event(
            11,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"96072705-15dc-4a65-'
                '9c58-4488d81b32e7","parentId":"cad4549d-91a9-4f9d-8692-96c727299acf","timestamp":"2026-12-'
                '03T06:45:06.470Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom_message","customTy'
                'pe":"openclaw.runtime-context","id":"96072705-15dc-4a65-9c58-4488d81b32e7","parentId":"cad'
                '4549d-91a9-4f9d-8692-96c727299acf"},"reset":{"type":"custom_message","id":"96072705-15dc-4'
                'a65-9c58-4488d81b32e7"},"model":{"type":"custom_message","id":"96072705-15dc-4a65-9c58-448'
                '8d81b32e7"},"modelBytes":5616,"modelWithoutCheckpointBytes":5616,"withoutCustomDataBytes":'
                "5616}"
            ),
        ),
        Event(
            12,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"237f'
                '8b1d-7887-4686-b529-a6b527ec3bfb","parentId":"96072705-15dc-4a65-9c58-4488d81b32e7","times'
                'tamp":"2026-12-03T06:45:06.630Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"237f8b1d-7887-4686-b529-a6b527ec3bfb","parentId":"96072705-15dc'
                '-4a65-9c58-4488d81b32e7"},"reset":{"type":"custom","id":"237f8b1d-7887-4686-b529-a6b527ec3'
                'bfb"},"model":{"type":"custom","id":"237f8b1d-7887-4686-b529-a6b527ec3bfb"},"modelBytes":1'
                '63020,"modelWithoutCheckpointBytes":163020,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            13,
            (
                '{"type":"message","id":"6d3c900a-5fe5-40e4-9d92-8eea7b85d278","parentId":"237f8b1d-7887-46'
                '86-b529-a6b527ec3bfb","timestamp":"2026-12-03T06:45:06.893Z","message":{"role":"assistant"'
                ',"content":[{"type":"text","text":"mock-reply #27: [Thu 2026-12-03 06:45 UTC] Note: The pr'
                'evious agent run "}],"stopReason":"stop","__openclaw":{"runId":"837c1a22-0daf-4679-870a-0f'
                'e5be0bbc9e"}}}'
            ),
        ),
    ),
)


R_2026_11_13 = Session(
    dump="L1b-C/graceful-stop-11.13/dump-final",
    key="agent:main:hook:maraclaw:bdd1a824-dc72-4309-a36b-fdfd48bf711b",
    window="4479401e-72dd-44f7-b9f6-6cea9659bd24",
    messages=("3673af34-a2b1-4afc-b7fd-20d89f828f98",),
    entry=(
        '{"sessionId":"4479401e-72dd-44f7-b9f6-6cea9659bd24","abortedLastRun":false,"activeWriterRu'
        'nId":"1e028bef-ca7f-40db-a328-643dfd4381e9","startedAt":1796278607574,"status":"done","end'
        'edAt":1796278608206,"lastRunId":"1e028bef-ca7f-40db-a328-643dfd4381e9"}'
    ),
    events=(
        Event(
            5,
            (
                '{"type":"message","id":"262d7d80-61b5-46bf-8a40-949ee8c03c9c","parentId":"78977dc0-4282-46'
                '17-bb57-6a801120d1ee","timestamp":"2026-12-03T06:16:19.005Z","message":{"role":"user","con'
                'tent":"L1b long turn [[hold:150]] please wait","idempotencyKey":"3673af34-a2b1-4afc-b7fd-2'
                '0d89f828f98:user","__openclaw":{"senderIsOwner":true}}}'
            ),
        ),
        Event(
            6,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"62da6800-2695-4ab8-'
                'a15f-4418360d5182","parentId":"262d7d80-61b5-46bf-8a40-949ee8c03c9c","timestamp":"2026-12-'
                '03T06:16:18.764Z"}'
            ),
        ),
        Event(
            7,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"fa96'
                '7ae0-f3ce-416c-889f-6c2665a97e68","parentId":"62da6800-2695-4ab8-a15f-4418360d5182","times'
                'tamp":"2026-12-03T06:16:19.081Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"fa967ae0-f3ce-416c-889f-6c2665a97e68","parentId":"62da6800-2695'
                '-4ab8-a15f-4418360d5182"},"reset":{"type":"custom","id":"fa967ae0-f3ce-416c-889f-6c2665a97'
                'e68"},"model":{"type":"custom","id":"fa967ae0-f3ce-416c-889f-6c2665a97e68"},"modelBytes":2'
                '01855,"modelWithoutCheckpointBytes":201855,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            8,
            (
                '{"type":"message","id":"fc7cb701-ffe0-4f67-866f-f19c16158545","parentId":"fa967ae0-f3ce-41'
                '6c-889f-6c2665a97e68","timestamp":"2026-12-03T06:16:25.450Z","message":{"role":"assistant"'
                ',"content":[],"stopReason":"aborted","errorCode":"OPENCLAW_RESTART_ABORT","__openclaw":{"r'
                'unId":"3673af34-a2b1-4afc-b7fd-20d89f828f98"}}}'
            ),
        ),
        Event(
            9,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":true},"id":"74d26'
                'bc7-9da4-44d6-bbda-74dd55ad7965","parentId":"fc7cb701-ffe0-4f67-866f-f19c16158545","timest'
                'amp":"2026-12-03T06:16:47.541Z"}'
            ),
        ),
        Event(
            10,
            (
                '{"type":"message","id":"b65ec099-adb4-4afe-8eff-846252df7745","parentId":"74d26bc7-9da4-44'
                'd6-bbda-74dd55ad7965","timestamp":"2026-12-03T06:16:47.583Z","message":{"role":"user","con'
                'tent":"The Gateway restarted while you were working. Resume your work: check th","idempote'
                'ncyKey":"7ae740ed-04a1-468d-a635-582276f4ea43","provenance":{"kind":"internal_system","sou'
                'rceTool":"restart"},"__openclaw":{"senderIsOwner":false}}}'
            ),
        ),
        Event(
            11,
            (
                '{"type":"custom_message","customType":"openclaw.runtime-context","id":"a0906feb-2c93-458c-'
                'a2d9-14c852581d69","parentId":"b65ec099-adb4-4afe-8eff-846252df7745","timestamp":"2026-12-'
                '03T06:16:47.458Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom_message","customTy'
                'pe":"openclaw.runtime-context","id":"a0906feb-2c93-458c-a2d9-14c852581d69","parentId":"b65'
                'ec099-adb4-4afe-8eff-846252df7745"},"reset":{"type":"custom_message","id":"a0906feb-2c93-4'
                '58c-a2d9-14c852581d69"},"model":{"type":"custom_message","id":"a0906feb-2c93-458c-a2d9-14c'
                '852581d69"},"modelBytes":4959,"modelWithoutCheckpointBytes":4959,"withoutCustomDataBytes":'
                "4959}"
            ),
        ),
        Event(
            12,
            (
                '{"type":"custom","customType":"openclaw.system-prompt","data":{"restart":false},"id":"165c'
                '3131-4a36-4f4a-a386-f2227fb1f1cc","parentId":"a0906feb-2c93-458c-a2d9-14c852581d69","times'
                'tamp":"2026-12-03T06:16:47.774Z"}'
            ),
            navigation=(
                '{"version":1,"report":{"kind":"canonical"},"navigation":{"type":"custom","customType":"ope'
                'nclaw.system-prompt","id":"165c3131-4a36-4f4a-a386-f2227fb1f1cc","parentId":"a0906feb-2c93'
                '-458c-a2d9-14c852581d69"},"reset":{"type":"custom","id":"165c3131-4a36-4f4a-a386-f2227fb1f'
                '1cc"},"model":{"type":"custom","id":"165c3131-4a36-4f4a-a386-f2227fb1f1cc"},"modelBytes":1'
                '84768,"modelWithoutCheckpointBytes":184768,"withoutCustomDataBytes":188}'
            ),
        ),
        Event(
            13,
            (
                '{"type":"message","id":"e66816a9-69d8-4f35-ba46-c00ec409d5ac","parentId":"165c3131-4a36-4f'
                '4a-a386-f2227fb1f1cc","timestamp":"2026-12-03T06:16:48.097Z","message":{"role":"assistant"'
                ',"content":[{"type":"text","text":"mock-reply #14: [Thu 2026-12-03 06:16 UTC] Note: The pr'
                'evious agent run "}],"stopReason":"stop","__openclaw":{"runId":"1e028bef-ca7f-40db-a328-64'
                '3dfd4381e9"}}}'
            ),
        ),
    ),
)


@pytest.mark.parametrize(
    ("session", "run", "event"),
    [
        pytest.param(
            R_STOPPED, "9d355be2-cd8c-4dac-bfcc-1f8355fd6164", "33010f3d-ee3a-4484-988c-fc285c8e6b94", id="stopped"
        ),
        pytest.param(
            R_KILLED, "235d94e7-2cff-4c82-9a88-052841bc4394", "45733257-6e5f-4869-a25b-9d4e8685f119", id="killed"
        ),
        pytest.param(
            R_TOOL_KILLED,
            "0b58d510-388f-4160-a12e-754cfd49bf46",
            "e68072e0-e059-4343-93fc-30c3a8135c6e",
            id="killed-in-a-tool-call",
        ),
        pytest.param(
            R_CRASHED, "20ccad4b-9ffe-40ef-9fdf-214695698508", "6d7fa35d-6bcf-48b0-9131-dcb3c4ebbbc5", id="crashed"
        ),
        pytest.param(
            R_IN_PROCESS,
            "837c1a22-0daf-4679-870a-0fe5be0bbc9e",
            "6d3c900a-5fe5-40e4-9d92-8eea7b85d278",
            id="in-process-restart",
        ),
    ],
)
def test_real_resumed_runs_read_as_their_lab_verdict(tmp_path: Path, session: Session, run: str, event: str) -> None:
    db = open_guest(tmp_path)
    try:
        seed(db, session)
        assert (tmp_path / "agents/main/agent/openclaw-agent.sqlite-wal").stat().st_size > 0
        assert read(tmp_path, session.turn()) == TurnRead(
            SuccessfulRecovery(session.message, session.key, run, event), None
        )
    finally:
        db.close()


@pytest.mark.parametrize("attempt", [2, 3])
def test_the_resume_of_a_retried_attempt_is_a_recovery_of_its_message(tmp_path: Path, attempt: int) -> None:
    db = open_guest(tmp_path)
    try:
        seed(db, as_attempt(R_STOPPED, 0, attempt))
        assert read(tmp_path, R_STOPPED.turn()) == TurnRead(
            SuccessfulRecovery(
                R_STOPPED.message,
                R_STOPPED.key,
                "9d355be2-cd8c-4dac-bfcc-1f8355fd6164",
                "33010f3d-ee3a-4484-988c-fc285c8e6b94",
            ),
            None,
        )
    finally:
        db.close()


def test_a_2026_11_13_resume_names_no_run_and_is_not_settled(tmp_path: Path) -> None:
    db = open_guest(tmp_path)
    try:
        seed(db, R_2026_11_13)
        assert read(tmp_path, R_2026_11_13.turn()) == TurnRead(None, None)
    finally:
        db.close()


FINAL = R_STOPPED.event(13)
# The tool-use step of another run, as in session L1/exec-kill-none: a reply that does not end that run's turn.
FOREIGN_REPLY = {"role": "assistant", "stopReason": "toolUse", "__openclaw": {"runId": OTHER_RUN}}


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda s: s.with_entry(status="running"), id="not-done"),
        pytest.param(lambda s: s.with_entry(abortedLastRun=True), id="aborted"),
        pytest.param(lambda s: s.with_entry(lastRunId=s.messages[0]), id="interrupted-run-is-last"),
        pytest.param(lambda s: s.with_entry(lifecycleRunId=json.loads(s.entry)["lastRunId"]), id="run-in-flight"),
        pytest.param(lambda s: s.with_entry(resumeAfterRestart=MARKER), id="resume-pending"),
        pytest.param(lambda s: s.with_entry(mainRestartRecovery=MARKER), id="main-recovery-pending"),
        pytest.param(lambda s: s.with_event(13, "message", "__openclaw", "aborted", value=True), id="reply-aborted"),
        pytest.param(lambda s: s.with_event(13, "message", "__openclaw", "error", value="boom"), id="reply-error"),
        pytest.param(lambda s: s.with_event(13, "message", "__openclaw", "yielded", value=True), id="reply-yielded"),
        pytest.param(
            lambda s: s.with_event(13, "message", "__openclaw", "continuationPending", value=True), id="reply-continues"
        ),
        pytest.param(lambda s: s.with_event(13, "message", "stopReason", value="toolUse"), id="reply-not-final"),
        pytest.param(
            lambda s: s.plus(replace(FINAL, seq=14, text=FINAL.text.replace(FINAL.id, "second-reply"))),
            id="two-replies",
        ),
        pytest.param(
            lambda s: s.with_event(10, "message", "provenance", "runId", value=OTHER_RUN), id="resumes-another-run"
        ),
        pytest.param(lambda s: as_attempt(s, 0, 4), id="resumes-an-unknown-attempt"),
        pytest.param(
            lambda s: s.with_event(10, "message", "provenance", "sourceTool", value="sessions_send"), id="not-a-restart"
        ),
        pytest.param(
            lambda s: s.with_event(10, "message", "provenance", "kind", value="inter_session"), id="not-internal"
        ),
        pytest.param(lambda s: s.with_event(10, "message", "provenance", value=None), id="no-provenance"),
        pytest.param(lambda s: s.with_event(11, "parentId", value="missing-event"), id="chain-broken"),
        pytest.param(lambda s: s.with_event(13, "parentId", value=s.event(5).id), id="answers-the-original-input"),
        pytest.param(
            lambda s: s.with_event(11, "type", value="message").with_event(11, "message", value=FOREIGN_REPLY),
            id="chain-through-another-run",
        ),
        pytest.param(lambda s: s.plus(replace(s.event(11), seq=14)), id="duplicate-event-id"),
        pytest.param(lambda s: s.plus(Event(14, "not json")), id="unreadable-later-event"),
        pytest.param(
            lambda s: s.with_event(13, "message", "content", value=[{"type": "text", "text": "x" * MAX_EVENT_BYTES}]),
            id="oversize-reply",
        ),
    ],
)
def test_a_resume_without_every_part_of_its_final_shape_is_not_settled(
    tmp_path: Path, change: Callable[[Session], Session]
) -> None:
    db = open_guest(tmp_path)
    try:
        seed(db, change(R_STOPPED))
        assert read(tmp_path, R_STOPPED.turn()) == TurnRead(None, None)
    finally:
        db.close()


def test_the_reply_marked_run_terminal_is_the_final_one(tmp_path: Path) -> None:
    reply = edited(FINAL.text.replace(FINAL.id, "terminal-reply"), "parentId", value=FINAL.id)
    terminal = replace(FINAL, seq=14, text=edited(reply, "message", "__openclaw", "runTerminal", value=True))
    db = open_guest(tmp_path)
    try:
        seed(db, R_STOPPED.plus(terminal))
        run = json.loads(R_STOPPED.entry)["lastRunId"]
        assert read(tmp_path, R_STOPPED.turn()) == TurnRead(
            SuccessfulRecovery(R_STOPPED.message, R_STOPPED.key, run, "terminal-reply"), None
        )
    finally:
        db.close()


def test_a_model_fallback_notice_after_the_reply_does_not_hide_the_recovery(tmp_path: Path) -> None:
    notice = edited(FINAL.text.replace(FINAL.id, "fallback-notice"), "parentId", value=FINAL.id)
    notice = edited(notice, "message", "openclawDeliveryMirror", value={"kind": "model-fallback"})
    db = open_guest(tmp_path)
    try:
        seed(db, R_STOPPED.plus(replace(FINAL, seq=14, text=notice)))
        run = json.loads(R_STOPPED.entry)["lastRunId"]
        assert read(tmp_path, R_STOPPED.turn()) == TurnRead(
            SuccessfulRecovery(R_STOPPED.message, R_STOPPED.key, run, FINAL.id), None
        )
    finally:
        db.close()


def test_an_event_without_a_number_does_not_hide_the_recovery(tmp_path: Path) -> None:
    """OpenClaw's own table takes numbers only, but a guest can make another one."""
    with closing(open_guest(tmp_path)) as db:
        seed(db, R_STOPPED)
        _ = db.executescript(
            "ALTER TABLE transcript_events RENAME TO of_openclaw; "
            "CREATE TABLE transcript_events AS SELECT * FROM of_openclaw; "
            "INSERT INTO transcript_events (session_id, seq) SELECT session_id, 'x' FROM of_openclaw LIMIT 1"
        )

        assert read(tmp_path, R_STOPPED.turn()).recovery is not None


def test_little_is_kept_of_an_event_whatever_the_guest_put_in_it(tmp_path: Path) -> None:
    """A thousand of them are kept at once, and one can have two megabytes in any field."""
    much: list[object] = [[]] * 10_000
    changed = (
        R_STOPPED.with_event(13, "message", "__openclaw", "error", value=much)
        .with_event(13, "message", "openclawDeliveryMirror", value={"kind": much})
        .with_event(11, "parentId", value="x" * 10_000)
    )
    with closing(open_guest(tmp_path)) as db:
        seed(db, changed)
        with open_transcript(tmp_path) as source, source.connect() as reader:
            events = read_events(reader, R_STOPPED.window)

    kept = {event.id for event in events if event is not None}
    assert R_STOPPED.event(13).id in kept
    assert R_STOPPED.event(11).id not in kept
    assert len(repr(events)) < 10_000


def test_a_reply_older_than_the_read_window_is_not_settled(tmp_path: Path) -> None:
    later = (
        Event(seq, json.dumps({"type": "custom", "customType": "openclaw.cache-ttl", "id": f"later-{seq}"}))
        for seq in range(14, 14 + MAX_RECOVERY_EVENTS)
    )
    db = open_guest(tmp_path)
    try:
        seed(db, R_STOPPED.plus(*later))
        assert read(tmp_path, R_STOPPED.turn()) == TurnRead(None, None)
    finally:
        db.close()


@pytest.fixture
def event_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The statements that list the events of a session, one for each time that they are read."""
    seen: list[str] = []
    connect = TranscriptSource.connect

    def note(statement: str) -> None:
        if "seq FROM transcript_events" in statement:
            seen.append(statement)

    @contextmanager
    def traced(source: TranscriptSource) -> Generator[sqlite3.Connection]:
        with connect(source) as db:
            db.set_trace_callback(note)
            yield db

    monkeypatch.setattr(TranscriptSource, "connect", traced)
    return seen


@pytest.mark.parametrize(
    ("session", "index", "expected", "queries"),
    [
        pytest.param(KILLED_BEFORE_RESUME_STEP, 0, TurnRead(None, None), 0, id="run-in-flight"),
        pytest.param(STOPPED_BEFORE_RESUME_STEP, 0, TurnRead(None, None), 0, id="resume-pending"),
        pytest.param(R_STOPPED.with_entry(status="running"), 0, TurnRead(None, None), 0, id="running"),
        pytest.param(QUEUED_CANCELLED, 1, TurnRead(None, Interruption.BEFORE_START), 0, id="queued-input-cancelled"),
        pytest.param(K_KILLED, 0, TurnRead(None, Interruption.WHILE_RUNNING), 1, id="killed"),
        pytest.param(
            R_STOPPED,
            0,
            TurnRead(
                SuccessfulRecovery(
                    R_STOPPED.message,
                    R_STOPPED.key,
                    "9d355be2-cd8c-4dac-bfcc-1f8355fd6164",
                    "33010f3d-ee3a-4484-988c-fc285c8e6b94",
                ),
                None,
            ),
            1,
            id="resumed",
        ),
        pytest.param(COMPLETED, 0, TurnRead(None, None), 1, id="completed"),
    ],
)
def test_events_are_read_only_when_the_entry_allows_an_answer(
    tmp_path: Path, event_reads: list[str], session: Session, index: int, expected: TurnRead, queries: int
) -> None:
    with closing(open_guest(tmp_path)) as db:
        seed(db, session)
        assert read(tmp_path, session.turn(index)) == expected
    assert len(event_reads) == queries


def test_entry_and_events_come_from_one_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    connect = TranscriptSource.connect
    with closing(open_guest(tmp_path)) as writer:
        seed(writer, R_STOPPED)

        def commit_as_the_events_are_asked(statement: str) -> None:
            if "FROM transcript_events" in statement:
                seed(writer, R_STOPPED.plus(Event(14, "not json")))

        @contextmanager
        def spy(source: TranscriptSource) -> Generator[sqlite3.Connection]:
            with connect(source) as db:
                db.set_trace_callback(commit_as_the_events_are_asked)
                yield db

        monkeypatch.setattr(TranscriptSource, "connect", spy)

        running = read(tmp_path, R_STOPPED.turn())
        later = read(tmp_path, R_STOPPED.turn())

    assert isinstance(running.recovery, SuccessfulRecovery)
    assert running.interrupted is None
    assert later == TurnRead(None, None)


def test_an_unreadable_guest_database_is_not_a_witness_either_way(tmp_path: Path) -> None:
    database = tmp_path / "agents/main/agent/openclaw-agent.sqlite"
    database.parent.mkdir(parents=True)
    database.write_bytes(b"this is not a SQLite database" * 100)

    answer = read(tmp_path, R_STOPPED.turn())

    assert isinstance(answer.recovery, GuestReadError)
    assert isinstance(answer.interrupted, GuestReadError)
