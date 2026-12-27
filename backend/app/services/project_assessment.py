"""Shared evidence-based project assessment used by resume features."""
from __future__ import annotations

import json
import re
from typing import Any


def _item_value(item: dict[str, Any], *keys: str) -> str:
    from app.services.resume_generation import _item_value as read_item_value

    return read_item_value(item, *keys)


LOW_PRIORITY_SIGNALS = (
    "generic web", "simple crud", "basic react", "landing page", "tutorial",
    "small class exercise",
)

PROJECT_DOMAINS = {
    "Robotics": (
        "robot", "robotics", "actuator", "manipulation", "computer vision",
    ),
    "Embedded Systems": (
        "embedded", "freertos", "microcontroller", "gpio", "adc",
        "interrupt", "esp32", "kl25z", "raspberry pi", "i2c", "spi", "uart",
    ),
    "FPGA / Digital Systems": (
        "fpga", "verilog", "systemverilog", "rtl", "digital logic", "testbench",
    ),
    "Software Engineering": (
        "software", "full-stack", "backend", "frontend", "fastapi", "next.js",
        "database", "postgresql", "sqlalchemy", "api", "architecture", "latex",
        "pdf", "openai", "ai-assisted", "authentication", "versioning",
        "order book", "priority queue", "graph algorithm", "object-oriented",
    ),
    "Control Systems": (
        "control", "feedback", "encoder", "pid", "pwm", "motor", "actuation",
    ),
}

PRACTICAL_SIGNALS = (
    "built", "designed", "developed", "implemented", "integrated", "programmed",
    "tested", "validated", "simulated", "deployed", "tracks", "generates",
    "processed", "calculated", "computed", "measured",
)

DEPTH_EVIDENCE = {
    "algorithms and data structures": (
        "algorithm", "price-time priority", "priority queue", "order book",
        "matching engine", "graph traversal", "path validation", "ranking",
    ),
    "concurrency and real-time behavior": (
        "freertos", "task coordination", "concurrent", "multithreaded",
        "mutex", "semaphore", "real-time behavior",
    ),
    "digital hardware design": (
        "rtl", "verilog", "systemverilog", "finite-state machine", "fpga",
        "testbench", "waveform analysis",
    ),
    "system architecture": (
        "full-stack platform", "authenticated backend", "frontend workflow",
        "modular prototype", "database-backed", "version history",
        "hardware/software integration",
    ),
    "data and state modeling": (
        "database", "postgresql", "mysql", "sqlalchemy", "order processing",
        "game state", "file-based input",
    ),
    "hardware timing": (
        "interrupt", "timing", "100 ms", "real-time", "pwm control",
    ),
    "verification and debugging": (
        "tested", "validated", "simulated", "testbench", "waveform",
        "debugging", "safe-stop",
    ),
    "sensing and measurement": (
        "sensor data", "encoder", "measurement", "characterization", "pm2.5",
        "pm10", "accelerometer",
    ),
    "communications": (
        "uart communication", "serial", "rest api", "i2c", "wireless command",
    ),
    "control and coordination": (
        "motor control", "actuator coordination", "control loop", "pwm",
    ),
}

DEPTH_WEIGHTS = {
    "algorithms and data structures": 20,
    "concurrency and real-time behavior": 20,
    "digital hardware design": 20,
    "system architecture": 20,
    "data and state modeling": 12,
    "hardware timing": 12,
    "verification and debugging": 10,
    "sensing and measurement": 8,
    "communications": 8,
    "control and coordination": 10,
}

SUBSYSTEM_EVIDENCE = {
    "embedded controller": (
        "esp32", "frdm-kl25z", "microcontroller", "raspberry pi", "intel max 10",
    ),
    "digital logic": ("fpga", "rtl", "verilog", "systemverilog"),
    "communications": ("uart", "i2c", "spi", "serial", "wireless"),
    "sensing": ("sensor", "encoder", "accelerometer", "adc", "pm2.5", "pm10"),
    "actuation": ("motor", "actuator", "pwm", "buzzer", "ventilation"),
    "concurrency": ("freertos", "mutex", "semaphore", "task coordination"),
    "backend/API": ("backend", "fastapi", "flask", "rest api"),
    "database/storage": ("database", "postgresql", "mysql", "sqlalchemy", "file-based"),
    "frontend/UI": ("frontend", "next.js", "chart.js", "dashboard", "lcd", "vga", "web-operated"),
    "document pipeline": ("latex", "pdf", "resume generation"),
    "authentication": ("authentication", "authenticated", "auth.js"),
    "algorithms": ("algorithm", "matching engine", "order book", "priority queue", "graph"),
    "computer vision": ("computer vision", "opencv", "camera"),
}

