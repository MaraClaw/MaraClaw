"""Ordered genesis and optional seeds, preserving their startup failure policy."""

import asyncio

from app.core.logging import logger

# The whole platform Rovo refresh, listing and publish, ends by then; the listing alone may page up to 50 times.
ATLASSIAN_ROVO_REFRESH_SECONDS = 120.0


async def sync_default_skills() -> None:
    """Push the default skills to existing agents; startup does not wait for it, so its failure only logs."""
    try:
        from app.services.skill_seeder import push_default_skills_to_existing_agents

        _ = await push_default_skills_to_existing_agents()
    except Exception as exc:
        logger.warning("[startup] Default skill sync failed: {}", exc)


async def refresh_atlassian_rovo() -> None:
    """Refresh the platform Rovo inventory within ATLASSIAN_ROVO_REFRESH_SECONDS; startup does not wait for it, so an
    overrun or failure only logs. Cancellation propagates and publishes nothing (the publish is one transaction)."""
    try:
        from app.services.resource_discovery import refresh_atlassian_rovo_tools

        async with asyncio.timeout(ATLASSIAN_ROVO_REFRESH_SECONDS):
            await refresh_atlassian_rovo_tools()
    except Exception as exc:
        logger.warning("[startup] Atlassian Rovo refresh failed: {!r}", exc)


async def bootstrap() -> None:
    from app.services.platform_admin_seeder import PlatformAdminSeedError, ensure_platform_admin
    from app.services.system_org_seeder import ensure_system_orgs
    from app.services.transfer_policy import seed_transfer_policy

    try:
        _ = await ensure_system_orgs()
    except Exception as exc:
        logger.error("[startup] System organization seed failed: {}", exc)
        raise
    try:
        _ = await ensure_platform_admin()
    except PlatformAdminSeedError:
        logger.error("[startup] Platform admin seed failed: configuration or credential policy error")
        raise
    except Exception as exc:
        logger.error("[startup] Platform admin seed failed: {}", exc)
        raise

    await seed_transfer_policy()

    try:
        from app.services.tool_seeder import clean_orphaned_mcp_tools, seed_builtin_tools

        await seed_builtin_tools()
        await clean_orphaned_mcp_tools()
    except Exception as exc:
        logger.warning("[startup] Builtin tools seed or cleanup failed: {}", exc)
    try:
        from app.services.tool_seeder import seed_atlassian_rovo_config

        # Local configuration only: the remote inventory is the runtime-owned refresh_atlassian_rovo task.
        await seed_atlassian_rovo_config()
    except Exception as exc:
        logger.warning("[startup] Atlassian Rovo config seed failed: {}", exc)
    try:
        from app.services.template_seeder import seed_agent_templates

        await seed_agent_templates()
    except Exception as exc:
        logger.warning("[startup] Agent templates seed failed: {}", exc)
    try:
        from app.services.skill_seeder import seed_skills

        _ = await seed_skills()
    except Exception as exc:
        logger.warning("[startup] Skills seed failed: {}", exc)
    try:
        from app.services.agent_seeder import seed_okr_agent

        await seed_okr_agent()
    except Exception as exc:
        logger.warning("[startup] OKR Agent seed failed: {}", exc)
    try:
        from app.services.agent_seeder import patch_existing_okr_agent

        await patch_existing_okr_agent()
    except Exception as exc:
        logger.warning("[startup] OKR Agent patch failed: {}", exc)
