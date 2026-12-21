"""Region-Frontier Reasoning: the VLM compares a settled region with the frontiers
in view and gives a mask set and one next action, explore a frontier or re-observe an object.

The prompt asks for the decision of the Technical Supplement's "Region-Frontier Reasoning
Prompt" in words chosen for the 8B model: what the association flag is for, and the order to
decide in. The reply states first whether the target is likely in the region, and the rest
follows from that: unlikely, it masks and explores; likely, it explores or re-observes without
a mask. Inserted are the target, the structured input and, in front of every image, a line
with its role. The reply is constrained by a JSON schema made for the request: its identifiers
are enums of what was supplied, and it is one of a few objects, one for each way the
judgement, the mask set and the action go together: the fields that do not belong cannot be
filled, a masked frontier cannot be named to explore, and none is named only when none is left
unmasked. interpret reads a reply by the same rules.
"""

import json
from collections import namedtuple

VERSION = "safari.region_frontier.v2"
SYSTEM = (
    "You guide an object-goal navigation agent by jointly reasoning over one settled functional "
    "region and the current frontier candidates. Given the target object, region context, and "
    "frontier observations, return a possibly empty frontier mask and exactly one next action: "
    "explore a frontier or re-observe an object. Return exactly one strict JSON object. Use only "
    "the supplied identifiers. Never invent objects, frontiers, or actions."
)
USER = """Target object category:
{target}

Structured decision input:
{decision_input}

The image with role `region_snapshot <region_id>` shows the triggering functional region; its visible member objects are marked with their `som_id`. Each image with role `frontier_snapshot <frontier_id>` is the view toward one of the current top-K frontiers, the unexplored directions the agent can go to next. They are ordered by the vision-language value map: rank 1 is where the agent goes by default.

What the flags mean:
- `associated_with_region: true`: the view toward this frontier overlaps the triggering region, that is, objects of the region are visible in its snapshot. Going there would largely look at this region again. The flag is never a reason to explore that frontier.
- `reobservable: true`: a reachable closer viewpoint of this object exists and the object has not been re-observed for the current target. It only says that a re-observation is possible, not that it is useful.

Decide in two steps.

Step 1. From the region snapshot, the `function_label` and the `members`, judge whether the target could be found in the triggering region. `target_in_region` is `unlikely` only for a clear mismatch of function: objects of the target's category belong to a different kind of room than this region, like a microwave in a sleeping region. In every other case it is `likely`: the target is among the members or visible in the region snapshot, objects of its category occur in many kinds of rooms (as seating, decoration, plants, lamps and storage furniture do), or you cannot tell. That the target is not among the members and not visible in the snapshot does not make it `unlikely`: the region may be seen only in part.

Step 2, if `target_in_region` is `unlikely`:
- `mask_frontier_ids` lists the supplied frontiers with `associated_with_region: true`: they lead back into this region and are skipped for now. Leave one out only if its snapshot clearly shows a doorway or corridor into a different area.
- `next_action` is `explore`.

Step 2, if `target_in_region` is `likely`:
- `mask_frontier_ids` is empty.
- `next_action` is `reobserve` only when one specific object with `reobservable: true` could itself be the target, could be mistaken for it, or directly carries or hides it; `object_som_id` is the `som_id` of exactly that object. Do not re-observe an unrelated object only because it is reobservable or because no frontier is supplied; if the target is visible in the snapshot, or is a member that is not reobservable, do not re-observe another object in its place.
- Otherwise `next_action` is `explore`.

For `explore`, `frontier_id` is the highest-ranked supplied frontier that is not masked; pick a lower-ranked one only when its snapshot gives clear evidence that the target is more likely that way. `frontier_id` is null when no frontier is supplied or when every supplied frontier is masked: the agent then continues with its other frontiers.

Return one JSON object with exactly these seven fields, in this order:
- `schema_version`: the exact string `{version}`;
- `target_in_region`: `likely` or `unlikely`;
- `mask_frontier_ids`: a list of supplied frontier IDs whose `associated_with_region` is true; empty when `target_in_region` is `likely`;
- `next_action`: `explore`, or `reobserve` when `target_in_region` is `likely`;
- `frontier_id`: for `explore` one supplied frontier ID that is not masked, or null as described above; null for `reobserve`;
- `object_som_id`: for `reobserve` one supplied `som_id` with `reobservable: true`; null for `explore`;
- `reason`: a short factual reason or null.

Do not add explanations or extra keys outside the JSON object."""


# What a reply decides: whether it takes the target for likely in the region (None: there was
# no valid reply), the frontiers to mask, and either the frontier to explore (None: none was
# supplied or all supplied are masked, the base policy goes on with the planner's other
# frontiers) or the som_id of the object to re-observe
Decision = namedtuple("Decision", "likely masks frontier som")


