"""用新读到的原始资料复核同一问题中的阶段性观点。"""

from typing import NamedTuple

from mkbot.domain.errors import Conflict
from mkbot.storage.database import encode


class RevisionBasis(NamedTuple):
    update_id: str
    memory_id: str
    observations: list[str]


def perspectives_in(tx, question_id):
    return tx.execute(
        """SELECT u.id AS update_id,u.memory_id,u.memory_revision FROM curiosity_updates u
           JOIN memories m ON m.id=u.memory_id AND m.revision=u.memory_revision
           WHERE u.question_id=? AND u.kind='perspective' AND u.origin='character'
           AND u.resolves=0 AND u.status='applied' AND m.status='active' AND m.kind='opinion'
           AND m.subjects='["self"]' ORDER BY u.rowid DESC""",
        (question_id,),
    )


def revision_basis_in(memory, tx, activity_id, request):
    target = request.revises_perspective
    previous = next(
        (
            r
            for r in perspectives_in(tx, request.question_id)
            if r["memory_id"] == target.id and r["memory_revision"] == target.revision
        ),
        None,
    )
    if not previous or target.model_dump() not in memory.references(activity_id):
        raise Conflict("只能修正同一问题中本轮读到的、仍有效的角色阶段性观点")
    old = memory._row(tx, target.id)
    if not memory._usable(old, memory._audience(tx, activity_id)):
        raise Conflict("阶段性观点已到期或需要核对")
    old_roots = memory.independent_roots_in(tx, old["evidence_refs"])
    observations = original_observations_in(memory, tx, activity_id, request.source_refs, old_roots)
    if not observations:
        raise Conflict("需要本轮实际阅读另一份原始资料的回执；重读同一文件不能单独修正观点")
    return RevisionBasis(previous["update_id"], old["id"], observations)


def original_observations_in(memory, tx, activity_id, refs, excluded_roots=()):
    observations = []
    for row in tx.execute(
        """SELECT id FROM tool_calls WHERE activity_id=? AND tool='reader__read'
           AND status='succeeded' AND evidence_kind='observation'
           AND 'tool:'||id IN (SELECT value FROM json_each(?)) ORDER BY rowid""",
        (activity_id, encode(refs)),
    ):
        ref = "tool:" + row["id"]
        source = memory._source(tx, ref)
        if (
            source["actor_id"].startswith("document:")
            and memory.independent_key(source) not in excluded_roots
        ):
            observations.append(ref)
    return observations


def previous_in(tx, update_id):
    return tx.execute(
        """SELECT p.memory_id,p.memory_revision FROM curiosity_revisions r
           JOIN curiosity_updates p ON p.id=r.previous_update_id WHERE r.update_id=?""",
        (update_id,),
    ).fetchone()


def reading_names_in(tx, refs):
    """只给已经通过受众和历史版本检查的阅读回执补上原件名。"""
    ids = [ref[5:] for ref in refs if ref.startswith("tool:")]
    return {
        "tool:" + row["id"]: row["name"]
        for row in tx.execute(
            """SELECT id,json_extract(result,'$.data.name') AS name FROM tool_calls
               WHERE id IN (SELECT value FROM json_each(?))
               AND tool IN ('reader__read','reader__cite')
               AND status='succeeded' AND json_extract(result,'$.data.name') IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM memory_suppression s
                   WHERE s.source_id IN ('tool:'||tool_calls.id,
                       json_extract(tool_calls.result,'$.data.origin_ref')))""",
            (encode(ids),),
        )
    }