DISTINCTIVE_CAPABILITIES = {
    "integrated robotics prototype": (
        "writing robot", "web-operated", "actuator coordination", "computer-vision interface",
    ),
    "real-time concurrency": ("freertos", "mutex", "semaphore", "task coordination"),
    "FPGA and RTL design": ("fpga", "rtl", "verilog", "systemverilog"),
    "full-stack engineering platform": (
        "full-stack platform", "authenticated backend", "postgresql", "latex and pdf",
    ),
    "sensor-to-cloud monitoring": ("air-quality monitor", "pm2.5", "flask rest api", "mysql logging"),
    "algorithmic matching engine": ("limit order book", "price-time priority", "matching engine"),
    "control measurement": ("motor and encoder characterization", "calculate rpm", "angular position"),
    "graph algorithms": ("graph game", "graph traversal", "path validation"),
}

SCOPE_COMPLETE_MARKERS = (
    "platform", "prototype", "controller", "monitor", "matching engine",
    "order book", "working system", "web-operated", "live measurements",
)

SCOPE_FOCUSED_MARKERS = (
    "characterization", "technical exercise", "focused practice", "graph game",
)

SCOPE_LAB_MARKERS = (
    "small lab", "laboratory practice", "classroom exercise", "tutorial",
    "led exercise", "basic implementation",
)

def project_engineering_domains(item: dict[str, Any]) -> list[str]:
    text = json.dumps(item, ensure_ascii=False).lower()
    return [
        domain
        for domain, signals in PROJECT_DOMAINS.items()
        if any(signal in text for signal in signals)
    ]

def _matched_evidence(text: str, groups: dict[str, tuple[str, ...]]) -> list[str]:
    return [
        label
        for label, signals in groups.items()
        if any(signal in text for signal in signals)
    ]

def _project_scope_type(
    item: dict[str, Any],
    text: str,
    subsystem_count: int,
) -> str:
    explicit = _item_value(item, "project_type", "scope_type").casefold()
    if explicit in {"complete project", "complete", "system"}:
        return "complete_project"
    if explicit in {"focused technical exercise", "focused", "technical practice"}:
        return "focused_technical_exercise"
    if explicit in {"laboratory practice", "lab", "classroom exercise"}:
        return "laboratory_practice"
    if any(marker in text for marker in SCOPE_LAB_MARKERS):
        return "laboratory_practice"
    if any(marker in text for marker in SCOPE_FOCUSED_MARKERS):
        return "focused_technical_exercise"
    if subsystem_count >= 3 and any(marker in text for marker in SCOPE_COMPLETE_MARKERS):
        return "complete_project"
    return "focused_technical_exercise"

def _technical_assessment(score: float, evidence: list[str]) -> str:
    detail = ", ".join(evidence[:4]) or "limited implementation evidence"
    if score >= 75 and len(evidence) >= 2:
        return f"Technical strength: strong technical depth supported by {detail}."
    if score >= 55:
        return f"Technical strength: moderate depth supported by {detail}."
    return f"Technical strength: limited depth; evidence shows {detail}."

def _scope_assessment(scope_type: str) -> str:
    return {
        "complete_project": "Scope: complete multi-component project.",
        "focused_technical_exercise": "Scope: focused technical exercise, not a complete system.",
        "laboratory_practice": "Scope: laboratory or classroom practice.",
    }[scope_type]

