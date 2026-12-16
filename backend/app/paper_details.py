"""Presentation data built only from the already-visible monitoring snapshot."""
import math
from urllib.parse import quote

from .paper_probe import metadata_from_note
from .score_parser import (
    DIMENSION_LABELS,
    analyze_snapshot,
    classify_note_kind,
    content_value,
    extract_score,
    numeric_score,
    score_scale,
    summarize_analyzed_scores,
)


FIELD_LABELS = {
    **DIMENSION_LABELS,
    "summary": "评审摘要", "review": "评审内容", "strengths": "优点", "weaknesses": "不足",
    "strengths_and_weaknesses": "优点与不足", "questions_for_the_authors": "给作者的问题",
    "post_rebuttal_comment": "回复后的评审意见", "rebuttal": "作者回复", "response": "作者回复",
    "comment": "讨论内容", "feedback": "反馈", "justification": "评分依据", "decision": "决定",
    "soundness": "可靠性", "significance_of_the_problem": "问题的重要性",
    "significance_to_the_ai_community": "对 AI 社区的意义", "engagement_with_literature": "相关文献讨论",
    "scope_and_promise_for_social_impact": "社会影响", "ethical_considerations": "伦理考虑",
    "facilitation_of_follow_up_work": "对后续研究的支持", "resources": "资源", "acknowledgement": "确认",
    "metareview": "元评审", "meta_review": "元评审", "explanation": "说明",
    "presentation": "表达质量", "contribution": "贡献", "recommendation": "建议",
}
TYPE_LABELS = {"review": "正式评审", "ai_review": "AI Review", "response": "作者回复",
               "comment": "讨论", "decision": "决定", "meta_review": "元评审", "other": "其他记录"}
SCORE_FIELDS = ("overall_assessment", "rating", "overall_evaluation", "overall_rating",
                "overall_score", "overall_recommendation", "recommendation", "score")
SCORE_LABELS = {key: DIMENSION_LABELS.get(key, key.replace("_", " ")) for key in SCORE_FIELDS}


def note_kind(note):
    return classify_note_kind(note)


def summarize_score_rows(rows):
    return summarize_analyzed_scores(rows)


def summarize_snapshot_scores(snapshot, *, schemas=None, venue_prefs=None, pid=None):
    return analyze_snapshot(
        snapshot,
        schemas=schemas,
        venue_prefs=venue_prefs,
        pid=pid,
        log_diagnostics=False,
    )["score_summary"]


def build_review_threads(pid, notes):
    by_id = {note["id"]: note for note in notes}
    roots = [note for note in notes if note["kind"] in {"review", "ai_review"}]
    roots.sort(key=lambda n: (n["kind"] == "ai_review", " ".join(n["signatures"]), n["id"]))
    root_ids = {note["id"] for note in roots}
    owned = {rid: [] for rid in root_ids}
    general, unlinked = [], []
    for note in notes:
        if note["id"] in root_ids:
            continue
        current, seen, owner = note["id"], set(), None
        while current and current != pid and current in by_id and current not in seen:
            if current in root_ids:
                owner = current
                break
            seen.add(current)
            current = by_id[current]["parent_id"]
        if owner:
            owned[owner].append(note)
        elif note["kind"] in {"response", "comment"}:
            if note["parent_id"] in {pid, None}:
                general.append(note["id"])
            else:
                unlinked.append(note["id"])
    threads, score_rows = [], []
    for index, root in enumerate(roots, 1):
        children = {}
        for note in owned[root["id"]]:
            children.setdefault(note["parent_id"], []).append(note)
        for siblings in children.values():
            siblings.sort(key=lambda n: (n["modified_at"] or 0, n["id"]))
        nodes, stack, visited = [], [(root, 0)], set()
        while stack:
            note, depth = stack.pop()
            if note["id"] in visited:
                continue
            visited.add(note["id"])
            nodes.append({"note_id": note["id"], "parent_id": note["parent_id"], "depth": depth})
            stack.extend((child, depth + 1) for child in reversed(children.get(note["id"], [])))
        reviewer = " · ".join(root["signatures"]) or ("AI Review" if root["kind"] == "ai_review" else f"审稿人 {index}")
        author_replies = sum(note["kind"] == "response" for note in owned[root["id"]])
        threads.append({"review_id": root["id"], "kind": root["kind"], "reviewer": reviewer,
                        "reply_count": len(nodes) - 1, "author_reply_count": author_replies, "nodes": nodes})
        if root["kind"] == "review":
            score_rows.append({"review_id": root["id"], "reviewer": reviewer, "score": root["score"],
                               "confidence": root["confidence"], "confidence_numeric": root["confidence_numeric"],
                               "confidence_scale_max": root.get("confidence_scale_max"),
                               "dimensions": root.get("dimensions") or [],
                               "reply_count": len(nodes) - 1, "author_reply_count": author_replies})
    return {"threads": threads, "scores": score_rows, "general_discussion_ids": general, "unlinked_discussion_ids": unlinked}


