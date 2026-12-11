"""Source-backed C.U.T.Y. team-project evidence and idempotent profile upsert."""
from __future__ import annotations

import re
from copy import deepcopy
from typing import Any
from urllib.parse import urlsplit


CUTY_REPOSITORY_URL = "https://github.com/santi-bnt/C.U.T.Y"
CUTY_PROJECT: dict[str, Any] = {
    "name": "C.U.T.Y. - Companion Unit That Yaps",
    "short_name": "C.U.T.Y.",
    "description": (
        "Team-developed desk companion robot combining Raspberry Pi 5 voice and vision software, "
        "STM32F401 FreeRTOS motion firmware, and a KiCad carrier-board design."
    ),
    "category": "Robotics / Embedded Systems / Computer Vision / Signal Processing",
    "project_type": "Team project",
    "ownership_scope": "Team project; public repository lists Santiago on the team but does not assign subsystem ownership by person.",
    "evidence_status": "repository verified",
    "evidence_source": "Current public GitHub repository at 727fc0ebeb838fcc30cd343a6c228d6f5caf996f",
    "technologies": [
        "C", "Python", "React", "React Three Fiber", "TypeScript", "Vite", "OpenCV", "YuNet",
        "Haar Cascade", "Gemini Live API", "FreeRTOS", "CMSIS-RTOS2",
        "STM32F401", "UART", "UART V2", "PWM", "FIR Filters", "EMA",
        "KiCad", "Raspberry Pi 5",
    ],
    "bullets": [
        "Integrated team-developed Raspberry Pi 5 voice and vision software with an STM32F401 FreeRTOS motion controller through versioned UART V2.",
        "Implemented team firmware with interrupt-driven USART2, bounded trajectories, heartbeat and latched-safety handling, and profile-gated PWM for three active axes.",
        "Developed team software for YuNet/Haar face tracking with EMA smoothing and animated gaze behavior.",
    ],
    "role_bullets": {
        "embedded": [
            "Implemented team STM32F401 firmware with FreeRTOS/CMSIS-RTOS2, interrupt-driven USART2, UART V2 framing, bounded trajectories, heartbeat monitoring, and latched safety states.",
            "Implemented a team firmware path with five-tap FIR filtering for HEAD_PAN and profile-gated PWM on three active axes.",
            "Tested team parser, trajectories, safety logic, calibration, and RTOS adapter in automated host tests.",
        ],
        "robotics": [
            "Integrated team Raspberry Pi 5 voice and vision software with an STM32F401 FreeRTOS controller through a guarded UART V2 bridge.",
            "Implemented team OpenCV YuNet/Haar face tracking with EMA smoothing and an opt-in face-follow software path.",
            "Designed team motion software for three normalized axes with bounded trajectories and profile-gated PWM.",
        ],
        "software": [
            "Integrated team Raspberry Pi 5 software for Gemini Live conversation, OpenCV camera tracking, local process communication, motion gating, and UART V2.",
            "Designed team software boundaries across Python services, portable C protocol modules, an STM32 HAL/FreeRTOS adapter, and React/TypeScript/Vite website.",
            "Tested team code through Raspberry Pi tests, STM32 host tests and firmware build, plus website CI checks.",
        ],
        "vision": [
            "Implemented team OpenCV YuNet face detection with a Haar fallback; tracking applies EMA smoothing and lost-target handling to drive animated gaze.",
            "Reports team-observed Gemini Live voice turns and camera face tracking on Raspberry Pi; still-image descriptions are request-triggered, not continuous video inference.",
            "Implemented team configurable 511-tap FIR microphone band-pass disabled by default and a five-tap PAN FIR; no ASR improvement is claimed.",
        ],
    },
    "role_technologies": {
        "embedded": ["C", "STM32F401", "FreeRTOS", "CMSIS-RTOS2", "UART V2", "PWM", "FIR Filters"],
        "robotics": ["Raspberry Pi 5", "STM32F401", "FreeRTOS", "OpenCV", "YuNet", "UART V2", "PWM", "EMA"],
        "software": ["Python", "React", "React Three Fiber", "TypeScript", "Vite", "Gemini Live API", "OpenCV", "UART V2"],
        "vision": ["Python", "OpenCV", "YuNet", "Haar Cascade", "EMA", "FIR Filters", "Gemini Live API"],
    },
    "implemented_features": [
        "Raspberry Pi 5 Python application with voice, camera vision, animated face, and local subsystem communication",
        "Gemini Live voice integration; OpenAI Realtime adapter exists but Raspberry Pi validation is not documented",
        "OpenCV YuNet face detection with Haar fallback, target tracking, EMA smoothing, and lost-target handling",
        "STM32F401 C firmware with FreeRTOS/CMSIS-RTOS2, interrupt-driven USART2, UART V2 framing, bounded trajectories, heartbeat and latched safety state",
        "Profile-gated PWM for three active axes; default build leaves physical PWM disabled",
        "Five-tap HEAD_PAN position FIR and optional 511-tap microphone FIR, disabled by default",
        "Two-layer KiCad carrier-board design with schematic, BOM, Gerbers and design verification artifacts",
        "React, TypeScript, Vite and React Three Fiber engineering website",
    ],
    "software_test_evidence": [
        "Latest repository CI at 727fc0ebeb838fcc30cd343a6c228d6f5caf996f passed Raspberry Pi tests, STM32 host tests and ARM firmware build, and website lint/tests/build.",
    ],
    "physical_test_evidence": [
        "Repository documentation reports basic Gemini voice turns on Raspberry Pi and builder-confirmed camera tracking/animated gaze.",
        "Repository documentation records physical Pi-to-STM32 UART communication and builder-reported movement on the three active servo channels.",
    ],
    "pending_validation": [
        "Per-axis neutral, direction and safe-limit calibration; supervised end-to-end motion and fault validation; sustained Raspberry Pi runtime validation.",
        "Carrier assembly/reception status is inconsistent across repository pages; do not claim PCB fabrication, electrical validation or assembled-system validation in resume bullets.",
        "OpenAI Realtime Pi operation, optional FIR speech-recognition benefit, and dashboard connection to live telemetry are not verified.",
    ],
    "repository_url": CUTY_REPOSITORY_URL,
    "github_url": CUTY_REPOSITORY_URL,
    "live_url": "https://cuty.mx",
    "live_url_verification": "Requested project URL; latest repository verification notes report it was not reliably reachable.",
    "evidence_type": "team_project",
    "is_resume_eligible": True,
}