def assess_project_evidence(
    item: dict[str, Any],
    context_terms: list[str],
) -> dict[str, Any]:
    """Assess stored project evidence for resume selection."""
    from app.services.resume_generation import _item_value, _project_bullets

    text = json.dumps(item, ensure_ascii=False).casefold()
    bullets = _project_bullets(item)
    domains = project_engineering_domains(item)
    depth_evidence = _matched_evidence(text, DEPTH_EVIDENCE)
    subsystems = _matched_evidence(text, SUBSYSTEM_EVIDENCE)
    capabilities = _matched_evidence(text, DISTINCTIVE_CAPABILITIES)
    scope_type = _project_scope_type(item, text, len(subsystems))

    domain_relevance = {
        "Robotics": 91.0,
        "Embedded Systems": 88.0,
        "FPGA / Digital Systems": 88.0,
        "Control Systems": 86.0,
        "Software Engineering": 64.0,
    }
    relevance = max((domain_relevance[domain] for domain in domains), default=35.0)
    context_matches = {
        term.casefold() for term in context_terms if term.casefold() in text
    }
    relevance = min(100.0, relevance + min(9.0, len(context_matches) * 3.0))

    technical_depth = min(
        100.0,
        18.0 + sum(DEPTH_WEIGHTS[label] for label in depth_evidence),
    )
    scope = {
        "complete_project": 90.0,
        "focused_technical_exercise": 56.0,
        "laboratory_practice": 28.0,
    }[scope_type]
    if len(bullets) >= 3:
        scope = min(100.0, scope + 5.0)
    if "near completion" in text or "complete" in text:
        scope = min(100.0, scope + 4.0)

    integration_scale = {0: 15.0, 1: 30.0, 2: 50.0, 3: 68.0, 4: 82.0}
    system_integration = (
        92.0 if len(subsystems) >= 5 else integration_scale[len(subsystems)]
    )
    integration_is_explicit = any(
        verb in " ".join(bullets).casefold()
        for verb in ("integrated", "connects", "coordinates", "across", "exposes")
    )
    if not integration_is_explicit:
        system_integration = min(system_integration, 55.0)
    if scope_type == "focused_technical_exercise":
        system_integration = min(system_integration, 65.0)
    if scope_type == "laboratory_practice":
        system_integration = min(system_integration, 45.0)

    implementation_text = " ".join(bullets).casefold()
    ownership_verbs = {
        verb
        for verb in PRACTICAL_SIGNALS
        if re.search(rf"\b{re.escape(verb)}\w*\b", implementation_text)
    }
    ownership = min(100.0, 35.0 + len(ownership_verbs) * 15.0)

    outcome_markers = {
        marker
        for marker in (
            "prototype", "operating", "live", "deployed", "validated", "tested",
            "display", "calculate", "measurement", "generated", "working",
        )
        if marker in text
    }
    outcome = {
        "complete_project": 68.0,
        "focused_technical_exercise": 43.0,
        "laboratory_practice": 28.0,
    }[scope_type]
    outcome = min(100.0, outcome + len(outcome_markers) * 6.0)
    differentiation = min(
        95.0,
        42.0 + len(capabilities) * 18.0 + max(0, len(domains) - 1) * 3.0,
    )

    generic_penalty = 0.0
    generic_markers = [signal for signal in LOW_PRIORITY_SIGNALS if signal in text]
    if generic_markers:
        generic_penalty = min(22.0, 10.0 + len(generic_markers) * 3.0)
    classroom_penalty = 0.0
    if scope_type == "laboratory_practice":
        classroom_penalty = 8.0 if technical_depth >= 75 else 20.0
    elif scope_type == "focused_technical_exercise" and any(
        marker in text for marker in ("characterization", "classroom exercise", "small lab")
    ):
        classroom_penalty = 8.0

    weighted_score = (
        relevance * 0.25
        + technical_depth * 0.20
        + scope * 0.15
        + system_integration * 0.15
        + ownership * 0.10
        + outcome * 0.10
        + differentiation * 0.05
    )
    score = min(100.0, max(0.0, weighted_score - generic_penalty - classroom_penalty))
    resume_value = round(
        (technical_depth + scope + system_integration + ownership + outcome) / 5.0,
        1,
    )
    return {
        "name": _item_value(item, "name", "title"),
        "score": round(score, 1),
        "domains": domains,
        "project_type": scope_type,
        "depth_evidence": depth_evidence,
        "subsystems": subsystems,
        "capabilities": capabilities,
        "technical_assessment": _technical_assessment(technical_depth, depth_evidence),
        "scope_assessment": _scope_assessment(scope_type),
        "components": {
            "relevance": round(relevance, 1),
            "technical_depth": round(technical_depth, 1),
            "project_scope": round(scope, 1),
            "system_integration": round(system_integration, 1),
            "ownership": round(ownership, 1),
            "outcome_completeness": round(outcome, 1),
            "differentiation": round(differentiation, 1),
            "resume_value": resume_value,
            "generic_penalty": round(generic_penalty, 1),
            "classroom_exercise_penalty": round(classroom_penalty, 1),
        },
    }
