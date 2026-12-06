"""省电模式与动画降级核心模块。

修复后的六条领域规则：

1. 动画按省电开关：省电模式开启 -> 暂停动画；关闭 -> 恢复动画，
   动画启停只由省电开关决定。
2. 转场按系统设置：跟随系统「减弱动态效果」，开启后移除缩放/放大
   转场，统一使用淡入淡出。
3. 降级按显式提示：低电量视频降清晰度必须向用户展示显式提示，
   未确认提示前只展示提示、不实际降级，禁止静默降级。
4. 恢复按原帧率：退出省电模式时恢复设备原始帧率，不得一直卡在 30fps。
5. 后台按暂停刷新：应用进入后台后暂停周期性界面刷新，回到前台再恢复。
6. 功耗按状态监听：统一监听省电开关、电量、后台/前台状态变化，
   任一状态变化都联动重算整套策略。

模块内全部函数为纯函数、确定性执行，不依赖真实系统 API，
平台差异通过传入的状态字典模拟。
"""

from __future__ import annotations

import copy
import hashlib
import json

# 省电模式下的帧率上限（fps）
POWER_SAVER_FRAME_CAP = 30

# 前台周期性界面刷新间隔（秒）
FOREGROUND_REFRESH_INTERVAL = 2

# 触发视频清晰度降级的低电量阈值（百分比，含）
LOW_BATTERY_THRESHOLD = 20

# 状态/计划结构版本
STATE_SCHEMA = "powersave.state/v1"
PLAN_SCHEMA = "powersave.plan/v1"


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------

