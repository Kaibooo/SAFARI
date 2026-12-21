"""Controlled category list queried on every frame and interchangeable labels."""

# Category -> SAM3 prompt
PROMPT = {
    "bed": "bed", "sofa": "sofa", "chair": "chair", "table": "table", "desk": "desk",
    "bookshelf": "bookshelf", "cabinet": "cabinet", "dresser": "dresser", "counter": "counter",
    "refrigerator": "refrigerator or fridge", "sink": "sink or washbasin",
    "oven/stove": "oven, stove, or kitchen range", "microwave": "microwave or microwave oven",
    "nightstand": "nightstand", "wardrobe": "wardrobe", "toilet": "toilet", "shower": "shower",
    "bathtub": "bathtub", "television": "television",
}
NAMES, PROMPTS = tuple(PROMPT), tuple(PROMPT.values())

# Labels the detector confuses on one physical object; "same category" below
# always includes these
INTERCHANGEABLE = (
    frozenset({"desk", "table"}),
    frozenset({"cabinet", "dresser", "wardrobe", "nightstand"}),
    frozenset({"bookshelf", "cabinet"}),
)


def compatible(a, b):
    return a == b or any(a in group and b in group for group in INTERCHANGEABLE)


# Other names a target may go by for a category, besides the alternatives in its prompt
_SYNONYMS = {
    "bed": ("bed frame", "bedframe"),
    "sofa": ("couch",),
    "chair": ("armchair", "dining chair", "office chair"),
    "table": ("dining table", "coffee table"),
    "bookshelf": ("bookcase",),
    "counter": ("countertop", "kitchen counter"),
    "nightstand": ("bedside table",),
    "toilet": ("toilet bowl", "commode"),
    "television": ("tv", "tv monitor", "television screen"),
}


def _names(category):
    alternatives = PROMPT[category].replace(", or ", ", ").replace(" or ", ", ").split(", ")
    return {category, *alternatives, *_SYNONYMS.get(category, ())}


def target_categories(target):
    """The categories that name the target itself: `target` (the evaluation's label, names
    separated by '|') is the category's name, an alternative of its prompt or a synonym."""
    wanted = {" ".join(name.replace("_", " ").lower().split()) for name in target.split("|")}
    return frozenset(category for category in NAMES if wanted & _names(category))
