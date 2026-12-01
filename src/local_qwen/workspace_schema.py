"""Recognize current conversation databases without starting a write transaction."""

OBJECTS = {
    "sessions": """CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        tier TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "messages": """CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
        content TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    "memories": """CREATE TABLE IF NOT EXISTS memories (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "turn_receipts": """CREATE TABLE IF NOT EXISTS turn_receipts (
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        request_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
        answer_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        PRIMARY KEY (session_id, request_key)
    )""",
    "fork_receipts": """CREATE TABLE IF NOT EXISTS fork_receipts (
        source_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        request_key TEXT NOT NULL, tier TEXT NOT NULL,
        branch_id TEXT UNIQUE REFERENCES sessions(id) ON DELETE SET NULL,
        PRIMARY KEY (source_id, request_key)
    )""",
    "import_receipts": """CREATE TABLE IF NOT EXISTS import_receipts (
        request_key TEXT PRIMARY KEY, digest TEXT NOT NULL, tier TEXT NOT NULL,
        session_id TEXT UNIQUE REFERENCES sessions(id) ON DELETE SET NULL
    )""",
    "memory_import_receipts": """CREATE TABLE IF NOT EXISTS memory_import_receipts (
        request_key TEXT PRIMARY KEY, digest TEXT NOT NULL, revision TEXT NOT NULL, result TEXT NOT NULL
    )""",
    "daily_usage": """CREATE TABLE IF NOT EXISTS daily_usage (
        day TEXT NOT NULL, model TEXT NOT NULL, source TEXT NOT NULL,
        requests INTEGER NOT NULL, reported_requests INTEGER NOT NULL,
        prompt_tokens INTEGER NOT NULL, completion_tokens INTEGER NOT NULL,
        PRIMARY KEY(day,model,source)
    ) WITHOUT ROWID""",
    "project_memories": """CREATE TABLE IF NOT EXISTS project_memories (
        project TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
        PRIMARY KEY (project, key)
    )""",
}

# Indexes on migrated fields must be built after their columns exist.
INDEXES = {
    "messages_by_session": "CREATE INDEX IF NOT EXISTS messages_by_session ON messages(session_id,id)",
    "sessions_by_project": "CREATE INDEX IF NOT EXISTS sessions_by_project ON sessions(project,updated_at)",
}

# Older installations predate these fields. The same definitions serve detection and repair.
ADDED_COLUMNS = {
    "sessions": {"project": "TEXT NOT NULL DEFAULT ''"},
    "messages": {
        "origin_tier": "TEXT",
        "prompt_tokens": "INTEGER CHECK(prompt_tokens >= 0)",
        "completion_tokens": "INTEGER CHECK(completion_tokens >= 0)",
        "finish_reason": "TEXT CHECK(finish_reason = 'length')",
        "history_total_turns": "INTEGER CHECK(history_total_turns >= 0)",
        "history_included_turns": "INTEGER CHECK(history_included_turns BETWEEN 0 AND history_total_turns)",
    },
    "turn_receipts": {"omitted_turns": "INTEGER NOT NULL DEFAULT 0"},
}


def missing_columns(db):
    for table, definitions in ADDED_COLUMNS.items():
        existing = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        for name, definition in definitions.items():
            if name not in existing:
                yield table, name, definition


def ensure_workspace_schema(db):
    existing = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table','index')")}
    if (OBJECTS.keys() | INDEXES.keys()) <= existing and next(missing_columns(db), None) is None:
        return

    # Another process may finish the migration between detection and taking this lock.
    db.execute("BEGIN IMMEDIATE")
    for statement in OBJECTS.values():
        db.execute(statement)
    for table, name, definition in list(missing_columns(db)):
        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
    for statement in INDEXES.values():
        db.execute(statement)
