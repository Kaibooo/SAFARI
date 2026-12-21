"""
Habitat ObjectNav Evaluation Script for HM3D and HM3D-OVON

This script evaluates object navigation performance using the Habitat simulator
on HM3D-v1, HM3D-v2 and HM3D-OVON val_unseen. It communicates with ROS for real-time planning and decision making, incorporates
vision-language models for object detection and image-text matching, and generates
comprehensive evaluation metrics.

Usage:
    # Run with HM3D-v1 dataset
    python habitat_evaluation.py --dataset hm3dv1

    # Run with HM3D-v2 dataset (default)
    python habitat_evaluation.py --dataset hm3dv2

    # Run with HM3D-OVON val_unseen split
    python habitat_evaluation.py --dataset ovon_val_unseen

    # Test specific episode
    python habitat_evaluation.py --dataset hm3dv2 test_epi_num=10

Author: Zager-Zhang
"""

# Standard library imports
import argparse
import gzip
import json
import os
import secrets
import signal
import threading
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

# Third-party library imports
from hydra import initialize, compose
import numpy as np
import rospy
from geometry_msgs.msg import PoseStamped
from omegaconf import DictConfig
from prettytable import PrettyTable
from sensor_msgs.msg import PointCloud2
from std_msgs.msg import (
    Int32,
    Int32MultiArray,
    Float32MultiArray,
    Float64,
)
import tqdm

# Habitat-related imports
import habitat
import imageio
from habitat.config.default import patch_config
from habitat.config.default_structured_configs import (
    CollisionsMeasurementConfig,
    FogOfWarConfig,
    TopDownMapMeasurementConfig,
)
from habitat.sims.habitat_simulator.actions import HabitatSimActions
from habitat.utils.visualizations.utils import (
    images_to_video,
    observations_to_image,
    overlay_frame,
)

# ROS message imports
from plan_env.msg import MultipleMasksWithConfidence

# Local project imports
from basic_utils.failure_check.count_files import count_files_in_directory
from basic_utils.failure_check.failure_check import (
    check_failure,
    is_goal_on_same_floor,
)
from basic_utils.object_point_cloud_utils.object_point_cloud import (
    get_object_point_cloud,
)
from basic_utils.record_episode.read_record import read_record
from basic_utils.record_episode.write_record import write_record
from habitat2ros import habitat_publisher
from llm.answer_reader.answer_reader import read_answer
from params import HABITAT_STATE, ROS_STATE, ACTION, RESULT_TYPES
from vlm.Labels import HM3D_ID_TO_NAME
from vlm.utils.get_itm_message import get_itm_message_cosine
from vlm.utils.get_object_utils import get_object


# The planner republishes each action until Habitat acknowledges it with ACTION_EXEC, so
# stale copies of an executed action can still arrive; actions are counted and a waiter
# only takes one that arrives after it starts waiting.
plan_action_condition = threading.Condition()
latest_plan_action = None
latest_plan_action_seq = 0

# Last (run_id, seq, state) acknowledged by the planner
state_ack_condition = threading.Condition()
latest_state_ack = None


def wait_for_action(timeout):
    """Return the first planned action received after this call, or None on timeout."""
    deadline = time.time() + timeout
    with plan_action_condition:
        start_seq = latest_plan_action_seq
        while latest_plan_action_seq == start_seq:
            remaining = deadline - time.time()
            if remaining <= 0 or rospy.is_shutdown():
                return None
            plan_action_condition.wait(remaining)
        return latest_plan_action


def wait_for_state_ack(ack, timeout):
    deadline = time.time() + timeout
    with state_ack_condition:
        while latest_state_ack != ack:
            remaining = deadline - time.time()
            if remaining <= 0 or rospy.is_shutdown():
                return False
            state_ack_condition.wait(remaining)
        return True


