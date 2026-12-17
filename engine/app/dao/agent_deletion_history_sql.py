"""The statement that freezes an agent's task history into pieces inside its deletion transaction.

The pieces are the bytes of `task_history.json`, in order, each at most `%(piece)s` bytes. That file is the text the
engine once built with one `jsonb_agg` over the tasks and, nested in each, their logs: the same objects, in the same
order, in PostgreSQL's own `jsonb` text, so `{"tasks": [...], "agent_id": ..., "archived_at": ...}` with the keys sorted
by length and `, ` and `: ` between them. Only the pieces are built a row at a time: every task and every log is its own
text, and the separators between them are written into the pieces.

- A task or the document is rendered once with an empty `logs` array or `tasks` array, then cut after the `[` that
  opens it. The cut is found by its own token, `"logs": []` or `"tasks": []`: the columns of `tasks` are plain scalars
  and a quote inside a string is escaped with a backslash, so nothing but that key can spell the token. A column of another shape
  needs the cut found another way.
- Tasks and, within a task, logs keep the order `ORDER BY created_at, id`, which breaks timestamp ties by id.
- An element longer than a piece is cut into several, by bytes, so a piece may end inside a letter. Only their join is
  text.
- `seq` counts the pieces from 1 without gaps, so a reader can tell a missing piece from the end.
"""

FREEZE_HISTORY_SQL = """
WITH document AS (
    SELECT d.src, strpos(d.src, '"tasks": []') AS cut
    FROM (SELECT jsonb_build_object('agent_id', %(id)s::uuid, 'archived_at', statement_timestamp(),
                                    'tasks', '[]'::jsonb)::text AS src) d
),
task_text AS (
    SELECT t.id, row_number() OVER (ORDER BY t.created_at, t.id) AS n,
           ((to_jsonb(t) - 'agent_id') || '{"logs": []}'::jsonb)::text AS src
    FROM tasks t WHERE t.agent_id = %(id)s
),
task_cut AS (SELECT id, n, src, strpos(src, '"logs": []') AS cut FROM task_text),
log_text AS (
    SELECT l.task_id, row_number() OVER (PARTITION BY l.task_id ORDER BY l.created_at, l.id) AS n,
           (to_jsonb(l) - 'task_id')::text AS src
    FROM task_logs l WHERE l.task_id IN (SELECT id FROM task_text)
),
elements(task_n, slot, log_n, src) AS (
    SELECT 0::bigint, 0, 0::bigint, left(src, cut + 9) FROM document
    UNION ALL
    SELECT n, 0, 0, CASE WHEN n > 1 THEN ', ' ELSE '' END || left(src, cut + 8) FROM task_cut
    UNION ALL
    SELECT c.n, 1, l.n, CASE WHEN l.n > 1 THEN ', ' ELSE '' END || l.src FROM task_cut c JOIN log_text l ON l.task_id = c.id
    UNION ALL
    SELECT n, 2, 0, substr(src, cut + 9) FROM task_cut
    UNION ALL
    SELECT 9223372036854775807, 0, 0, substr(src, cut + 10) FROM document
),
pieces AS (
    SELECT e.task_n, e.slot, e.log_n, o.pos, substring(b.bytes FROM o.pos + 1 FOR %(piece)s) AS body
    FROM elements e
    CROSS JOIN LATERAL (SELECT convert_to(e.src, 'UTF8') AS bytes) b
    CROSS JOIN LATERAL generate_series(0, octet_length(b.bytes) - 1, %(piece)s) AS o(pos)
),
frozen AS (
    INSERT INTO agent_deletion_history (agent_id, seq, body)
    SELECT %(id)s, row_number() OVER (ORDER BY task_n, slot, log_n, pos), body FROM pieces
    RETURNING octet_length(body) AS size
)
UPDATE agent_deletion_cleanup
SET history_pieces = (SELECT count(*) FROM frozen), history_bytes = (SELECT COALESCE(sum(size), 0) FROM frozen)
WHERE agent_id = %(id)s
RETURNING *
"""
