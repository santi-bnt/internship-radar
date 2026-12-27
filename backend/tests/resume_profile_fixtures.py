from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

from app.services.seed import INTERNSHIP_RADAR_PROJECT, VERIFIED_COURSES, VERIFIED_RESUME_PROJECTS


def candidate() -> SimpleNamespace:
    projects = deepcopy(VERIFIED_RESUME_PROJECTS) + [deepcopy(INTERNSHIP_RADAR_PROJECT)]
    skills = sorted({technology for project in projects for technology in project.get("technologies", [])})
    return SimpleNamespace(
        full_name="Alex Rivera", email="candidate@example.com",
        phone="+52 55 0000 0000", location="Zapopan, Jalisco, Mexico",
        linkedin_url="https://www.linkedin.com/in/example-candidate/", github_url="https://github.com/candidate",
        headline="Robotics and Digital Systems Engineering Student", summary="Verified profile.",
        education_json=[{
            "institution": "Tecnologico de Monterrey", "degree": "B.S. in Robotics and Digital Systems Engineering",
            "location": "Zapopan, Jalisco, Mexico", "graduation": "Expected Graduation: June 2028",
            "gpa": "93.05/100", "coursework": ["Control Systems", "Signals and Systems", "Digital Systems"],
        }],
        skills_json=skills, experience_json=[], projects_json=projects,
        coursework_json=deepcopy(VERIFIED_COURSES) + [
            {"name": "Embedded Systems", "institution": "Tecnologico de Monterrey", "areas": ["Embedded Systems", "Microcontrollers"]},
            {"name": "Computer Architecture", "institution": "Tecnologico de Monterrey", "areas": ["Computer Architecture", "Digital Systems"]},
            {"name": "Electronics", "institution": "Tecnologico de Monterrey", "areas": ["Electronics"]},
        ],
        certifications_json=[{"name": "IELTS Academic", "score": "6.5", "language": "English", "type": "language", "verified": True}],
        languages_json=["Spanish - Native", "English - Fluent", "German - Basic"],
        forbidden_claims_json=["ROS 2", "SLAM", "CUDA", "Gazebo", "Machine Learning"],
    )
