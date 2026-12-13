"""Offline baseline registration and explicit, ordered Hina schema upgrades.

Add a named function to UPGRADES for each real next version, plus its HISTORY
entry/current DDL/metadata signature. No schema repair or legacy format
inference is performed by this path.
"""

from hina_bot.core.db_ddl import (
    DISCLOSURE_DDL,
    LEDGER_DDL,
    INTERACTION_CHRONOLOGY_DDL,
    MEMORY_ANNOTATION_DDL,
    SERVER_MEMORY_DDL,
    V1_TABLES,
)
from hina_bot.core.db_schema import (
    COMPONENTS,
    HISTORY,
    LEGACY_CONVERSION_HINT,
    OWNED_TABLES,
    SCHEMA_SIGNATURES,
    SchemaError,
    create_tables,
    owned_tables,
    record_versions,
    require_current,
    schema_signature,
    schema_versions,
    validate_schema,
)

from hina_bot.core.interaction_chronology import observe_completed

from .maintenance_backup import database_signature


def add_memory_item_annotations(db):
    """Store v2 (#451): add the derived annotation table; memory_items is untouched."""
    for statement in MEMORY_ANNOTATION_DDL:
        db.execute(statement)


def add_server_memory(db):
    """Store v3 (#449 P4): empty, source-owned community memory tables."""
    for statement in SERVER_MEMORY_DDL:
        db.execute(statement)


def retire_reference_gated(db):
    """Keep historical edits intact and narrow every retired live value to local."""
    if db.execute("SELECT 1 FROM memory_items WHERE disclosure='reference_gated' LIMIT 1").fetchone():
        db.execute("""INSERT INTO memory_item_edit_history
                      (memory_item_id,revision,content,kind,disclosure,confidence,relationship_evidence)
                      SELECT id,revision,content,kind,disclosure,confidence,relationship_evidence
                      FROM memory_items WHERE disclosure='reference_gated'""")
        db.execute("""UPDATE memory_items SET disclosure='local',revision=revision+1,updated_at=CURRENT_TIMESTAMP
                      WHERE disclosure='reference_gated'""")
    for statement in DISCLOSURE_DDL:
        db.execute(statement)


def add_interaction_chronology(db):
    """Backfill admitted live completed turns; never resurrect debug-only records."""
    for statement in INTERACTION_CHRONOLOGY_DDL:
        db.execute(statement)
    for scope, realm, user_id, message_id, provenance in db.execute(
        "SELECT scope,realm,user_id,message_id,context_provenance FROM turns"
    ):
        observe_completed(db, scope, realm, user_id, message_id, provenance)


# Explicit (component, next_version, function) steps.
UPGRADES = (
    ("store", 2, add_memory_item_annotations),
    ("store", 3, add_server_memory),
    ("store", 4, retire_reference_gated),
    ("store", 5, add_interaction_chronology),
)


def apply_upgrades(db, component, version):
    """Run every missing step after `version` inside the caller's transaction."""
    for target in range(version + 1, len(HISTORY[component]) + 1):
        step = next((apply for area, number, apply in UPGRADES
                     if (area, number) == (component, target)), None)
        if step is None:
            raise SchemaError(f"Missing explicit migration: {component} v{target}")
        step(db)
        db.execute("INSERT INTO schema_migrations(component,version,name) VALUES (?,?,?)",
                   (component, target, HISTORY[component][target - 1]))


def _unversioned_layout(db, component):
    version = len(HISTORY[component])
    signature = schema_signature(db, owned_tables(component, version))
    if signature in SCHEMA_SIGNATURES[component][version]:
        return version
    return 1


def inspect_connection(db, components=COMPONENTS):
    components = tuple(components)
    if set(components) - set(COMPONENTS):
        raise ValueError("Unknown schema component")
    versions = schema_versions(db)
    tables = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name NOT GLOB 'sqlite_*'"
    )}
    known = {
        table for versions_tables in OWNED_TABLES.values()
        for tables_at in versions_tables.values() for table in tables_at
    } | {"schema_migrations"}
    if tables and not tables & known:
        raise SchemaError("Not a recognized Hina database; refuse schema adoption")
    if "store" in components and "summaries" in tables:
        raise SchemaError(f"Legacy database; {LEGACY_CONVERSION_HINT}")
    pending = []
    for component in COMPONENTS:
        if component not in components:
            continue
        present = tables & set(V1_TABLES[component])
        if present or component in versions:
            version = versions[component] if component in versions else _unversioned_layout(db, component)
            validate_schema(db, (component,), versions={component: version})
        if component not in versions:
            if present and component == "store":
                marker = db.execute("SELECT text FROM notes WHERE scope='config:chatlog_unified_v1'").fetchone()
                if marker is None or marker[0] != "1":
                    raise SchemaError(f"Legacy chatlog settings; {LEGACY_CONVERSION_HINT}")
            if present and component == "settings" and db.execute(
                "SELECT 1 FROM runtime_config WHERE key='retrieval_v2_mode'"
            ).fetchone():
                raise SchemaError(f"Legacy RAG settings; {LEGACY_CONVERSION_HINT}")
        if versions.get(component, 0) < len(HISTORY[component]):
            pending.append(component)
    return tuple(pending)


def prepare_connection(db, components=COMPONENTS, *, expected_signature=None):
    if db.in_transaction:
        raise RuntimeError("Schema preparation requires its own transaction")
    pending = inspect_connection(db, components)
    if not pending:
        if expected_signature is not None and database_signature(db) != expected_signature:
            raise SchemaError("Database changed since backup; refuse preparation")
        return ()
    db.execute("BEGIN IMMEDIATE")
    try:
        if expected_signature is not None and database_signature(db) != expected_signature:
            raise SchemaError("Database changed since backup; refuse preparation")
        if inspect_connection(db, components) != pending:
            raise SchemaError("Schema changed since inspection")
        versions = schema_versions(db)
        for component in pending:
            version = versions.get(component, 0)
            if version == 0:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name=?",
                                  (V1_TABLES[component][0],)).fetchone():
                    create_tables(db, (component,))
                    record_versions(db, component)
                    continue
                if _unversioned_layout(db, component) == len(HISTORY[component]):
                    record_versions(db, component)
                    continue
                # Register the known current v1; do not replay legacy conversions.
                db.execute(LEDGER_DDL.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
                db.execute("INSERT INTO schema_migrations(component,version,name) VALUES (?,?,?)",
                           (component, 1, HISTORY[component][0]))
                version = 1
            apply_upgrades(db, component, version)
        require_current(db, components)
        db.commit()
        return pending
    except BaseException:
        db.rollback()
        raise
