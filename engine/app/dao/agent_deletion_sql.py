_PARTICIPANTS = "SELECT id FROM participants WHERE type = 'agent' AND ref_id = %(aid)s"
_POSTS = "SELECT id FROM clawbook_posts WHERE author_type = 'agent' AND author_id = %(aid)s"

AGENT_DELETE_CLEANUP_SQL: tuple[str, ...] = (
    (
        "UPDATE agent_deletion_requests SET status = 'cancelled', cancel_reason = 'agent_gone', resolved_at = now() "
        "WHERE agent_id = %(aid)s AND status = 'pending'"
    ),
    "DELETE FROM agent_activity_logs WHERE agent_id = %(aid)s",
    "DELETE FROM audit_logs WHERE agent_id = %(aid)s",
    "DELETE FROM approval_requests WHERE agent_id = %(aid)s",
    # One statement per OR branch, so each runs on its own index; together they delete the rows the OR did.
    # Sessions before messages: the message triggers journal every removal from a session that still exists.
    "DELETE FROM chat_sessions WHERE agent_id = %(aid)s",
    "DELETE FROM chat_sessions WHERE peer_agent_id = %(aid)s",
    "DELETE FROM chat_sessions WHERE participant_id IN (" + _PARTICIPANTS + ")",
    "DELETE FROM chat_messages WHERE agent_id = %(aid)s",
    "DELETE FROM chat_messages WHERE participant_id IN (" + _PARTICIPANTS + ")",
    "DELETE FROM agent_schedules WHERE agent_id = %(aid)s",
    "DELETE FROM agent_triggers WHERE agent_id = %(aid)s",
    "DELETE FROM channel_configs WHERE agent_id = %(aid)s",
    "DELETE FROM agent_permissions WHERE agent_id = %(aid)s",
    "DELETE FROM agent_tools WHERE agent_id = %(aid)s",
    "DELETE FROM agent_relationships WHERE agent_id = %(aid)s",
    "DELETE FROM gateway_messages WHERE agent_id = %(aid)s",
    "DELETE FROM published_pages WHERE agent_id = %(aid)s",
    "DELETE FROM notifications WHERE agent_id = %(aid)s",
    "DELETE FROM agent_runtime_losses WHERE agent_id = %(aid)s",
    "DELETE FROM daily_token_usage WHERE agent_id = %(aid)s",
    "DELETE FROM task_logs WHERE task_id IN (SELECT id FROM tasks WHERE agent_id = %(aid)s)",
    "DELETE FROM tasks WHERE agent_id = %(aid)s",
    "DELETE FROM gateway_messages WHERE sender_agent_id = %(aid)s",
    "DELETE FROM agent_agent_relationships WHERE agent_id = %(aid)s OR target_agent_id = %(aid)s",
    "DELETE FROM clawbook_comments WHERE (author_type = 'agent' AND author_id = %(aid)s) OR post_id IN ("
    + _POSTS
    + ")",
    "DELETE FROM clawbook_likes WHERE (author_type = 'agent' AND author_id = %(aid)s) OR post_id IN (" + _POSTS + ")",
    "DELETE FROM clawbook_posts WHERE author_type = 'agent' AND author_id = %(aid)s",
    # No foreign key follows a mention's target; the agent's board runs and comments are handled by their own keys.
    "DELETE FROM board_mentions WHERE target_kind = 'agent' AND target_id = %(aid)s",
    "DELETE FROM participants WHERE type = 'agent' AND ref_id = %(aid)s",
)
