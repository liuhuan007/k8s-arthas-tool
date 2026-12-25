import os


def evidence_automation_enabled() -> bool:
    value = os.environ.get("EVIDENCE_AUTOMATION_ENABLED", "1").strip().lower()
    return value in {"1", "true", "yes", "on"}
