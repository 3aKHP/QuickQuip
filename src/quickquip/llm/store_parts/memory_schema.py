"""记忆条目增量迁移；保留旧正文、ID 和成员关联。"""

import logging

from quickquip.llm.memory_content import derive_metadata

logger = logging.getLogger(__name__)


def migrate_memory_entries(conn) -> None:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(memories)")}
    if "writer" not in columns:
        definitions = {
            "title": "TEXT NOT NULL DEFAULT ''",
            "description": "TEXT NOT NULL DEFAULT ''",
            "version": "INTEGER NOT NULL DEFAULT 1",
            "source_role": "TEXT NOT NULL DEFAULT 'unknown'",
            "source_user_id": "TEXT",
            "source_message_id": "TEXT",
            "writer": "TEXT NOT NULL DEFAULT 'legacy'",
        }
        for name, definition in definitions.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {definition}")
        for row in conn.execute("SELECT id, content FROM memories WHERE title=''").fetchall():
            title, description = derive_metadata(row["content"])
            conn.execute(
                "UPDATE memories SET title=?, description=? WHERE id=?",
                (title, description, row["id"]),
            )
        migrated = conn.execute("UPDATE memories SET scope='group' WHERE scope='user'").rowcount
        if migrated:
            logger.info("迁移 %d 条成员记忆为会话共享", migrated)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(memories)")}

    sticky_definitions = {
        "owner_user_id": "TEXT NOT NULL DEFAULT ''",
        "origin_role": "TEXT NOT NULL DEFAULT 'unknown'",
        "origin_group_id": "TEXT NOT NULL DEFAULT ''",
    }
    added_sticky = False
    for name, definition in sticky_definitions.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {definition}")
            added_sticky = True
    if added_sticky:
        conn.execute(
            "UPDATE memories SET "
            "owner_user_id = COALESCE(source_user_id, ''), "
            "origin_group_id = group_id, "
            "origin_role = CASE "
            "  WHEN writer = 'web' THEN 'GLOBAL_ADMIN' "
            "  WHEN writer = 'command' AND source_role = 'unknown' THEN 'GROUP_ADMIN' "
            "  ELSE source_role "
            "END"
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(memories)")}

    if "evidence_refs_json" not in columns:
        conn.execute(
            "ALTER TABLE memories ADD COLUMN evidence_refs_json TEXT NOT NULL DEFAULT '[]'"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_recall "
        "ON memories(group_id, source_message_id) "
        "WHERE source_message_id IS NOT NULL AND source_message_id != ''"
    )
