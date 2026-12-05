"""Verified TUKI candidate evidence and idempotent profile attachment."""
from __future__ import annotations

import re
from copy import deepcopy
from urllib.parse import urlsplit
from typing import Any


TUKI_REPOSITORY_URL = "https://github.com/santi-bnt/T.U.K.I."
TUKI_PROJECT: dict[str, Any] = {
    "name": "TUKI — Five-Finger Robotic Hand & Digital Twin",
    "short_name": "TUKI",
    "description": "Five-finger robotic-hand digital twin combining embedded servo firmware, hand tracking, and signal processing.",
    "category": "Robotics / Embedded Systems / Computer Vision / Signal Processing",
    "project_type": "Personal project",
    "evidence_status": "verified",
    "evidence_source": "GitHub repository",
    "technologies": [
        "C", "TypeScript", "Next.js", "Three.js", "MediaPipe",
        "FRDM-KL25Z", "ESP32", "UART", "PWM", "Digital Signal Processing",
    ],
    "bullets": [
        "Developed a five-finger robotic-hand digital twin using Next.js and Three.js, featuring independent finger control, gesture simulation, and motion-sequence recording and playback.",
        "Implemented MediaPipe-based hand tracking with per-finger calibration, adaptive One Euro filtering, and an interactive Signal Lab for visualizing signal-processing behavior.",
        "Developed FRDM-KL25Z firmware for five-channel PWM servo control, motion ramping, watchdog protection, and UART command handling through an ESP32 communication bridge.",
    ],
    "role_bullets": {
        "embedded": [
            "Developed FRDM-KL25Z firmware for five-channel PWM servo control, motion ramping, watchdog protection, and UART command handling through an ESP32 communication bridge.",
            "Developed a five-finger robotic-hand digital twin using Next.js and Three.js, featuring independent finger control, gesture simulation, and motion-sequence recording and playback.",
        ],
        "robotics": [
            "Developed a five-finger robotic-hand digital twin using Next.js and Three.js, featuring independent finger control, gesture simulation, and motion-sequence recording and playback.",
            "Developed FRDM-KL25Z firmware for five-channel PWM servo control, motion ramping, watchdog protection, and UART command handling through an ESP32 communication bridge.",
        ],
        "vision": [
            "Implemented MediaPipe-based hand tracking with per-finger calibration, adaptive One Euro filtering, and an interactive Signal Lab for visualizing signal-processing behavior.",
            "Developed a five-finger robotic-hand digital twin using Next.js and Three.js, featuring independent finger control, gesture simulation, and motion-sequence recording and playback.",
        ],
        "software": [
            "Developed a five-finger robotic-hand digital twin using Next.js and Three.js, featuring independent finger control, gesture simulation, and motion-sequence recording and playback.",
            "Implemented MediaPipe-based hand tracking with per-finger calibration, adaptive One Euro filtering, and an interactive Signal Lab for visualizing signal-processing behavior.",
            "Added automated tests and deployed the interactive web demo using a TypeScript and Next.js architecture.",
        ],
    },
    "role_technologies": {
        "embedded": ["C", "FRDM-KL25Z", "ESP32", "UART", "PWM"],
        "robotics": ["C", "TypeScript", "FRDM-KL25Z", "ESP32", "UART", "PWM"],
        "vision": ["TypeScript", "Next.js", "MediaPipe", "Digital Signal Processing"],
        "software": ["TypeScript", "Next.js", "Three.js", "MediaPipe"],
    },
    "repository_url": TUKI_REPOSITORY_URL,
    "github_url": TUKI_REPOSITORY_URL,
    "demo_url": "https://tuki-arm.vercel.app/",
    "live_url": "https://tuki-arm.vercel.app/",
    "evidence_type": "personal_project",
    "is_resume_eligible": True,
}


def _normalized(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def _normalized_repository(value: Any) -> str:
    parsed = urlsplit(str(value or ""))
    if parsed.hostname != "github.com":
        return ""
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) < 2 or _normalized(parts[0]) != "santibnt":
        return ""
    return _normalized(parts[1].removesuffix(".git"))


def _is_tuki(project: Any) -> bool:
    if not isinstance(project, dict):
        return False
    name = _normalized(project.get("name") or project.get("title") or project.get("short_name"))
    if name in {"tuki", "tukifivefingerrobotichanddigitaltwin"}:
        return True
    if name.startswith("tuki") and any(token in name for token in ("robotichand", "digitaltwin", "fivefinger")):
        return True
    urls = (project.get("repository_url"), project.get("github_url"), project.get("url"))
    return any(_normalized_repository(url) == "tuki" for url in urls)


def contains_tuki_project(projects: Any) -> bool:
    return any(_is_tuki(project) for project in (projects or []))


def merge_tuki_project(projects: Any) -> tuple[list[Any], bool]:
    """Canonicalize TUKI aliases into one evidence item without changing peers."""
    result = deepcopy(list(projects or []))
    matches = [index for index, project in enumerate(result) if _is_tuki(project)]
    if not matches:
        result.append(deepcopy(TUKI_PROJECT))
        return result, True

    target_index = next(
        (index for index in matches if _normalized_repository(result[index].get("repository_url") or result[index].get("github_url")) == "tuki"),
        matches[0],
    )
    # Preserve unrelated metadata attached to this same project, while making
    # every verified content field canonical and repeatable across retries.
    canonical = {**result[target_index], **deepcopy(TUKI_PROJECT)}
    result[target_index] = canonical
    for index in reversed(matches):
        if index != target_index:
            result.pop(index)
            if index < target_index:
                target_index -= 1
    return result, result != list(projects or [])
