import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from wisp.app import create_app


def test_pet_assets_and_markup(cfg):
    with TestClient(create_app(cfg)) as c:
        page = c.get('/pet.html')
        assert page.status_code == 200
        assert 'text/html' in page.headers['content-type']
        assert 'Content-Security-Policy' in page.text
        assert "script-src 'self'" in page.text
        assert 'onclick=' not in page.text
        assert '<script type="module" src="/static/pet.js"></script>' in page.text
        for asset in ['pet.js', 'pet-state.mjs', 'i18n.js']:
            assert 'javascript' in c.get('/static/' + asset).headers['content-type']
        assert 'text/css' in c.get('/static/pet.css').headers['content-type']
        assert c.post('/api/threads/1/messages', json={'text': 'hi'}).status_code == 403
        assert c.get('/pet.html', headers={'Host': 'evil.test'}).status_code == 400


@pytest.mark.skipif(not shutil.which('node'), reason='node not installed')
def test_pet_js():
    result = subprocess.run(['node', '--test', 'tests/js/pet.test.mjs'], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, encoding='utf-8', timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(not shutil.which('node'), reason='node not installed')
def test_desktop_security_js():
    result = subprocess.run(['node', '--test', 'tests/js/security.test.cjs', 'tests/js/tray.test.cjs'], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, encoding='utf-8', timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