def _or_null(schema):
    return {"anyOf": [schema, {"type": "null"}]}


def _one_of(values):
    return {"type": "integer", "enum": list(values)}


def request(target, region, members, som, reobservable, shown, associated, maskable, debug):
    """(system, user, schema, headers) of the decision on a settled region.

    target: the evaluation's name of the target, alternatives separated by '|'; members: the
    region's instances in id order; som: {instance id: som_id} of those marked on the region
    snapshot; reobservable: the som_ids that may be re-observed; shown: the frontiers
    (planner.Frontier) whose snapshots are sent, in rank order; associated: the ids among
    them whose snapshots show the region; maskable: those of the associated that the reply
    may mask (all of them, unless masking is switched off); debug: the reply may give a
    reason. headers: the lines in front of the region snapshot and of each frontier snapshot.
    """
    decision_input = {
        "region": {
            "region_id": region.id,
            "function_label": region.label,
            "members": [
                {"som_id": som.get(m.id), "category": m.category,
                 "reobservable": som.get(m.id) in reobservable}
                for m in members
            ],
        },
        "frontiers": [
            {"frontier_id": f.id, "rank": rank, "path_length": round(f.path_length, 1),
             "associated_with_region": f.id in associated}
            for rank, f in enumerate(shown, 1)
        ],
    }
    user = USER.format(
        target=" or ".join(name.strip() for name in target.split("|")),
        decision_input=json.dumps(decision_input, indent=2), version=VERSION,
    )
    hidden = any(m.id not in som for m in members)
    headers = [
        f"Image with role `region_snapshot {region.id}`"
        + (" (members whose `som_id` is null are not visible in it):" if hidden else ":")
    ]
    headers += [
        f"Image with role `frontier_snapshot {f.id}` (rank {rank}, path length "
        f"{f.path_length:.1f} m):"
        for rank, f in enumerate(shown, 1)
    ]

    null, none = {"type": "null"}, {"type": "array", "maxItems": 0}
    reason = _or_null({"type": "string", "maxLength": 400}) if debug else null

    def reply(judgement, name, masks, frontier, som_id):
        properties = {
            "schema_version": {"type": "string", "const": VERSION},
            "target_in_region": {"type": "string", "const": judgement},
            "mask_frontier_ids": masks,
            "next_action": {"type": "string", "const": name},
            "frontier_id": frontier,
            "object_som_id": som_id,
            "reason": reason,
        }
        return {"type": "object", "properties": properties, "required": list(properties),
                "additionalProperties": False}

    # Likely: no mask; explore one of the frontiers (none was supplied: null) or re-observe
    ids = [f.id for f in shown]
    replies = [reply("likely", "explore", none, _one_of(ids) if ids else null, null)]
    if reobservable:
        replies.append(reply("likely", "reobserve", none, null, _one_of(sorted(reobservable))))
    # Unlikely: one object per set of maskable frontiers, listed in rank order, that explores
    # one of the frontiers left unmasked (none is left: null)
    for chosen in range(2 ** len(maskable)):
        masks = [m for k, m in enumerate(maskable) if chosen >> k & 1]
        left = [i for i in ids if i not in masks]
        exactly = {
            "type": "array", "prefixItems": [{"type": "integer", "const": m} for m in masks],
            "items": False, "minItems": len(masks), "maxItems": len(masks),
        }
        replies.append(reply(
            "unlikely", "explore", exactly if masks else none,
            _one_of(left) if left else null, null,
        ))
    return SYSTEM, user, {"anyOf": replies}, headers


def interpret(reply, shown, maskable, reobservable):
    """The Decision of a reply (QwenClient.chat's dict) to a request with these frontier ids
    shown and maskable and these som_ids reobservable; None when the reply is not one the
    request allows: not the schema's object (cut off by the token limit), or, what the
    schema already rules out, masking or re-observing against its own judgement, exploring a
    frontier it masks, or exploring none while one is left unmasked."""
    if reply is None or reply.get("target_in_region") not in ("likely", "unlikely"):
        return None
    likely = reply["target_in_region"] == "likely"
    masks = tuple(dict.fromkeys(reply.get("mask_frontier_ids") or ()))
    frontier, som = reply.get("frontier_id"), reply.get("object_som_id")
    if likely and masks:
        return None
    if reply.get("next_action") == "reobserve":
        return Decision(likely, (), None, som) if likely and som in reobservable else None
    if reply.get("next_action") != "explore" or not set(masks) <= set(maskable):
        return None
    if frontier is None:
        named = set(masks) == set(shown)  # nothing supplied is left to name
    else:
        named = frontier in shown and frontier not in masks
    return Decision(likely, masks, frontier, None) if named else None
