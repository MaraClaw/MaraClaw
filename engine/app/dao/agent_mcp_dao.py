"""Agent-owned MCP desired state, including durable deletion ownership."""

from collections.abc import Sequence
from uuid import UUID

from app.db.session import connection_ctx
from app.records.agent_mcp import AgentMCPServerRecord


class AgentMCPServerDAO:
    async def list_for_agent(self, agent_id: UUID) -> list[AgentMCPServerRecord]:
        async with connection_ctx() as db:
            rows = await db.fetchall(
                "SELECT agent_id,name,definition_ciphertext FROM agent_mcp_servers "
                "WHERE agent_id=%(agent)s ORDER BY name",
                {"agent": agent_id},
            )
            return [AgentMCPServerRecord.from_row(row) for row in rows]

    async def save(self, record: AgentMCPServerRecord) -> None:
        async with connection_ctx() as db:
            await db.execute(
                "INSERT INTO agent_mcp_servers(agent_id,name,definition_ciphertext) "
                "VALUES(%(agent)s,%(name)s,%(ciphertext)s) ON CONFLICT(agent_id,name) DO UPDATE "
                "SET definition_ciphertext=EXCLUDED.definition_ciphertext,updated_at=now()",
                {"agent": record.agent_id, "name": record.name, "ciphertext": record.definition_ciphertext},
            )

    async def replace_definitions(self, records: Sequence[AgentMCPServerRecord]) -> int:
        """Write another definition into servers that are there, and return how many were.

        ``updated_at`` stays, unlike with ``save``: nobody configured the server anew.
        """
        if not records:
            return 0
        async with connection_ctx() as db:
            rows = await db.fetchall(
                "UPDATE agent_mcp_servers AS s SET definition_ciphertext=t.ciphertext "
                "FROM unnest(%(agents)s::uuid[], %(names)s::text[], %(ciphertexts)s::text[]) "
                "AS t(agent_id, name, ciphertext) WHERE s.agent_id=t.agent_id AND s.name=t.name RETURNING s.name",
                {
                    "agents": [record.agent_id for record in records],
                    "names": [record.name for record in records],
                    "ciphertexts": [record.definition_ciphertext for record in records],
                },
            )
            return len(rows)


agent_mcp_server_dao = AgentMCPServerDAO()
