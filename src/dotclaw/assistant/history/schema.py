"""由个人事务数据库迁移入口调用的 v8 建表契约。"""

import sqlite3


def migrate_history_v8(connection: sqlite3.Connection) -> None:
    """在调用方事务内限定清理旧投影、改归属列并创建历史表。"""
    for table in ("assistant_requests", "assistant_operations", "assistant_result_sets", "assistant_input_links"):
        connection.execute(f"DELETE FROM {table} WHERE session_id='personal-assistant'")
        connection.execute(f"ALTER TABLE {table} RENAME COLUMN session_id TO assistant_id")
    for old, new, table, columns in (
        ("idx_assistant_requests_session_status_updated", "idx_assistant_requests_owner_status_updated", "assistant_requests", "assistant_id,status,updated_at DESC,id ASC"),
        ("idx_assistant_operations_session_run_created", "idx_assistant_operations_owner_run_created", "assistant_operations", "assistant_id,run_id,created_at,operation_key"),
        ("idx_assistant_result_sets_session_created", "idx_assistant_result_sets_owner_created", "assistant_result_sets", "assistant_id,created_at,id"),
    ):
        connection.execute(f"DROP INDEX {old}")
        connection.execute(f"CREATE INDEX {new} ON {table}({columns})")
    schema = """
    CREATE TABLE assistant_history_state (
        assistant_id TEXT PRIMARY KEY NOT NULL,
        current_episode_id TEXT REFERENCES assistant_episodes(id),
        focus_topic_id TEXT REFERENCES assistant_topics(id),
        focus_turn_seq INTEGER REFERENCES assistant_turns(seq),
        focus_version INTEGER NOT NULL CHECK(focus_version>=1),
        model_id TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>=1));
    CREATE TABLE assistant_episodes (
        id TEXT PRIMARY KEY NOT NULL, assistant_id TEXT NOT NULL,
        title TEXT NOT NULL CHECK(length(trim(title)) BETWEEN 1 AND 80),
        title_kind TEXT NOT NULL CHECK(title_kind IN ('fallback','generated')),
        started_at TEXT NOT NULL,last_finished_at TEXT,closed_at TEXT,
        revision INTEGER NOT NULL CHECK(revision>=1),title_batch_id TEXT);
    CREATE TABLE assistant_turns (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT NOT NULL UNIQUE,
        assistant_id TEXT NOT NULL,episode_id TEXT NOT NULL REFERENCES assistant_episodes(id),
        client_request_id TEXT NOT NULL,request_hash TEXT NOT NULL,
        user_message_id TEXT NOT NULL UNIQUE,run_id TEXT NOT NULL UNIQUE,
        user_text TEXT NOT NULL CHECK(length(trim(user_text))>0),assistant_text TEXT,
        accepted_at TEXT NOT NULL,finished_at TEXT,
        phase TEXT NOT NULL CHECK(phase IN ('preparing','active','ended')),
        outcome TEXT CHECK(outcome IN ('completed','failed','cancelled','abandoned')),
        error_code TEXT,error_message TEXT,raw_revision INTEGER NOT NULL CHECK(raw_revision>=1),
        tokenizer_encoding TEXT NOT NULL,fragment_state TEXT NOT NULL CHECK(fragment_state IN ('pending','ready','failed')),
        fragment_error TEXT,frozen_request_json TEXT,context_manifest_json TEXT NOT NULL,continue_ref_json TEXT,
        UNIQUE(assistant_id,client_request_id),
        CHECK((phase='ended' AND outcome IS NOT NULL AND finished_at IS NOT NULL) OR
              (phase!='ended' AND outcome IS NULL AND finished_at IS NULL)),
        CHECK((phase='preparing')=(frozen_request_json IS NOT NULL)));
    CREATE TABLE assistant_history_fragments (
        id TEXT PRIMARY KEY NOT NULL,turn_id TEXT NOT NULL REFERENCES assistant_turns(id),
        raw_revision INTEGER NOT NULL CHECK(raw_revision>=1),role TEXT NOT NULL CHECK(role IN ('user','assistant')),
        start_char INTEGER NOT NULL CHECK(start_char>=0),end_char INTEGER NOT NULL CHECK(end_char>start_char),
        tokens INTEGER NOT NULL CHECK(tokens BETWEEN 1 AND 1024),order_in_turn INTEGER NOT NULL CHECK(order_in_turn>=0),
        process_state TEXT NOT NULL CHECK(process_state IN ('pending','claimed','processed','deferred','failed')),
        deferred_topic_ids_json TEXT NOT NULL,batch_id TEXT REFERENCES assistant_history_batches(id),
        UNIQUE(turn_id,raw_revision,role,start_char,end_char),UNIQUE(turn_id,order_in_turn));
    CREATE TABLE assistant_topics (
        id TEXT PRIMARY KEY NOT NULL,assistant_id TEXT NOT NULL,
        title TEXT NOT NULL CHECK(length(trim(title)) BETWEEN 1 AND 80),
        scope_text TEXT NOT NULL CHECK(length(trim(scope_text)) BETWEEN 1 AND 300),
        revision INTEGER NOT NULL CHECK(revision>=1),summary_version INTEGER CHECK(summary_version>=1),
        summary_state TEXT NOT NULL CHECK(summary_state IN ('missing','ready','dirty')),
        created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
    CREATE TABLE assistant_topic_sources (
        topic_id TEXT NOT NULL REFERENCES assistant_topics(id),fragment_id TEXT NOT NULL REFERENCES assistant_history_fragments(id),
        added_batch_id TEXT REFERENCES assistant_history_batches(id),added_correction_id TEXT REFERENCES assistant_history_corrections(id),
        revision INTEGER NOT NULL CHECK(revision>=1),PRIMARY KEY(topic_id,fragment_id));
    CREATE TABLE assistant_topic_summaries (
        topic_id TEXT NOT NULL REFERENCES assistant_topics(id),version INTEGER NOT NULL CHECK(version>=1),
        topic_revision INTEGER NOT NULL CHECK(topic_revision>=1),content_json TEXT NOT NULL,
        source_fragment_ids_json TEXT NOT NULL,batch_id TEXT NOT NULL REFERENCES assistant_history_batches(id),
        created_at TEXT NOT NULL,PRIMARY KEY(topic_id,version));
    CREATE TABLE assistant_turn_work_refs (
        turn_id TEXT NOT NULL REFERENCES assistant_turns(id),
        kind TEXT NOT NULL CHECK(kind IN ('personal_task','reminder','background_job','background_execution','artifact')),
        entity_id TEXT NOT NULL,call_id TEXT NOT NULL,run_id TEXT NOT NULL,
        relation TEXT NOT NULL CHECK(relation IN ('created','updated','read')),source_receipt_ref TEXT NOT NULL,
        PRIMARY KEY(turn_id,kind,entity_id,call_id));
    CREATE TABLE assistant_history_batches (
        id TEXT PRIMARY KEY NOT NULL,assistant_id TEXT NOT NULL,kind TEXT NOT NULL CHECK(kind IN ('incremental','rebuild')),
        state TEXT NOT NULL CHECK(state IN ('prepared','running','committed','failed','obsolete')),
        attempt INTEGER NOT NULL CHECK(attempt>=1),run_id TEXT NOT NULL UNIQUE,attempts_json TEXT NOT NULL,
        frozen_input_json TEXT NOT NULL,frozen_request_json TEXT NOT NULL,result_json TEXT,
        failure_stage TEXT CHECK(failure_stage IN ('prepare','model','validation','commit')),
        error_code TEXT,error_message TEXT,created_at TEXT NOT NULL,finished_at TEXT);
    CREATE TABLE assistant_history_corrections (
        id TEXT PRIMARY KEY NOT NULL,operation_key TEXT NOT NULL UNIQUE,
        turn_id TEXT NOT NULL REFERENCES assistant_turns(id),topic_id TEXT NOT NULL REFERENCES assistant_topics(id),
        expected_revision INTEGER NOT NULL CHECK(expected_revision>=1),source_quote TEXT NOT NULL,
        note TEXT NOT NULL CHECK(length(note) BETWEEN 1 AND 2000),add_fragment_ids_json TEXT NOT NULL,
        remove_fragment_ids_json TEXT NOT NULL,new_revision INTEGER NOT NULL CHECK(new_revision>=1),created_at TEXT NOT NULL);
    CREATE TABLE assistant_history_operations (
        operation_key TEXT PRIMARY KEY NOT NULL,assistant_id TEXT NOT NULL,run_id TEXT NOT NULL,
        call_id TEXT NOT NULL,operation TEXT NOT NULL CHECK(operation IN ('focus','correct')),
        arguments_hash TEXT NOT NULL,receipt_json TEXT NOT NULL,created_at TEXT NOT NULL);
    CREATE TABLE assistant_topic_rebuilds (
        topic_id TEXT PRIMARY KEY NOT NULL REFERENCES assistant_topics(id),target_revision INTEGER NOT NULL CHECK(target_revision>=1),
        source_ids_json TEXT NOT NULL,cursor INTEGER NOT NULL CHECK(cursor>=0),
        pending_turn_id TEXT REFERENCES assistant_turns(id),draft_summary_json TEXT,applied_batch_ids_json TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('pending','running','failed')),last_error TEXT);
    CREATE TABLE assistant_topic_embeddings (
        topic_id TEXT PRIMARY KEY NOT NULL REFERENCES assistant_topics(id),summary_version INTEGER NOT NULL CHECK(summary_version>=1),
        model_key TEXT NOT NULL,dimensions INTEGER NOT NULL CHECK(dimensions>=0),vector_blob BLOB,
        state TEXT NOT NULL CHECK(state IN ('pending','ready','failed','disabled')),error TEXT,updated_at TEXT NOT NULL,
        CHECK(state!='ready' OR (vector_blob IS NOT NULL AND dimensions>0)));
    CREATE UNIQUE INDEX idx_assistant_turn_active ON assistant_turns(assistant_id) WHERE phase!='ended';
    CREATE UNIQUE INDEX idx_assistant_batch_active ON assistant_history_batches(assistant_id) WHERE state IN ('prepared','running');
    CREATE INDEX idx_assistant_episodes_owner_start ON assistant_episodes(assistant_id,started_at DESC,id DESC);
    CREATE INDEX idx_assistant_turns_episode_seq ON assistant_turns(episode_id,seq);
    CREATE INDEX idx_assistant_fragments_state_turn ON assistant_history_fragments(process_state,turn_id,order_in_turn);
    CREATE INDEX idx_assistant_topics_owner_updated ON assistant_topics(assistant_id,updated_at DESC,id DESC);
    CREATE INDEX idx_assistant_sources_fragment ON assistant_topic_sources(fragment_id,topic_id);
    CREATE INDEX idx_assistant_work_entity ON assistant_turn_work_refs(kind,entity_id,turn_id);
    CREATE INDEX idx_assistant_batches_state_created ON assistant_history_batches(state,created_at);
    CREATE VIRTUAL TABLE assistant_fragment_fts USING fts5(fragment_id UNINDEXED,text,tokenize='trigram');
    CREATE VIRTUAL TABLE assistant_topic_fts USING fts5(topic_id UNINDEXED,title,scope_text,summary_text,tokenize='trigram');
    INSERT INTO assistant_history_state(assistant_id,focus_version,model_id,revision) VALUES('personal',1,'',1);
    """
    # 不用 executescript：它会隐式提交调用方已经开启的迁移事务。
    for statement in schema.split(";"):
        if statement.strip():
            connection.execute(statement)


