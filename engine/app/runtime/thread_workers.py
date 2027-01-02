"""Lifespan ownership of the process-wide blocking I/O lanes."""

from app.core.thread_lanes import ThreadLane
from app.services.document_parser.runtime import reopen_document_parser
from app.services.storage_runtime.facade import close_storage_lane, reopen_storage_lane


def _thread_lanes() -> tuple[ThreadLane, ...]:
    from app.services.agent_tool_exec.web_read import WEB_READ_LANE
    from app.services.document_conversion.conversion_lane import CONVERSION_LANE
    from app.services.email_service import AGENT_EMAIL_LANE
    from app.services.guest_config_lane import GUEST_CONFIG_LANE
    from app.services.guest_io import GUEST_IO_LANE
    from app.services.openclaw_gateway_rpc import GOAL_PAUSE_LANE, SIDE_QUESTION_LANE
    from app.services.system_email_service import SMTP_TEST_LANE, SYSTEM_EMAIL_LANE
    from app.services.task_goal_supervisor import GOAL_READ_LANE

    return (
        AGENT_EMAIL_LANE,
        SYSTEM_EMAIL_LANE,
        SMTP_TEST_LANE,
        CONVERSION_LANE,
        GUEST_CONFIG_LANE,
        GUEST_IO_LANE,
        GOAL_READ_LANE,
        GOAL_PAUSE_LANE,
        SIDE_QUESTION_LANE,
        WEB_READ_LANE,
    )


def reopen_thread_workers() -> None:
    for lane in _thread_lanes():
        lane.reopen()
    reopen_storage_lane()
    reopen_document_parser()


async def close_thread_lanes() -> None:
    for lane in _thread_lanes():
        lane.close()
    close_storage_lane()
