"""PLAN §5.5 common local knowledge: how Minecraft Java 1.16.5 obtains each allowed item, looked up per planner request.

Keys are the task target, the recent goal targets and items named in the validation feedback. The entries are their
ingredient/tool/facility closure, raw materials first, each with the carried count; a carried item is listed but not
expanded. Game rules only: no coordinates, seed, map, route, next-goal advice or feasibility verdict (DECISIONS
2026-11-16 #17). Recipes are `recipes.json`, tools `goals.TOOLS`, fuels `production.FUELS`: one source with the validator.
"""

import hashlib
import math
import re
from collections.abc import Sequence
from importlib.resources import files
from typing import Any

from .goals import LOGS, TOOLS, GoalError, _preconditions
from .production import FUELS, RECIPES, pick_recipe
from .schema import Goal, GoalOutcome, Observation

KNOWLEDGE_SOURCE = "Minecraft Java 1.16.5 rules: recipes.json, goals.TOOLS/LOGS (navigation.PICKS), production.FUELS"
# The lookup reads those modules too, so their files are part of the lock hash.
KNOWLEDGE_HASH = hashlib.sha256(b"".join(files("mc_diamond").joinpath(name).read_bytes() for name in (
    "knowledge.py", "recipes.json", "goals.py", "navigation.py", "production.py"))).hexdigest()
WOODS = [log.removesuffix("_log") for log in LOGS]
CRAFTED = {recipe["item"] for recipe in RECIPES}
ALIASES = {"diamond_ore": "diamond"}
MINED = {"cobblestone": "collect: mine stone or cobblestone blocks",
         "iron_ore": "collect: mine iron_ore blocks",
         "diamond": "mine_diamond: mine diamond_ore blocks, which generate only deep underground (y 1-16)"}
SMELT = (f"smelt iron_ore in a furnace with fuel: coal or charcoal ({FUELS['coal'] / 200:g} items each) "
         f"or any planks ({FUELS['oak_planks'] / 200:g} items each)")


def _wood(observation: Observation) -> str:
    """Carried wood, else the nearest remembered log, else oak: one wood keeps the recipes concrete."""
    stock = observation.inventory
    carried = [w for w in WOODS if stock.get(f"{w}_log", 0) or stock.get(f"{w}_planks", 0)]
    if carried:
        return max(carried, key=lambda w: stock.get(f"{w}_log", 0) + stock.get(f"{w}_planks", 0))
    logs = sorted((math.dist(c.position, observation.position), c.block) for c in observation.observed_map if c.block in LOGS)
    return logs[0][1].removesuffix("_log") if logs else "oak"


def _entry(item: str, wood: str, stock: dict[str, int]) -> tuple[dict[str, Any], list[str]]:
    held = stock.get(item, 0)
    if item in LOGS:
        return {"item": item, "held": held, "obtain": "collect by hand from log blocks; no tool needed"}, []
    if item in TOOLS:
        tools = TOOLS[item]
        tool = next((t for t in tools if stock.get(t, 0)), [t for t in tools if t in CRAFTED][-1])
        return {"item": item, "held": held, "obtain": MINED[item], "tool": tools}, [tool]
    if item == "iron_ingot":
        return {"item": item, "held": held, "obtain": SMELT, "needs": {"iron_ore": 1}, "facility": "furnace"}, ["iron_ore", "furnace"]
    recipe = pick_recipe(item, stock, f"{wood}_")
    return ({"item": item, "held": held, "obtain": "craft", "makes": recipe["count"], "needs": recipe["ingredients"],
             "needs_crafting_table": recipe["table"]}, [*recipe["ingredients"], *(["crafting_table"] if recipe["table"] else [])])


def _one_more(item: str, observation: Observation) -> dict[str, Any]:
    """The validator's verdict on a goal for one more `item` now: ready, or what it reports missing (#17 third step)."""
    kind = ("collect" if item in LOGS or item in {"cobblestone", "iron_ore"} else "mine_diamond" if item == "diamond"
            else "smelt" if item == "iron_ingot" else "craft")
    goal = Goal(goal_id="knowledge", kind=kind, target=item, quantity=observation.inventory.get(item, 0) + 1)  # type: ignore[arg-type]
    try:
        _preconditions(goal, observation)
    except GoalError as error:
        return {"missing": str(error)}
    return {"ready": True}


def lookup(observation: Observation, task: Goal, recent: Sequence[GoalOutcome], feedback: str | None) -> list[dict[str, Any]]:
    stock, wood = observation.inventory, _wood(observation)
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()

    def visit(item: str) -> None:
        item = ALIASES.get(item, item)
        if item in seen or not (item in LOGS or item in CRAFTED or item in TOOLS or item == "iron_ingot"):
            return
        seen.add(item)
        entry, needs = _entry(item, wood, stock)
        entry.update(_one_more(item, observation))
        if not stock.get(item, 0):
            for need in needs:
                visit(need)
        entries.append(entry)

    for key in [task.target, *(goal.target for goal in recent), *re.findall(r"[a-z_]+", feedback or "")]:
        visit(key)
    return entries