def publish_state_until_ack(publisher, run_id, seq, state):
    """Publish a Habitat state until the planner acknowledges it.

    A single message can be lost, e.g. when the planner re-creates its publishers and
    subscribers at the episode reset; the planner uses (run_id, seq) to ignore repeats.
    """
    msg = Int32MultiArray()
    msg.data = [run_id, seq, state]
    last_wait_log = time.time()
    while not rospy.is_shutdown():
        publisher.publish(msg)
        if wait_for_state_ack((run_id, seq, state), timeout=0.2):
            return
        if time.time() - last_wait_log > 2.0:
            print(f"Waiting for ROS to acknowledge Habitat state {state}...")
            last_wait_log = time.time()
        rospy.sleep(0.05)


def publish_float64(publisher, data):
    msg = Float64()
    msg.data = data
    publisher.publish(msg)


def publish_int32_array(publisher, data_list):
    msg = Int32MultiArray()
    msg.data = data_list
    publisher.publish(msg)


def publish_float32_array(publisher, data_list):
    msg = Float32MultiArray()
    msg.data = data_list
    publisher.publish(msg)


def timed(function, *args):
    """function(*args) and the seconds it took."""
    start = time.time()
    result = function(*args)
    return result, time.time() - start


def signal_handler(sig, frame):
    """Handle Ctrl+C signal for graceful shutdown"""
    print("Ctrl+C detected! Shutting down...")
    rospy.signal_shutdown("Manual shutdown")
    os._exit(0)


def transform_rgb_bgr(image):
    """Convert RGB image to BGR format"""
    return image[:, :, [2, 1, 0]]


def load_category_mapping(cfg: DictConfig):
    """Load task category mapping from the dataset's episode file."""
    data_path = cfg.habitat.dataset.data_path.format(split=cfg.habitat.dataset.split)
    # OVON categories are open-vocabulary names used as-is
    if "datasets/ovon" in data_path:
        return {}, {}

    with gzip.open(data_path, "rt", encoding="utf-8") as f:
        val_data = json.load(f)

    category_to_coco = val_data.get("category_to_task_category_id", {})
    id_to_name = {
        idx: HM3D_ID_TO_NAME[idx]
        for idx in range(min(len(HM3D_ID_TO_NAME), len(category_to_coco)))
    }
    return category_to_coco, id_to_name


def scene_name(scene_id):
    return os.path.basename(scene_id).split(".")[0]


def episode_signature(episode):
    return (
        episode.scene_id,
        episode.episode_id,
        episode.object_category,
        tuple(episode.start_position),
    )


def index_episodes(episodes):
    """Name each episode <scene>:<index among the scene's episodes in dataset order>.

    HM3D ObjectNav episode ids repeat within a scene, so they do not identify episodes.
    """
    counts = Counter()
    keys = {}
    for episode in episodes:
        scene = scene_name(episode.scene_id)
        keys[episode_signature(episode)] = f"{scene}:{counts[scene]}"
        counts[scene] += 1
    return keys


def select_episodes(dataset, episode_list_path):
    """Keep the episodes named in the list file (one key per line, # comments), in list order."""
    with open(episode_list_path) as f:
        wanted = [line.split("#")[0].strip() for line in f]
    wanted = [key for key in wanted if key]
    keys = index_episodes(dataset.episodes)
    by_key = {keys[episode_signature(e)]: e for e in dataset.episodes}
    missing = [key for key in wanted if key not in by_key]
    if missing:
        raise ValueError(f"Episodes not in dataset: {missing}")
    dataset.episodes = [by_key[key] for key in wanted]


def publish_observations(event):
    """Timer callback to publish the reset observation and trigger messages.

    The reset observation is republished under one stamp, and the planner applies it once.
    """
    global msg_observations, reset_stamp, reset_semantics, fusion_threshold
    global ros_pub, trigger_pub, confidence_threshold_pub, cld_with_score_pub
    tmp = deepcopy(msg_observations)
    ros_pub.habitat_publish_ros_topic(tmp, ros_time=reset_stamp)
    cld_with_score_pub.publish(reset_semantics)
    publish_float64(confidence_threshold_pub, fusion_threshold)
    trigger = PoseStamped()
    trigger_pub.publish(trigger)


def ros_action_callback(msg):
    global latest_plan_action, latest_plan_action_seq
    with plan_action_condition:
        latest_plan_action = msg.data
        latest_plan_action_seq += 1
        plan_action_condition.notify_all()


