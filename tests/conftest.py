"""Keep new persistent pipeline-health bookkeeping inside each test sandbox."""
import pytest


@pytest.fixture(autouse=True)
def isolate_pipeline_health(monkeypatch, tmp_path):
    import src.source_health as health
    monkeypatch.setattr(health, 'PIPELINE_STATE_PATH', tmp_path / 'pipeline-health.json')