def display_list(value):
    if value is None or value == "":
        return []
    return [str(v) for v in value if isinstance(v, (str, int, float))] if isinstance(value, list) else [str(value)]


def build_paper_details(pid, snapshot, metadata=None, check=None, account_label="公开访问",
                        *, schemas=None, venue_prefs=None):
    root = snapshot.get(pid) or {}
    content = root.get("content") or {}
    paper = {"id": pid, "title": pid, "venue": "未识别会议", **(metadata or {})}
    current = metadata_from_note(root)
    for key, value in current.items():
        if value and value != "未识别会议":
            paper[key] = value
    # Select paper fields; do not republish submission policy/checklist/nomination fields.
    paper.update(abstract=content_value(content, "abstract"),
                 tldr=content_value(content, "TLDR") or content_value(content, "tldr"),
                 authors=display_list(content_value(content, "authors")))
    keywords = []
    for key in ("keywords", "primary_keyword", "primary_topic", "secondary_topics"):
        keywords.extend(display_list(content_value(content, key)))
    paper["keywords"] = list(dict.fromkeys(keywords))
    paper["openreview_url"] = "https://openreview.net/forum?id=" + quote(pid, safe="")
    paper["pdf_url"] = "https://openreview.net/pdf?id=" + quote(pid, safe="") if content_value(content, "pdf") else None
    paper["supplements"] = [label for key, label in (
        ("supplementary_material", "补充材料"), ("technical_supplement", "技术补充材料"),
        ("code_and_data_supplement", "代码与数据补充材料")) if content_value(content, key)]

    analysis = analyze_snapshot(
        snapshot,
        schemas=schemas,
        venue_prefs=venue_prefs,
        pid=pid,
        log_diagnostics=True,
    )
    per_note = analysis["per_note"]

    notes = []
    for nid, note in snapshot.items():
        if nid == pid:
            continue
        fields = note.get("content") or {}
        kind = note_kind(note)
        parsed_note = per_note.get(nid)
        if parsed_note is not None:
            score = parsed_note["score"]
            confidence = parsed_note["confidence"]
            confidence_field = parsed_note["confidence_field"]
            confidence_numeric = parsed_note["confidence_numeric"]
            confidence_scale_max = parsed_note["confidence_scale_max"]
            dimensions = parsed_note["dimensions"]
        else:
            score = extract_score(fields)
            confidence_field = "confidence" if "confidence" in fields else None
            confidence = content_value(fields, "confidence")
            confidence_numeric = numeric_score(confidence)
            confidence_scale_max = None
            dimensions = []

        rating = score["raw"] if score else None
        modified_at = None
        for ts_key in ("tmdate", "mdate", "tcdate", "cdate"):
            raw_date = note.get(ts_key)
            if (
                not isinstance(raw_date, bool)
                and isinstance(raw_date, (int, float))
                and math.isfinite(raw_date)
                and raw_date > 0
            ):
                modified_at = float(raw_date) / 1000.0
                break
        signatures = note.get("signatures") or []
        fallback_title = TYPE_LABELS[kind]
        if kind == "other":
            invitation = (note.get("invitations") or [note.get("invitation", "")])[0]
            fallback_title = str(invitation).rstrip("/").rsplit("/", 1)[-1].replace("_", " ") or fallback_title
        excluded_keys = {"title", confidence_field or "confidence", score["field"] if score else None}
        notes.append({"id": nid, "parent_id": note.get("replyto"), "kind": kind,
                      "type_label": TYPE_LABELS[kind], "title": content_value(fields, "title") or fallback_title,
                      "signatures": [str(s).split("/")[-1].replace("_", " ") for s in signatures],
                      "rating": rating, "score": score, "confidence": confidence,
                      "confidence_field": confidence_field,
                      "confidence_numeric": confidence_numeric,
                      "confidence_scale_max": confidence_scale_max,
                      "dimensions": dimensions,
                      "modified_at": modified_at,
                      "fields": [{"key": k, "label": FIELD_LABELS.get(k, k.replace("_", " ")),
                                  "value": content_value(fields, k)} for k in fields
                                 if k not in excluded_keys
                                 and content_value(fields, k) is not None and content_value(fields, k) != ""]})
    notes.sort(key=lambda n: (n["modified_at"] or 0, n["id"]))
    counts = {kind: sum(n["kind"] == kind for n in notes) for kind in TYPE_LABELS}
    threads = build_review_threads(pid, notes)
    return {"paper": paper, "paper_score": extract_score(content),
            "score_summary": analysis["score_summary"],
            "meta_scores": analysis["meta_scores"],
            "available_score_fields": analysis["available_score_fields"],
            "score_diagnostics": analysis["diagnostics"],
            "notes": notes, "counts": counts, **threads,
            "has_snapshot": pid in snapshot, "visible_note_count": len(snapshot),
            "last_success": (check or {}).get("last_success"), "failures": (check or {}).get("failures", 0),
            "account_label": account_label, "source": "saved_snapshot"}
