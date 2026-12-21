"""Label and representative of a region from its snapshot, at every settle.

One multimodal Qwen call; the label list is the Technical Supplement's. The reply is
constrained by a JSON schema whose labels and member ids are this request's enums, so every
reply the model can give is one the region can take.
"""

import json

LABELS = (
    "resting", "storage", "working", "cooking", "cleaning", "entertaining", "sleeping",
    "dining", "hygiene", "exercising", "playing", "reading", "dressing", "decorating",
)
SYSTEM = (
    "You label target-independent functional regions of persistent indoor objects. "
    "A functional region is a compact set of nearby objects that materially supports one "
    "shared everyday activity. Return exactly one strict JSON object. Use only the identifiers "
    "and controlled functional labels that are provided. Never invent objects, identifiers or "
    "labels."
)
USER = """Controlled functional labels:
{labels}

Functional region members:
{members}

The image is a snapshot of one functional region: nearby objects in one room. Members visible in the image are marked with their `som_id`; a member whose `som_id` is null is not visible in it. Member categories come from an object detector and may be wrong; for a visible member, rely on the image.

Decide which controlled label best describes the one shared everyday activity that the members support. Do not use or infer any navigation target. Select the visible member that most clearly indicates the function as `representative_track_id`; use null when no visible member clearly stands out.

Return one JSON object with exactly these three fields:
- `function_label`: one controlled label;
- `representative_track_id`: the ID of one visible member, or null;
- `reason`: a short factual reason or null.

Do not add explanations or extra keys outside the JSON object."""


def _or_null(schema):
    return {"anyOf": [schema, {"type": "null"}]}


def request(members, som, debug):
    """(system, user, schema) for a region; members: its instances in id order; som:
    {instance id: som_id} of the members marked on the snapshot; debug: the reply may give a
    reason (in evaluation it is null: the decision is generated before it either way)."""
    listed = [{"id": f"o{m.id}", "category": m.category, "som_id": som.get(m.id)} for m in members]
    user = USER.format(labels=", ".join(LABELS), members=json.dumps(listed, indent=2))
    null = {"type": "null"}
    visible = {"type": "string", "enum": [f"o{i}" for i in som]}
    schema = {
        "type": "object",
        "properties": {
            "function_label": {"type": "string", "enum": list(LABELS)},
            "representative_track_id": _or_null(visible) if som else null,
            "reason": _or_null({"type": "string", "maxLength": 400}) if debug else null,
        },
        "required": ["function_label", "representative_track_id", "reason"],
        "additionalProperties": False,
    }
    return SYSTEM, user, schema


def result(reply):
    """(label, representative instance id) of a reply, each possibly None; a reply that is
    not the schema's JSON object (cut off by the token limit) gives neither."""
    reply = reply or {}
    representative = reply.get("representative_track_id")
    return reply.get("function_label"), None if representative is None else int(representative[1:])
