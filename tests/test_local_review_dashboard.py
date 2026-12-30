"""Historical observation UI is isolated from live inference and authority."""
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_template_has_one_evidence_health_section_and_one_history_panel():
    html = (ROOT / 'templates/fleet_dashboard.html').read_text()
    for key in ('component-health', 'trend-analysis', 'section-local-review-observations',
                'local-review-observations'):
        assert html.count(f'id="{key}"') == 1
    assert 'loadLocalReviewObservations()' in html
    assert 'not live utilization, accepted engineering work, or production admission' in html
    assert 'renderReadonlyIndicators(data)' in html


@pytest.mark.skipif(not shutil.which('node'), reason='Node.js required for JS behavior checks')
def test_history_panel_renders_only_consistent_nonadmitting_evidence():
    subprocess.run(['node', str(ROOT / 'tests/local_review_dashboard_cases.js'),
                    str(ROOT / 'static/js/fleet_dashboard.js')], check=True, timeout=15)