def ros_state_ack_callback(msg):
    global latest_state_ack
    with state_ack_condition:
        latest_state_ack = tuple(msg.data)
        state_ack_condition.notify_all()


def ros_state_callback(msg):
    global ros_state
    ros_state = msg.data


def ros_final_state_callback(msg):
    global final_state
    final_state = msg.data


def ros_expl_result_callback(msg):
    global expl_result
    expl_result = msg.data


def _parse_dataset_arg():
    """Parse CLI to choose dataset and capture remaining Hydra overrides."""
    parser = argparse.ArgumentParser(
        description="Habitat ObjectNav Evaluation", add_help=True
    )
    parser.add_argument(
        "--dataset",
        type=str,
        choices=["hm3dv1", "hm3dv2", "ovon_val_unseen"],
        default="hm3dv2",
        help="Choose dataset: hm3dv1, hm3dv2 or ovon_val_unseen (default: hm3dv2)",
    )
    # Keep unknown so users can still pass Hydra-style overrides (e.g., key=value)
    args, unknown = parser.parse_known_args()
    return args.dataset, unknown


def main(cfg: DictConfig, dataset_name: str) -> None:
    global msg_observations, reset_stamp, reset_semantics, ros_state, fusion_threshold
    global ros_pub, trigger_pub, obj_point_cloud_pub, confidence_threshold_pub
    global cld_with_score_pub
    global final_state, expl_result

    start_time = time.time()

    final_state = -1
    expl_result = -1
    result_list = [0] * len(RESULT_TYPES)

    cfg = patch_config(cfg)
    category_to_coco, id_to_name = load_category_mapping(cfg)

    # Extract configuration parameters
    video_output_path = cfg.video_output_path.format(split=cfg.habitat.dataset.split)
    need_video = cfg.need_video
    record_file_path = os.path.join(video_output_path, cfg.record_file_name)
    continue_path = os.path.join(video_output_path, cfg.continue_file_name)
    max_episode_steps = cfg.habitat.environment.max_episode_steps
    success_distance = cfg.habitat.task.measurements.success.success_distance

    llm_cfg = cfg.llm
    llm_client = llm_cfg.llm_client
    llm_answer_path = llm_cfg.llm_answer_path
    llm_response_path = llm_cfg.llm_response_path

    # Single test parameters
    env_num_once = cfg.test_epi_num  # Which episode to test for single run
    flag_once = env_num_once != -1  # Whether to run single test

    # Create directories if they don't exist
    os.makedirs(os.path.dirname(llm_answer_path), exist_ok=True)
    os.makedirs(video_output_path, exist_ok=True)

    # Add top_down_map and collisions visualization
    with habitat.config.read_write(cfg):
        cfg.habitat.task.measurements.update(
            {
                "top_down_map": TopDownMapMeasurementConfig(
                    map_padding=3,
                    map_resolution=256,
                    draw_source=True,
                    draw_border=True,
                    draw_shortest_path=True,
                    draw_view_points=True,
                    draw_goal_positions=True,
                    draw_goal_aabbs=False,
                    fog_of_war=FogOfWarConfig(
                        draw=True,
                        visibility_dist=5.0,
                        fov=79,
                    ),
                ),
                "collisions": CollisionsMeasurementConfig(),
            }
        )

    dataset = habitat.make_dataset(cfg.habitat.dataset.type, config=cfg.habitat.dataset)
    episode_keys = index_episodes(dataset.episodes)
    if cfg.episode_list:
        select_episodes(dataset, cfg.episode_list)
    env = habitat.Env(cfg, dataset)
    print("Environment creation successful")
    # off is the ApexNav+SAM3 baseline and runs none of it
    safari = None
    if cfg.safari.mode != "off":
        from safari.runtime import Safari

        safari = Safari(cfg.safari.mode, cfg, video_output_path, need_video, env.sim)
    # The model requests of a step's frame (ITM, target detection, SAFARI's vocabulary)
    model_requests = ThreadPoolExecutor(max_workers=3)
    # One JSON line per finished episode
    episode_summary_path = os.path.join(video_output_path, "episodes.jsonl")
    number_of_episodes = env.number_of_episodes

    # Read previous records and set initial values
    (
        num_total,
        num_success,
        spl_all,
        soft_spl_all,
        distance_to_goal_all,
        distance_to_goal_reward_all,
        last_time,
    ) = read_record(continue_path, flag_once)

    if num_total >= number_of_episodes:
        raise ValueError("Already finished all episodes.")

    pbar = tqdm.tqdm(total=env.number_of_episodes)

    env_count = num_total if not flag_once else env_num_once
    while env_count:
        pbar.update()
        env.current_episode = next(env.episode_iterator)
        env_count -= 1

    # Initialize ROS publishers, subscribers, and timers
    obj_point_cloud_pub = rospy.Publisher(
        "habitat/object_point_cloud", PointCloud2, queue_size=10
    )
    ros_pub = habitat_publisher.ROSPublisher()
    rospy.Subscriber("/habitat/plan_action", Int32, ros_action_callback, queue_size=10)
    rospy.Subscriber("/ros/state", Int32, ros_state_callback, queue_size=10)
    rospy.Subscriber("/ros/expl_state", Int32, ros_final_state_callback, queue_size=10)
    rospy.Subscriber("/ros/expl_result", Int32, ros_expl_result_callback, queue_size=10)
    rospy.Subscriber(
        "/ros/habitat_state_ack", Int32MultiArray, ros_state_ack_callback, queue_size=10
    )
    state_seq_pub = rospy.Publisher(
        "/habitat/state_seq", Int32MultiArray, queue_size=10
    )
    trigger_pub = rospy.Publisher("/move_base_simple/goal", PoseStamped, queue_size=10)
    confidence_threshold_pub = rospy.Publisher(
        "/detector/confidence_threshold", Float64, queue_size=10
    )
    # ITM score and detections of a frame, stamped like its depth image and poses
    cld_with_score_pub = rospy.Publisher(
        "/detector/clouds_with_scores", MultipleMasksWithConfidence, queue_size=10
    )
    progress_pub = rospy.Publisher("/habitat/progress", Int32MultiArray, queue_size=10)
    record_pub = rospy.Publisher("/habitat/record", Float32MultiArray, queue_size=10)
    # Distinguishes this process from earlier ones talking to the same planner node
    habitat_state_run_id = secrets.randbelow(0x7FFFFFFF) + 1
    habitat_state_seq = 0

    for epi in range(number_of_episodes - num_total):
        # Publish progress information
        publish_int32_array(progress_pub, [num_total, number_of_episodes])

        if flag_once:
            while env_count:
                env.current_episode = next(env.episode_iterator)
                env_count -= 1

        # Initialize episode variables
        episode_start_time = time.time()
        # Of the requests made together on a step's frame: the time the ITM and the target
        # detection requests took, and the time until all had answered
        itm_seconds = 0.0
        detect_seconds = 0.0
        model_seconds = 0.0
        pass_object = 0.0
        near_object = 0.0
        cld_with_score_msg = MultipleMasksWithConfidence()
        count_steps = 0
        # Executed Habitat actions, for step-by-step comparison of runs
        actions = []

        camera_pitch = 0.0
        observations = env.reset()
        # The planner reports its final state and exploration result only while it plans;
        # clear the previous episode's values (including ones delivered during the reset)
        # so an episode the planner never plans in is not classified by them
        final_state = -1
        expl_result = -1
        observations["camera_pitch"] = camera_pitch
        msg_observations = deepcopy(observations)
        del observations["camera_pitch"]
        # The reset frame has no ITM score or detections
        reset_stamp = rospy.Time.now()
        reset_semantics = MultipleMasksWithConfidence()
        reset_semantics.header.stamp = reset_stamp
        reset_semantics.itm_score = float("nan")
        label = env.current_episode.object_category

        # Convert object category to coco name format
        if label in category_to_coco:
            coco_id = category_to_coco[label]
            label = id_to_name.get(coco_id, label)

        # Get target-related room and fusion threshold from the LLM answer; its similar
        # objects are not used since detection queries the target only
        _, room, fusion_threshold = read_answer(
            llm_answer_path, llm_response_path, label, llm_client
        )

        if safari is not None:
            safari.start_episode(
                episode_keys[episode_signature(env.current_episode)], label, reset_stamp
            )
            if need_video:
                # For pictures of the episode: where it starts and where
                # its goal objects are, in the simulator's frame
                episode = env.current_episode
                with open(os.path.join(safari.dir, "episode.json"), "w") as f:
                    json.dump(
                        {
                            "start_position": [float(v) for v in episode.start_position],
                            "start_rotation": [float(v) for v in episode.start_rotation],
                            "goals": [[float(v) for v in goal.position] for goal in episode.goals],
                        },
                        f,
                    )

        # Initialize video frame collection
        vis_frames = []
        info = env.get_metrics()
        if need_video:
            frame = observations_to_image(observations, info)
            info.pop("top_down_map")
            frame = overlay_frame(frame, info)
            vis_frames = [frame]

        # Start publishing basic information and trigger messages
        pub_timer = rospy.Timer(rospy.Duration(0.25), publish_observations)

        print("Agent is waiting in the environment!!!")

        # Wait for ROS system to be ready
        rate = rospy.Rate(10)
        ros_state = ROS_STATE.INIT
        while ros_state == ROS_STATE.INIT or ros_state == ROS_STATE.WAIT_TRIGGER:
            if ros_state == ROS_STATE.INIT:
                print("Waiting for ROS to get odometry...")
            elif ros_state == ROS_STATE.WAIT_TRIGGER:
                print("Waiting for ROS trigger...")
            rate.sleep()

        # Stop timer publishing when starting action execution
        pub_timer.shutdown()

        print("Agent is ready to go!!!!")

        rate = rospy.Rate(10)
        while not rospy.is_shutdown() and not env.episode_over:
            # Skip episode if target is not on the same floor
            is_feasible = 0
            for goal in env.current_episode.goals:
                is_feasible += is_goal_on_same_floor(
                    goal=goal, episode=env.current_episode
                )
            if not is_feasible:
                break

            # Parse action from decision system
            action = None
            planned_action = wait_for_action(timeout=0.1)
            if planned_action is not None:
                if count_steps == max_episode_steps - 1:
                    planned_action = ACTION.STOP

                if planned_action == ACTION.MOVE_FORWARD:
                    action = HabitatSimActions.move_forward
                elif planned_action == ACTION.TURN_LEFT:
                    action = HabitatSimActions.turn_left
                elif planned_action == ACTION.TURN_RIGHT:
                    action = HabitatSimActions.turn_right
                elif planned_action == ACTION.TURN_DOWN:
                    action = HabitatSimActions.look_down
                    camera_pitch = camera_pitch - np.pi / 6.0
                elif planned_action == ACTION.TURN_UP:
                    action = HabitatSimActions.look_up
                    camera_pitch = camera_pitch + np.pi / 6.0
                elif planned_action == ACTION.STOP:
                    action = HabitatSimActions.stop

            if action is None:
                continue

            count_steps += 1
            actions.append(action)
            print(f"\n--------------Step: {count_steps}--------------")
            print(f"Finding [{label}]; Action: {action};")

            # Notify ROS system that action execution is starting
            habitat_state_seq += 1
            publish_state_until_ack(
                state_seq_pub,
                habitat_state_run_id,
                habitat_state_seq,
                HABITAT_STATE.ACTION_EXEC,
            )

            observations = env.step(action)

            # The ITM cosine similarity score, the target detections and SAFARI's vocabulary
            # detections are separate requests on the frame (before detections are drawn on
            # it): made together
            rgb = observations["rgb"]
            t_model = time.time()
            itm_request = model_requests.submit(
                timed, get_itm_message_cosine, rgb, label, room
            )
            detect_request = model_requests.submit(timed, get_object, label, rgb)
            if safari is not None:
                vocabulary_request = model_requests.submit(
                    safari.detect,
                    rgb,
                    action == HabitatSimActions.move_forward,
                    camera_pitch,
                )
                vocabulary_result = vocabulary_request.result()
            cosine, seconds = itm_request.result()
            itm_seconds += seconds
            (
                observations["rgb"],
                score_list,
                object_masks_list,
                label_list,
            ), seconds = detect_request.result()
            detect_seconds += seconds
            model_seconds += time.time() - t_model
            print(f"Target related room: {room}")
            print(f"ITM cosine similarity: {cosine:.3f}")

            # One stamp for every message of this observation; the planner plans on it once
            # all of them have been applied
            ros_observation_time = rospy.Time.now()

            # Publish habitat observations to ROS
            observations["camera_pitch"] = camera_pitch
            msg_observations = deepcopy(observations)
            del observations["camera_pitch"]
            ros_pub.habitat_publish_ros_topic(
                msg_observations, ros_time=ros_observation_time
            )

            # Generate and publish object point clouds
            obj_point_cloud_list = get_object_point_cloud(
                cfg, observations, object_masks_list
            )

            # Publish the ITM score and detections
            cld_with_score_msg.header.stamp = ros_observation_time
            cld_with_score_msg.itm_score = cosine
            cld_with_score_msg.point_clouds = obj_point_cloud_list
            cld_with_score_msg.confidence_scores = score_list
            cld_with_score_msg.label_indices = label_list
            cld_with_score_pub.publish(cld_with_score_msg)

            if safari is not None:
                safari.step(
                    count_steps,
                    rgb,
                    observations,
                    camera_pitch,
                    vocabulary_result,
                    ros_observation_time,
                )

            # Generate video frame
            info = env.get_metrics()
            if need_video:
                frame = observations_to_image(observations, info)
                info.pop("top_down_map")
                frame = overlay_frame(frame, info)
                vis_frames.append(frame)

            # Track if agent has passed close to the target
            distance_to_goal = info["distance_to_goal"]
            if distance_to_goal <= success_distance and pass_object == 0:
                pass_object = 1

            # Notify ROS system that action execution is complete
            habitat_state_seq += 1
            publish_state_until_ack(
                state_seq_pub,
                habitat_state_run_id,
                habitat_state_seq,
                HABITAT_STATE.ACTION_FINISH,
            )
            rate.sleep()

        # SAFARI's episode summary needs the planner's map, which EPISODE_FINISH resets
        if safari is not None:
            safari_summary = safari.finish_episode(count_steps)

        # Notify ROS system that current episode evaluation is complete
        habitat_state_seq += 1
        publish_state_until_ack(
            state_seq_pub,
            habitat_state_run_id,
            habitat_state_seq,
            HABITAT_STATE.EPISODE_FINISH,
        )

        # Collect evaluation metrics
        info = env.get_metrics()
        spl = info["spl"]
        soft_spl = info["soft_spl"]
        distance_to_goal = info["distance_to_goal"]
        distance_to_goal_reward = info["distance_to_goal_reward"]
        success = info["success"]

        # Check if agent got close to the target object
        if distance_to_goal <= success_distance:
            near_object = 1

        # Determine episode result
        if success == 1:
            num_success += 1
            result_text = "success"
        else:
            result_text = check_failure(
                env.current_episode,
                final_state,
                expl_result,
                count_steps,
                max_episode_steps,
                pass_object,
                near_object,
            )

        # Update cumulative statistics
        num_total += 1
        spl_all += spl
        soft_spl_all += soft_spl
        distance_to_goal_all += distance_to_goal
        distance_to_goal_reward_all += distance_to_goal_reward

        # Generate video file
        scene_id = env.current_episode.scene_id
        episode_id = env.current_episode.episode_id
        video_name = f"{os.path.basename(scene_id)}_{episode_id}"
        time_spend = time.time() - start_time + last_time

        img2video_output_path = os.path.join(video_output_path, result_text)

        if flag_once:
            img2video_output_path = "videos"
            video_name = "video_once"

        if need_video:
            images_to_video(
                vis_frames, img2video_output_path, video_name, fps=6, quality=9
            )
            # The last frame shows the whole trajectory on the top-down map
            imageio.imwrite(
                os.path.join(img2video_output_path, f"{video_name}.png"), vis_frames[-1]
            )
        vis_frames.clear()

        with open(episode_summary_path, "a") as f:
            summary = {
                "dataset": dataset_name,
                "scene": scene_name(scene_id),
                "episode": episode_keys[episode_signature(env.current_episode)],
                "episode_id": episode_id,
                "target": label,
                "success": int(success),
                "spl": float(spl),
                "soft_spl": float(soft_spl),
                "distance_to_goal": float(distance_to_goal),
                "steps": count_steps,
                "failure": result_text,
                "final_state": final_state,
                "expl_result": expl_result,
                "seconds": round(time.time() - episode_start_time, 2),
                "itm_seconds": round(itm_seconds, 2),
                "detect_seconds": round(detect_seconds, 2),
                "model_seconds": round(model_seconds, 2),
                # One digit per step: HabitatSimActions (0 stop, 1 forward, 2 left,
                # 3 right, 4 look up, 5 look down)
                "actions": "".join(str(a) for a in actions),
            }
            if safari is not None:
                summary["safari"] = safari_summary
            f.write(json.dumps(summary) + "\n")

        # Display average performance metrics
        table1 = PrettyTable(["Metric", "Average"])
        table1.add_row(["Average Success", f"{num_success/num_total * 100:.2f}%"])
        table1.add_row(["Average SPL", f"{spl_all/num_total * 100:.2f}%"])
        table1.add_row(["Average Soft SPL", f"{soft_spl_all/num_total * 100:.2f}%"])
        table1.add_row(
            ["Average Distance to Goal", f"{distance_to_goal_all/num_total:.4f}"]
        )
        print(table1)
        print(f"Episode {num_total} data written to {record_file_path}")
        print(f"Result: {result_text}")

        # Display total performance metrics
        table2 = PrettyTable(["Metric", "Total"])
        table2.add_row(["Total Success", f"{num_success}"])
        table2.add_row(["Total SPL", f"{spl_all:.2f}"])
        table2.add_row(["Total Soft SPL", f"{soft_spl_all:.2f}"])
        table2.add_row(["Total Distance to Goal", f"{distance_to_goal_all:.4f}"])

        if flag_once:
            break

        # Write results to record file
        write_record(
            scene_id,
            episode_id,
            table1,
            result_text,
            label,
            num_total,
            time_spend,
            record_file_path,
        )

        # Write results to continue file
        write_record(
            scene_id,
            episode_id,
            table2,
            result_text,
            label,
            num_total,
            time_spend,
            continue_path,
        )

        # Count files in each result category folder
        for i in range(len(RESULT_TYPES)):
            folder = RESULT_TYPES[i]  # Get current category (folder name)
            folder_path = os.path.join(video_output_path, folder)  # Build folder path
            file_count = count_files_in_directory(folder_path)  # Count files in folder
            result_list[i] = file_count

        # Publish comprehensive record data
        record_data = [
            num_success / num_total * 100,
            spl_all / num_total * 100,
            soft_spl_all / num_total * 100,
            distance_to_goal_all / num_total,
        ]
        record_data.extend(result_list)
        publish_float32_array(record_pub, record_data)

        pbar.update()
        # The episode iterator does not cycle; stop after the last episode
        if num_total < number_of_episodes:
            env.current_episode = next(env.episode_iterator)
            rospy.sleep(0.1)  # wait a moment

    env.close()
    pbar.close()


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal_handler)
    rospy.init_node("habitat_eval_node", anonymous=True)

    try:
        dataset, overrides = _parse_dataset_arg()
        cfg_name = f"habitat_eval_{dataset}"
        # Compose the chosen config and pass through extra Hydra overrides
        with initialize(version_base=None, config_path="config"):
            cfg = compose(config_name=cfg_name, overrides=overrides)
        main(cfg, dataset)
    except Exception as e:
        print(f"Unexpected error occurred: {e}")
        traceback.print_exc()
        rospy.signal_shutdown("Shutdown due to error")
        os._exit(1)
