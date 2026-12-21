from params import FINAL_RESULT, EXPL_RESULT


def is_goal_on_same_floor(goal, episode, height_tolerance=2.0):
    """
    Check if a goal is on the same floor as the episode start

    The goal center alone misjudges objects below the agent's floor height (rugs,
    carpets) or high up (blinds, books), so the goal also counts as on the same floor
    when any of its annotated view points is.

    Args:
        goal: Episode goal with position and view_points
        episode: Episode object containing start position
        height_tolerance (float): Max height difference to the start (default: 2.0m)

    Returns:
        int: 1 if on same floor, 0 otherwise
    """
    start_height = episode.start_position[1]
    heights = [goal.position[1]]
    heights += [vp.agent_state.position[1] for vp in goal.view_points or []]
    return int(any(abs(h - start_height) <= height_tolerance for h in heights))


def check_failure(
    episode, final_state, expl_result, count_steps, max_step, pass_object, near_object
):
    """
    Analyze and categorize navigation failure types

    This function provides comprehensive failure analysis by examining agent behavior,
    exploration results, and spatial relationships with target objects to determine
    the specific type of navigation failure that occurred.

    Args:
        episode: Navigation episode containing goals and environment info
        final_state: Final state when navigation ended
        expl_result: Exploration algorithm result
        count_steps (int): Number of steps taken
        max_step (int): Maximum allowed steps
        pass_object (bool): Whether agent passed near target object
        near_object (bool): Whether agent ended near target object

    Returns:
        str: Categorized failure type for analysis

    Failure Categories:
        - "infeasible": Target not reachable (different floor)
        - "false positive": Agent thinks it found object but wrong location
        - "false negative": Agent passed object but didn't detect it
        - "no frontier": No more explorable areas
        - "stepout feasible": Reached step limit but target was reachable
        - "stucking": Agent got stuck during navigation

    The planner stops an episode only with REACH_OBJECT, NO_FRONTIER or STUCKING. A SAFARI
    re-observe viewpoint (FINAL_RESULT.VIEWPOINT) never does, so a step-out or a stuck
    while heading to one is classified like one while exploring, and a frontier-exhaustion
    re-observe that ends without the target falls back to "no frontier".
    """

    if count_steps == max_step:
        step_out = True
    else:
        step_out = False

    failure = "unkonwn failure"
    is_feasible = 0
    for goal in episode.goals:
        is_feasible += is_goal_on_same_floor(goal=goal, episode=episode)

    # Agent and object are not on the same floor
    if not is_feasible:
        failure = "infeasible"

    else:
        # Active stop
        if not step_out and final_state != FINAL_RESULT.STUCKING:
            # No more frontiers
            if (
                final_state == FINAL_RESULT.NO_FRONTIER
                or expl_result == EXPL_RESULT.SEARCH_EXTREME
            ):
                if pass_object:
                    failure = "[no frontier] false negative"
                else:
                    failure = "no frontier"
            # Think found object but found wrong one
            elif final_state == FINAL_RESULT.REACH_OBJECT and not near_object:
                failure = "false positive"
            else:
                failure = "unknown failure (active stop)"
        # Passive stop
        else:
            # Happened to stop near object but didn't find object
            if near_object:
                failure = "stepout true negative"
            # Didn't stop near object
            else:
                if final_state == FINAL_RESULT.STUCKING:
                    if pass_object:
                        failure = "[stucking] false negative"
                    else:
                        failure = "stucking"
                # Previously passed by object
                else:
                    if pass_object:
                        failure = "[stepout] false negative"
                    # Didn't pass by object but on the same floor
                    else:
                        failure = "stepout feasible"

    return failure