def _as_bool(value, default: bool = False) -> bool:
    """宽松地把输入解释为布尔值。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "enabled"}
    return default


def _as_int(value, default: int) -> int:
    """宽松地把输入解释为整数，失败时返回默认值。"""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except (TypeError, ValueError):
            return default
    return default


def _unwrap(raw):
    """剥开 load_powersave 等流水线环节的包装，取出内部载荷。"""
    if isinstance(raw, dict):
        if raw.get("schema") == STATE_SCHEMA and isinstance(raw.get("state"), dict):
            return raw["state"]
        if raw.get("schema") == PLAN_SCHEMA and isinstance(raw.get("plan"), dict):
            return raw["plan"]
    return raw


def normalize_state(raw) -> dict:
    """把任意输入归一化为完整的设备/应用状态字典。

    非字典输入（例如契约测试里传入的裸整数）被视为无信号的默认设备。
    """
    payload = _unwrap(raw)
    if not isinstance(payload, dict):
        payload = {}

    original_fps = _as_int(payload.get("original_fps"), 60)

    state = {
        # 省电模式开关
        "power_saver_enabled": _as_bool(payload.get("power_saver_enabled")),
        # 系统「减弱动态效果」设置
        "reduce_motion_enabled": _as_bool(payload.get("reduce_motion_enabled")),
        # 应用是否处于后台
        "app_backgrounded": _as_bool(payload.get("app_backgrounded")),
        # 电量百分比 0-100
        "battery_level": max(0, min(100, _as_int(payload.get("battery_level"), 100))),
        # 低电量阈值，可被调用方覆盖
        "low_battery_threshold": _as_int(
            payload.get("low_battery_threshold"), LOW_BATTERY_THRESHOLD
        ),
        # 设备原始帧率（退出省电模式后要恢复到它）
        "original_fps": max(1, original_fps),
        # 降级提示是否已向用户展示
        "degrade_hint_shown": _as_bool(payload.get("degrade_hint_shown")),
        # 用户是否显式确认/知悉降级提示
        "degrade_hint_acknowledged": _as_bool(payload.get("degrade_hint_acknowledged")),
        # 最近一次状态事件（供 state_listen / replay 使用）
        "event": payload.get("event"),
    }

    # 可选的「实际观测值」，validate_powersave 用它们发现真实行为与策略的偏差；
    # 不提供时校验只检查计划内部一致性。
    for observed_key in (
        "observed_animations_running",
        "observed_transition_type",
        "observed_refresh_interval",
        "observed_video_quality",
        "observed_silent_degrade",
        "observed_fps",
    ):
        if observed_key in payload:
            state[observed_key] = payload[observed_key]

    return state


def _coerce_plan(raw) -> dict:
    """把输入解释为一份执行计划；若输入是状态则现场构建计划。"""
    payload = _unwrap(raw)
    if isinstance(payload, dict) and payload.get("schema") == PLAN_SCHEMA:
        return copy.deepcopy(payload)
    return build_powersave(raw)


def _video_decision(state: dict) -> dict:
    """视频清晰度降级决策（规则 3：降级按显式提示）。"""
    low_battery = state["battery_level"] <= state["low_battery_threshold"]
    hint_required = bool(low_battery)

    if not low_battery:
        return {
            "degrade": False,
            "reason": "battery_ok",
            "hint_required": False,
            "hint_shown": False,
            "hint_acknowledged": False,
            "target_quality": "original",
            "action": "keep_quality",
            "message": "电量充足，保持原始清晰度。",
        }

    if not state["degrade_hint_shown"]:
        return {
            "degrade": False,
            "reason": "low_battery_awaiting_hint",
            "hint_required": True,
            "hint_shown": False,
            "hint_acknowledged": False,
            "target_quality": "original",
            "action": "show_hint",
            "message": "电量较低，建议降低视频清晰度以节省电量，请用户确认。",
        }

    if not state["degrade_hint_acknowledged"]:
        # 提示已展示但用户尚未确认：保持原清晰度，绝不静默降级
        return {
            "degrade": False,
            "reason": "hint_not_acknowledged",
            "hint_required": True,
            "hint_shown": True,
            "hint_acknowledged": False,
            "target_quality": "original",
            "action": "await_acknowledgement",
            "message": "已展示降级提示，等待用户确认，暂不降级。",
        }

    return {
        "degrade": True,
        "reason": "low_battery_user_acknowledged",
        "hint_required": True,
        "hint_shown": True,
        "hint_acknowledged": True,
        "target_quality": "lower",
        "action": "degrade_quality",
        "message": "用户已确认，视频清晰度已降低以节省电量。",
    }


def build_powersave(raw) -> dict:
    """根据设备状态构建整套省电执行计划（六条规则的汇总出口）。"""
    state = normalize_state(raw)

    # 规则 1：动画按省电开关
    animation = {
        "running": not state["power_saver_enabled"],
        "action": "pause_animations"
        if state["power_saver_enabled"]
        else "resume_animations",
        "reason": "power_saver_on"
        if state["power_saver_enabled"]
        else "power_saver_off",
    }

    # 规则 2：转场按系统设置（减弱动态效果 -> 去除缩放/放大，改淡入淡出）
    transition = {
        "type": "fade" if state["reduce_motion_enabled"] else "scale",
        "scale_enabled": not state["reduce_motion_enabled"],
        "action": "use_fade_transition"
        if state["reduce_motion_enabled"]
        else "use_scale_transition",
        "reason": "reduce_motion_on"
        if state["reduce_motion_enabled"]
        else "reduce_motion_off",
    }

    # 规则 4：恢复按原帧率（省电时封顶 30fps，关闭时恢复原始帧率）
    if state["power_saver_enabled"]:
        target_fps = min(state["original_fps"], POWER_SAVER_FRAME_CAP)
        fps_reason = "power_saver_cap"
    else:
        target_fps = state["original_fps"]
        fps_reason = "restore_original"
    frame_rate = {
        "target_fps": target_fps,
        "original_fps": state["original_fps"],
        "capped": state["power_saver_enabled"],
        "action": "cap_frame_rate"
        if state["power_saver_enabled"]
        else "restore_frame_rate",
        "reason": fps_reason,
    }

    # 规则 5：后台按暂停刷新
    background = {
        "refresh_paused": state["app_backgrounded"],
        "refresh_interval": None
        if state["app_backgrounded"]
        else FOREGROUND_REFRESH_INTERVAL,
        "action": "pause_refresh"
        if state["app_backgrounded"]
        else "resume_refresh",
        "reason": "app_in_background"
        if state["app_backgrounded"]
        else "app_in_foreground",
    }

    video = _video_decision(state)

    plan = {
        "schema": PLAN_SCHEMA,
        "power_saver_enabled": state["power_saver_enabled"],
        "reduce_motion_enabled": state["reduce_motion_enabled"],
        "app_backgrounded": state["app_backgrounded"],
        "battery_level": state["battery_level"],
        "animation": animation,
        "transition": transition,
        "frame_rate": frame_rate,
        "background_refresh": background,
        "video": video,
    }
    return plan


# ---------------------------------------------------------------------------
# 六个领域入口（对应六条修复规则）
# ---------------------------------------------------------------------------

def pws_animation_switch(raw) -> dict:
    """规则 1：动画按省电开关。

    省电模式开 -> 暂停动画；关 -> 恢复动画。动画状态只由省电开关决定。
    """
    state = normalize_state(raw)
    return {
        "rule": "animation_follows_power_saver",
        "power_saver_enabled": state["power_saver_enabled"],
        "animations_running": not state["power_saver_enabled"],
        "action": "pause_animations"
        if state["power_saver_enabled"]
        else "resume_animations",
    }


def pws_transition_setting(raw) -> dict:
    """规则 2：转场按系统设置。

    系统开启「减弱动态效果」时禁用缩放/放大转场，改用淡入淡出。
    """
    state = normalize_state(raw)
    return {
        "rule": "transition_follows_system_reduce_motion",
        "reduce_motion_enabled": state["reduce_motion_enabled"],
        "transition_type": "fade" if state["reduce_motion_enabled"] else "scale",
        "scale_animation_enabled": not state["reduce_motion_enabled"],
        "action": "use_fade_transition"
        if state["reduce_motion_enabled"]
        else "use_scale_transition",
    }


def pws_degrade_hint(raw) -> dict:
    """规则 3：降级按显式提示。

    低电量需要降清晰度时先展示显式提示；用户确认后才实际降级，
    任何情况下都不允许静默降级。
    """
    state = normalize_state(raw)
    decision = _video_decision(state)
    return {
        "rule": "degrade_requires_explicit_hint",
        "battery_level": state["battery_level"],
        "low_battery_threshold": state["low_battery_threshold"],
        **decision,
    }


def pws_frame_restore(raw) -> dict:
    """规则 4：恢复按原帧率。

    省电模式开启时帧率封顶 30fps；关闭时恢复到设备原始帧率，
    修复退出省电模式后一直卡在 30fps 的问题。
    """
    state = normalize_state(raw)
    if state["power_saver_enabled"]:
        target_fps = min(state["original_fps"], POWER_SAVER_FRAME_CAP)
        action = "cap_frame_rate"
        reason = "power_saver_cap"
    else:
        target_fps = state["original_fps"]
        action = "restore_frame_rate"
        reason = "restore_original"
    return {
        "rule": "frame_rate_restored_to_original",
        "power_saver_enabled": state["power_saver_enabled"],
        "original_fps": state["original_fps"],
        "target_fps": target_fps,
        "restored_to_original": (not state["power_saver_enabled"])
        and target_fps == state["original_fps"],
        "action": action,
        "reason": reason,
    }


def pws_background_pause(raw) -> dict:
    """规则 5：后台按暂停刷新。

    应用进入后台后暂停每 2 秒一次的界面刷新；回到前台恢复周期刷新。
    """
    state = normalize_state(raw)
    return {
        "rule": "background_pauses_refresh",
        "app_backgrounded": state["app_backgrounded"],
        "refresh_paused": state["app_backgrounded"],
        "refresh_interval": None
        if state["app_backgrounded"]
        else FOREGROUND_REFRESH_INTERVAL,
        "action": "pause_refresh"
        if state["app_backgrounded"]
        else "resume_refresh",
    }


def pws_state_listen(raw) -> dict:
    """规则 6：功耗按状态监听。

    声明对省电开关、电量、后台/前台三类状态变化的订阅，
    收到事件后联动重算整套省电策略。
    """
    state = normalize_state(raw)
    event = state.get("event")

    subscriptions = [
        {"event": "power_saver_changed", "source": "system_power_manager"},
        {"event": "battery_level_changed", "source": "system_battery_manager"},
        {"event": "app_background_state_changed", "source": "app_lifecycle"},
    ]

    next_state = state
    handled = None
    if event is not None:
        next_state, handled = _apply_event(state, event)

    return {
        "rule": "power_state_listener",
        "subscriptions": subscriptions,
        "last_event": event,
        "event_handled": handled,
        "state": {k: v for k, v in next_state.items() if not k.startswith("observed_")},
        "plan": build_powersave(next_state),
    }


# ---------------------------------------------------------------------------
# 流水线环节
# ---------------------------------------------------------------------------

def load_powersave(raw) -> dict:
    """加载并归一化输入，产出标准化状态记录。"""
    state = normalize_state(raw)
    source_type = type(raw).__name__
    if isinstance(raw, dict) and raw.get("schema") in {STATE_SCHEMA, PLAN_SCHEMA}:
        source_type = raw["schema"]
    return {
        "schema": STATE_SCHEMA,
        "source_type": source_type,
        "state": state,
    }


def render_powersave(raw) -> dict:
    """把执行计划渲染成用户/调用方可读的结构化描述。"""
    plan = _coerce_plan(raw)
    lines = [
        "省电模式：{0}".format("开启" if plan["power_saver_enabled"] else "关闭"),
        "动画：{0}".format(
            "暂停" if not plan["animation"]["running"] else "正常播放"
        ),
        "页面转场：{0}".format(
            "淡入淡出（已减弱动态效果）"
            if plan["transition"]["type"] == "fade"
            else "缩放转场"
        ),
        "帧率：{0}fps（原始 {1}fps）".format(
            plan["frame_rate"]["target_fps"], plan["frame_rate"]["original_fps"]
        ),
        "后台刷新：{0}".format(
            "已暂停"
            if plan["background_refresh"]["refresh_paused"]
            else "每 {0} 秒一次".format(plan["background_refresh"]["refresh_interval"])
        ),
        "视频清晰度：{0} —— {1}".format(
            plan["video"]["target_quality"], plan["video"]["message"]
        ),
    ]
    return {
        "schema": "powersave.render/v1",
        "plan_schema": plan["schema"],
        "lines": lines,
        "summary": " | ".join(lines),
        "visible_hints": [plan["video"]["message"]]
        if plan["video"]["hint_required"] and not plan["video"]["degrade"]
        else [],
    }


def validate_powersave(raw) -> dict:
    """校验真实观测行为与六条规则是否一致，并检查计划内部不变量。"""
    state = normalize_state(raw)
    plan = _coerce_plan(raw)
    errors = []

    # 规则 1：省电开启时动画必须暂停
    if "observed_animations_running" in state and state["power_saver_enabled"]:
        if _as_bool(state["observed_animations_running"]):
            errors.append("省电模式已开启但动画仍在运行（动画应按省电开关暂停）")

    # 规则 2：减弱动态效果开启时不得出现缩放/放大转场
    if "observed_transition_type" in state and state["reduce_motion_enabled"]:
        if state["observed_transition_type"] not in ("fade", "cross_fade"):
            errors.append("系统已开启减弱动态效果但仍使用缩放/放大转场")

    # 规则 3：禁止静默降级，且降级必须有显式提示
    video = plan["video"]
    if _as_bool(state.get("observed_silent_degrade")):
        errors.append("视频清晰度被静默降级，未向用户展示显式提示")
    if (
        "observed_video_quality" in state
        and state["observed_video_quality"] != "original"
        and not (video["hint_shown"] and video["hint_acknowledged"])
    ):
        errors.append("视频已降级但缺少用户确认的显式提示")

    # 规则 4：退出省电模式后帧率必须恢复原始值，不得卡在 30fps
    if "observed_fps" in state and not state["power_saver_enabled"]:
        if _as_int(state["observed_fps"], state["original_fps"]) < state["original_fps"]:
            errors.append("省电模式已关闭但帧率未恢复到原始帧率（仍被卡在低帧率）")

    # 规则 5：后台时周期刷新必须暂停
    if "observed_refresh_interval" in state and state["app_backgrounded"]:
        interval = state["observed_refresh_interval"]
        if interval is not None and interval is not False:
            errors.append("应用处于后台但仍在周期性刷新界面（应暂停刷新）")

    # 计划内部不变量
    if plan["frame_rate"]["target_fps"] > plan["frame_rate"]["original_fps"]:
        errors.append("计划目标帧率高于设备原始帧率")
    if (
        plan["power_saver_enabled"]
        and plan["frame_rate"]["target_fps"] > POWER_SAVER_FRAME_CAP
    ):
        errors.append("省电模式下目标帧率超过 30fps 上限")
    if plan["background_refresh"]["refresh_paused"] != plan["app_backgrounded"]:
        errors.append("后台刷新暂停状态与应用前后台状态不一致")
    if video["degrade"] and not (video["hint_shown"] and video["hint_acknowledged"]):
        errors.append("计划在缺少显式提示与用户确认的情况下执行了降级")

    return {
        "schema": "powersave.validation/v1",
        "valid": not errors,
        "errors": errors,
        "checked_rules": [
            "animation_follows_power_saver",
            "transition_follows_system_reduce_motion",
            "degrade_requires_explicit_hint",
            "frame_rate_restored_to_original",
            "background_pauses_refresh",
        ],
    }


def metrics_powersave(raw) -> dict:
    """估算当前策略各维度的功耗节省（启发式百分比）。"""
    plan = _coerce_plan(raw)

    animation_saved = 25 if plan["power_saver_enabled"] else 0
    frame_saved = 0
    if plan["power_saver_enabled"]:
        original = max(1, plan["frame_rate"]["original_fps"])
        target = max(1, plan["frame_rate"]["target_fps"])
        frame_saved = round(25 * (1 - target / original), 1)
    background_saved = 20 if plan["app_backgrounded"] else 0
    video_saved = 15 if plan["video"]["degrade"] else 0

    components = {
        "animation_pause": animation_saved,
        "frame_rate_cap": frame_saved,
        "background_refresh_pause": background_saved,
        "video_degrade": video_saved,
    }
    total = round(min(100.0, sum(components.values())), 1)
    return {
        "schema": "powersave.metrics/v1",
        "components": components,
        "estimated_saving_percent": total,
        "power_saver_enabled": plan["power_saver_enabled"],
        "app_backgrounded": plan["app_backgrounded"],
        "video_degraded": plan["video"]["degrade"],
    }


def audit_powersave(raw) -> dict:
    """生成确定性的审计轨迹，记录每条规则的决策与依据。"""
    plan = _coerce_plan(raw)
    entries = [
        {
            "rule": "animation_follows_power_saver",
            "action": plan["animation"]["action"],
            "reason": plan["animation"]["reason"],
        },
        {
            "rule": "transition_follows_system_reduce_motion",
            "action": plan["transition"]["action"],
            "reason": plan["transition"]["reason"],
            "detail": plan["transition"]["type"],
        },
        {
            "rule": "degrade_requires_explicit_hint",
            "action": plan["video"]["action"],
            "reason": plan["video"]["reason"],
            "detail": plan["video"]["message"],
        },
        {
            "rule": "frame_rate_restored_to_original",
            "action": plan["frame_rate"]["action"],
            "reason": plan["frame_rate"]["reason"],
            "detail": "{0}fps".format(plan["frame_rate"]["target_fps"]),
        },
        {
            "rule": "background_pauses_refresh",
            "action": plan["background_refresh"]["action"],
            "reason": plan["background_refresh"]["reason"],
        },
        {
            "rule": "power_state_listener",
            "action": "recompute_plan_on_state_change",
            "reason": "subscription_driven",
        },
    ]
    fingerprint = hashlib.sha256(
        json.dumps(entries, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return {
        "schema": "powersave.audit/v1",
        "entries": entries,
        "entry_count": len(entries),
        "fingerprint": fingerprint,
    }


def fallback_powersave(raw=None) -> dict:
    """异常/无效输入下的保守兜底：采用最省电且不打断用户的安全策略。"""
    reason = "invalid_input"
    payload = _unwrap(raw)
    if isinstance(payload, dict) and payload.get("error"):
        reason = str(payload["error"])

    safe_state = {
        "power_saver_enabled": True,
        "reduce_motion_enabled": True,
        "app_backgrounded": True,
        "battery_level": 0,
        "original_fps": POWER_SAVER_FRAME_CAP,
        "degrade_hint_shown": False,
        "degrade_hint_acknowledged": False,
    }
    plan = build_powersave(safe_state)
    plan["fallback"] = True
    plan["fallback_reason"] = reason
    return plan


def determinism_powersave(raw) -> dict:
    """验证同一输入多次构建的计划完全一致，并给出确定性指纹。"""
    first = build_powersave(raw)
    second = build_powersave(copy.deepcopy(raw) if isinstance(raw, dict) else raw)

    canonical = json.dumps(first, ensure_ascii=False, sort_keys=True)
    fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "schema": "powersave.determinism/v1",
        "deterministic": first == second,
        "fingerprint": fingerprint,
        "plan": first,
    }


# ---------------------------------------------------------------------------
# 事件回放
# ---------------------------------------------------------------------------

def _apply_event(state: dict, event):
    """把单个状态事件应用到状态上，返回 (新状态, 是否被识别处理)。"""
    next_state = copy.deepcopy(state)
    next_state["event"] = event

    if not isinstance(event, dict):
        return next_state, False

    event_type = event.get("type")
    value = event.get("value")

    if event_type == "power_saver_changed":
        next_state["power_saver_enabled"] = _as_bool(value)
    elif event_type == "battery_level_changed":
        next_state["battery_level"] = max(0, min(100, _as_int(value, next_state["battery_level"])))
    elif event_type == "app_background_state_changed":
        next_state["app_backgrounded"] = _as_bool(value)
    elif event_type == "reduce_motion_changed":
        next_state["reduce_motion_enabled"] = _as_bool(value)
    elif event_type == "degrade_hint_shown":
        next_state["degrade_hint_shown"] = _as_bool(value, True)
    elif event_type == "degrade_hint_acknowledged":
        next_state["degrade_hint_acknowledged"] = _as_bool(value, True)
    else:
        return next_state, False

    return next_state, True


def replay_powersave(raw) -> dict:
    """按顺序回放状态事件序列，逐事件重算计划，输出完整轨迹。"""
    payload = _unwrap(raw)
    if isinstance(payload, dict) and "events" in payload:
        initial = {k: v for k, v in payload.items() if k != "events"}
        events = payload["events"]
    elif isinstance(payload, (list, tuple)):
        initial = {}
        events = payload
    else:
        initial = payload if isinstance(payload, dict) else {}
        events = []

    state = normalize_state(initial)
    trace = []
    for index, event in enumerate(events):
        state, handled = _apply_event(state, event)
        trace.append(
            {
                "seq": index,
                "event": event,
                "handled": handled,
                "plan": build_powersave(state),
            }
        )

    return {
        "schema": "powersave.replay/v1",
        "event_count": len(events),
        "handled_count": sum(1 for item in trace if item["handled"]),
        "final_state": {k: v for k, v in state.items() if not k.startswith("observed_")},
        "final_plan": build_powersave(state),
        "trace": trace,
    }
