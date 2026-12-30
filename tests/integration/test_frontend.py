"""首页与静态资源测试，复用隔离 API 客户端，不访问真实模型。"""


def test_frontend_and_api_share_one_app(client):
    """作用：验证页面、资源与原有接口共存；参数：隔离客户端；返回：无。"""
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert 'lang="zh-CN"' in response.text
    assert response.headers['cache-control'] == 'no-cache'
    assert 'id="upload-form"' in response.text and 'id="ask-form"' in response.text
    assert 'multiple required aria-describedby="file-help"' in response.text
    assert 'id="upload-results"' in response.text
    for control in ('session-list', 'archive-button', 'archive-view', 'archive-list', 'delete-archived-button', 'restore-conversation-button'):
        assert f'id="{control}"' in response.text
    assert client.get("/static/style.css").headers["content-type"].startswith("text/css")
    script = client.get("/static/app.js")
    assert script.status_code == 200
    assert client.get("/documents").json() == []
    assert client.post("/ask", json={"question": "报销期限？"}).json()["answerable"] is False
    assert client.get("/docs").status_code == 200
    assert "/" not in client.get("/openapi.json").json()["paths"]
    for path in ("/static/.env", "/static/%2e%2e/README.md", "/static/%2e%2e/data/raw/example.txt"):
        assert client.get(path).status_code == 404


def test_asset_versions_change_with_content_and_keep_other_asset_stable(client, tmp_path, monkeypatch):
    import re

    from knowledge_qa import main

    frontend = tmp_path / 'frontend'
    frontend.mkdir()
    for asset in (main.ROOT / 'frontend').iterdir():
        if asset.suffix in {'.html', '.css', '.js'}:
            (frontend / asset.name).write_bytes(asset.read_bytes())
    monkeypatch.setattr(main, 'ROOT', tmp_path)
    def versions():
        html = client.get('/').text
        return dict(re.findall(r'/static/(app\.js|style\.css|office\.js|office\.css)\?v=([a-f0-9]+)', html))
    before = versions()
    assert set(before) == {'app.js', 'style.css', 'office.js', 'office.css'}
    assert versions() == before
    with (frontend / 'style.css').open('a', encoding='utf-8') as handle:
        handle.write('\n/* changed layout */')
    after = versions()
    assert after['style.css'] != before['style.css']
    assert after['app.js'] == before['app.js']
