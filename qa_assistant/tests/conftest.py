import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"

for path in (ROOT, FRONTEND):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


def patch_agent(monkeypatch, name, agent):
    from backend.api.assistant_api.routes import (
        analyze, chat, explain_test, full_pipeline, generate_test, history,
    )

    for module in (analyze, chat, explain_test, full_pipeline, generate_test, history):
        if hasattr(module, name):
            monkeypatch.setattr(module, name, agent)


def patch_pipeline_history(monkeypatch, pipeline_history):
    from backend.api.assistant_api.routes import common, history

    monkeypatch.setattr(common, "pipeline_history", pipeline_history)
    monkeypatch.setattr(history, "pipeline_history", pipeline_history)