def migrate_history_v9(connection: sqlite3.Connection) -> None:
    """兼容已发布的两种 v8 结构，未知的尝试开始时间保留为空。"""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(assistant_history_batches)")}
    if "attempt_started_at" not in columns:
        connection.execute("ALTER TABLE assistant_history_batches ADD COLUMN attempt_started_at TEXT")


def validate_history_schema(connection: sqlite3.Connection) -> None:
    """已升级数据库只核对结构，不静默修补。"""
    for table in ("assistant_requests", "assistant_operations", "assistant_result_sets", "assistant_input_links"):
        connection.execute(f"SELECT assistant_id FROM {table} LIMIT 0")
    for table, columns in (
        ("history_state", "assistant_id,current_episode_id,focus_topic_id,focus_turn_seq,focus_version,model_id,revision"),
        ("episodes", "id,assistant_id,title,title_kind,started_at,last_finished_at,closed_at,revision,title_batch_id"),
        ("turns", "seq,id,assistant_id,episode_id,client_request_id,request_hash,user_message_id,run_id,user_text,assistant_text,accepted_at,finished_at,phase,outcome,error_code,error_message,raw_revision,tokenizer_encoding,fragment_state,fragment_error,frozen_request_json,context_manifest_json,continue_ref_json"),
        ("history_fragments", "id,turn_id,raw_revision,role,start_char,end_char,tokens,order_in_turn,process_state,deferred_topic_ids_json,batch_id"),
        ("topics", "id,assistant_id,title,scope_text,revision,summary_version,summary_state,created_at,updated_at"),
        ("topic_sources", "topic_id,fragment_id,added_batch_id,added_correction_id,revision"),
        ("topic_summaries", "topic_id,version,topic_revision,content_json,source_fragment_ids_json,batch_id,created_at"),
        ("turn_work_refs", "turn_id,kind,entity_id,call_id,run_id,relation,source_receipt_ref"),
        ("history_batches", "id,assistant_id,kind,state,attempt,run_id,attempt_started_at,attempts_json,frozen_input_json,frozen_request_json,result_json,failure_stage,error_code,error_message,created_at,finished_at"),
        ("history_corrections", "id,operation_key,turn_id,topic_id,expected_revision,source_quote,note,add_fragment_ids_json,remove_fragment_ids_json,new_revision,created_at"),
        ("history_operations", "operation_key,assistant_id,run_id,call_id,operation,arguments_hash,receipt_json,created_at"),
        ("topic_rebuilds", "topic_id,target_revision,source_ids_json,cursor,pending_turn_id,draft_summary_json,applied_batch_ids_json,state,last_error"),
        ("topic_embeddings", "topic_id,summary_version,model_key,dimensions,vector_blob,state,error,updated_at"),
        ("fragment_fts", "fragment_id,text"), ("topic_fts", "topic_id,title,scope_text,summary_text"),
    ):
        connection.execute(f"SELECT {columns} FROM assistant_{table} LIMIT 0")
    indexes = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    required = {"idx_assistant_turn_active", "idx_assistant_batch_active", "idx_assistant_episodes_owner_start", "idx_assistant_turns_episode_seq", "idx_assistant_fragments_state_turn", "idx_assistant_topics_owner_updated", "idx_assistant_sources_fragment", "idx_assistant_work_entity", "idx_assistant_batches_state_created"}
    if not required <= indexes:
        raise sqlite3.IntegrityError("v8 历史索引缺失")
