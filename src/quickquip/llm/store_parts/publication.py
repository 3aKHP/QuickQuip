"""Publication order shared by recorded Loops and legacy conversation rows."""

import json
import sqlite3


def migrate_publication_order(conn: sqlite3.Connection) -> None:
    conn.execute("DROP INDEX IF EXISTS idx_agent_loops_one_open")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_loops_open "
        "ON agent_loops(scope_key) WHERE closed_at IS NULL"
    )
    conn.execute("ALTER TABLE agent_loops ADD COLUMN commit_seq INTEGER")
    conn.execute("ALTER TABLE conversation_messages ADD COLUMN history_seq INTEGER")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_loops_scope_commit "
        "ON agent_loops(scope_key, commit_seq)"
    )
    conn.execute("""
        CREATE TEMP TABLE publication_backfill AS
        SELECT kind, source_id, ROW_NUMBER() OVER (ORDER BY anchor, kind, source_id) AS seq
        FROM (
            SELECT 0 AS kind, rowid AS source_id, anchor_row_id AS anchor
            FROM agent_loops WHERE closed_at IS NOT NULL
            UNION ALL
            SELECT 1, id, id FROM conversation_messages WHERE agent_loop_id IS NULL
        )
    """)
    conn.execute("CREATE INDEX temp.publication_source ON publication_backfill(kind, source_id)")
    conn.execute("""
        UPDATE agent_loops SET commit_seq = (
            SELECT seq FROM publication_backfill WHERE kind = 0 AND source_id = agent_loops.rowid
        ) WHERE closed_at IS NOT NULL
    """)
    conn.execute("""
        UPDATE conversation_messages SET history_seq = (
            SELECT seq FROM publication_backfill WHERE kind = 1 AND source_id = id
        ) WHERE agent_loop_id IS NULL
    """)
    conn.execute("CREATE TABLE conversation_publication (seq INTEGER NOT NULL)")
    conn.execute(
        "INSERT INTO conversation_publication SELECT COALESCE(MAX(seq), 0) "
        "FROM publication_backfill"
    )
    conn.execute("DROP TABLE publication_backfill")
    conn.execute("""
        CREATE TRIGGER publish_unrecorded_message
        AFTER INSERT ON conversation_messages
        WHEN NEW.agent_loop_id IS NULL
        BEGIN
            UPDATE conversation_publication SET seq = seq + 1;
            UPDATE conversation_messages
            SET history_seq = (SELECT seq FROM conversation_publication) WHERE id = NEW.id;
        END
    """)


def next_publication_seq(conn: sqlite3.Connection) -> int:
    row = conn.execute("UPDATE conversation_publication SET seq = seq + 1 RETURNING seq").fetchone()
    return int(row[0])


def trim_published_rows(
    conn: sqlite3.Connection, scope: str, floor_seq: int, keep_last: int,
    protected: tuple[tuple[int, int], ...] = (),
) -> None:
    """Keep newest published units whole. Open Loops have no publication sequence."""
    conn.execute("""
        WITH published AS MATERIALIZED (
            SELECT m.id, COALESCE(l.commit_seq, m.history_seq) AS seq
            FROM conversation_messages m
            LEFT JOIN agent_loops l ON l.loop_id = m.agent_loop_id
            WHERE m.group_id = ? AND COALESCE(l.commit_seq, m.history_seq) IS NOT NULL
              AND (m.agent_loop_id IS NULL OR l.closed_at IS NOT NULL)
              AND NOT EXISTS (
                  SELECT 1 FROM agent_loops active
                  WHERE active.scope_key = m.group_id AND active.closed_at IS NULL
                    AND active.anchor_row_id = m.id
              )
        ), units AS (
            SELECT seq, SUM(COUNT(*)) OVER (
                ORDER BY seq DESC ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
            ) AS newer_rows
            FROM published GROUP BY seq
        )
        DELETE FROM conversation_messages WHERE id IN (
            SELECT id FROM published JOIN units USING (seq)
            WHERE (seq < ? OR COALESCE(newer_rows, 0) >= ?)
              AND NOT EXISTS (
                  SELECT 1 FROM json_each(?) AS pin
                  WHERE seq BETWEEN json_extract(pin.value, '$[0]')
                                AND json_extract(pin.value, '$[1]')
              )
        )
    """, (scope, floor_seq, keep_last, json.dumps(protected)))


def publication_seq_at_row(conn: sqlite3.Connection, scope: str, row_id: int) -> int:
    if not row_id:
        return 0
    row = conn.execute("""
        SELECT COALESCE(l.commit_seq, m.history_seq) AS seq
        FROM conversation_messages m
        LEFT JOIN agent_loops l ON l.loop_id = m.agent_loop_id
        WHERE m.group_id = ? AND m.id >= ?
          AND COALESCE(l.commit_seq, m.history_seq) IS NOT NULL
        ORDER BY m.id LIMIT 1
    """, (scope, row_id)).fetchone()
    if row is not None:
        return int(row["seq"])
    return int(conn.execute("SELECT seq + 1 FROM conversation_publication").fetchone()[0])
