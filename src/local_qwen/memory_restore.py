"""Compare staged memories to one workspace snapshot and commit a reviewed, additive restore."""
import hashlib
import json
from itertools import groupby


SCOPE_LIMIT = 32
SAMPLE_LIMIT = 20


class ReviewChanged(ValueError):
    pass


class RestoreConflict(ValueError):
    pass


class RestoreCapacity(ValueError):
    pass


def compare_memories(db, owner, digest):
    revision = hashlib.sha256((owner + ":" + digest).encode())
    rows = db.execute("""
        SELECT i.project,i.key,i.value,m.value FROM incoming.items i
        LEFT JOIN memories m ON m.key=i.key WHERE i.project=''
        UNION ALL
        SELECT i.project,i.key,i.value,m.value FROM incoming.items i
        LEFT JOIN project_memories m ON m.project=i.project AND m.key=i.key WHERE i.project<>''
        ORDER BY 1,2""")
    missing = same = conflicts = over_limit = 0
    conflict_items, over_limit_items = [], []
    for project, group in groupby(rows, key=lambda row: row[0]):
        new_in_scope = 0
        for _, key, value, current in group:
            revision.update(json.dumps(current, ensure_ascii=False).encode() + b"\n")
            if current is None:
                new_in_scope += 1
            elif value == current:
                same += 1
            else:
                conflicts += 1
                if len(conflict_items) < SAMPLE_LIMIT:
                    conflict_items.append({"project": project, "key": key})
        missing += new_in_scope
        if new_in_scope:
            if project:
                existing = db.execute("SELECT count(*) FROM project_memories WHERE project=?", (project,)).fetchone()[0]
            else:
                existing = db.execute("SELECT count(*) FROM memories").fetchone()[0]
            if existing + new_in_scope > SCOPE_LIMIT:
                over_limit += 1
                # Include every blocked scope even when the client only sees a bounded sample.
                revision.update(json.dumps([project, existing, new_in_scope], ensure_ascii=False).encode() + b"\n")
                if len(over_limit_items) < SAMPLE_LIMIT:
                    over_limit_items.append({"project": project, "existing": existing, "missing": new_in_scope})
    return {"revision": revision.hexdigest(), "missing": missing, "same": same, "conflicts": conflicts,
            "conflict_items": conflict_items, "over_limit_scopes": over_limit, "over_limit_items": over_limit_items,
            "scope_limit": SCOPE_LIMIT, "can_apply": over_limit == 0}


def commit_memories(db, owner, digest, expected, request_key, now, authorize):
    db.execute("BEGIN IMMEDIATE")
    authorize()
    receipt = db.execute("SELECT digest,revision,result FROM memory_import_receipts WHERE request_key=?",
                         (request_key,)).fetchone()
    if receipt:
        if (receipt[0], receipt[1]) != (digest, expected):
            raise RestoreConflict("该请求键已用于另一份文件或预览")
        return json.loads(receipt[2])
    report = compare_memories(db, owner, digest)
    if expected != report["revision"]:
        raise ReviewChanged("目标记忆、文件或配额已有变化，请重新预览")
    if not report["can_apply"]:
        raise RestoreCapacity("当前范围的记忆额度不足，请调整后重新预览")
    db.execute("""INSERT INTO memories(key,value,created_at,updated_at)
                  SELECT i.key,i.value,?,? FROM incoming.items i WHERE i.project=''
                  AND NOT EXISTS(SELECT 1 FROM memories m WHERE m.key=i.key)""", (now, now))
    db.execute("""INSERT INTO project_memories(project,key,value)
                  SELECT i.project,i.key,i.value FROM incoming.items i WHERE i.project<>''
                  AND NOT EXISTS(SELECT 1 FROM project_memories m WHERE m.project=i.project AND m.key=i.key)""")
    result = {**report, "added": report["missing"]}
    db.execute("INSERT INTO memory_import_receipts VALUES(?,?,?,?)",
               (request_key, digest, expected, json.dumps(result, ensure_ascii=False)))
    authorize()
    return result