def _normalized(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def _normalized_repository(value: Any) -> str:
    parsed = urlsplit(str(value or ""))
    if (parsed.hostname or "").casefold() != "github.com":
        return ""
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) < 2 or _normalized(parts[0]) != "santibnt":
        return ""
    return _normalized(parts[1].removesuffix(".git"))


def _is_cuty(project: Any) -> bool:
    if not isinstance(project, dict):
        return False
    names = {
        _normalized(project.get("name")),
        _normalized(project.get("title")),
        _normalized(project.get("short_name")),
        _normalized(project.get("display_name")),
    }
    aliases = {
        "cuty", "cutydesktopcompanionrobot", "cutycompanionrobot",
        "companionunitthatyaps", "cutycompanionunitthatyaps",
        "cuteutilitythatyaps",
    }
    if names & aliases:
        return True
    if any(name.startswith("cuty") and any(part in name for part in ("robot", "companion", "yaps")) for name in names):
        return True
    urls = (project.get("repository_url"), project.get("github_url"), project.get("url"))
    return any(_normalized_repository(url) == "cuty" for url in urls)


def contains_cuty_project(projects: Any) -> bool:
    return any(_is_cuty(project) for project in (projects or []))


def merge_cuty_project(projects: Any) -> tuple[list[Any], bool]:
    """Update the same C.U.T.Y. record in place conceptually; preserve peers and aliases once."""
    original = list(projects or [])
    result = deepcopy(original)
    matches = [index for index, project in enumerate(result) if _is_cuty(project)]
    if not matches:
        result.append(deepcopy(CUTY_PROJECT))
        return result, True

    target_index = next(
        (
            index for index in matches
            if _normalized_repository(
                result[index].get("repository_url") or result[index].get("github_url")
            ) == "cuty"
        ),
        matches[0],
    )
    result[target_index] = {**result[target_index], **deepcopy(CUTY_PROJECT)}
    for index in reversed(matches):
        if index != target_index:
            result.pop(index)
            if index < target_index:
                target_index -= 1
    return result, result != original
