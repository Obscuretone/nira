import json
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import inspect

from backend.app import create_app, digest, password_hash
from backend.store import Project, Store, Token, now


def test_releases_and_ticket_assignment_through_browser_api(tmp_path):
    origin = "http://localhost"
    app = create_app({
        "database_url": f"sqlite:///{tmp_path / 'test.sqlite3'}",
        "origin": origin,
        "path_prefix": "",
        "username": "owner",
        "password_hash": password_hash("release fixture"),
        "secure_cookie": False,
    })
    store = app.state.store
    project = store.create_project({"key": "NIRA", "name": "Nira"})
    other = store.create_project({"key": "KRAKEN", "name": "Kraken"})
    existing = store.create_issue("NIRA", {"title": "Unassigned"})
    with store.tx() as session:
        session.add(Token(name="Read only", digest=digest("release-read"), scope="read"))

    path = "/api/projects/NIRA/releases"
    with TestClient(app, base_url=origin) as client:
        assert client.get(path).status_code == 401
        read_headers = {"Authorization": "Bearer release-read"}
        assert client.get(path, headers=read_headers).json() == []
        assert client.post(path, headers=read_headers, json={"name": "v2"}).status_code == 403
        login = client.post("/api/login", json={"username": "owner", "password": "release fixture"})
        headers = {"X-CSRF-Token": login.json()["csrf"]}
        assert client.post(path, json={"name": "v2"}).status_code == 403
        for invalid in ("http://docs.example.test", "javascript:alert(1)", "https://u:p@docs.example.test"):
            assert client.post(path, json={"name": "v2", "docs_url": invalid}, headers=headers).status_code == 400

        url = "https://docs.example.test/nira-v2"
        response = client.post(path, json={"name": " v2 ", "docs_url": url}, headers=headers)
        assert response.status_code == 201, response.text
        release = response.json()
        assert release == {
            "id": release["id"], "project_id": project["id"], "name": "v2", "docs_url": url, "version": 1,
        }
        assert client.get(f"/api/projects/{project['id']}/releases").json() == [release]
        assert client.post(path, json={"name": "v2"}, headers=headers).status_code == 409
        foreign = client.post("/api/projects/KRAKEN/releases", json={"name": "v2"}, headers=headers).json()
        assert foreign["project_id"] == other["id"]
        assert client.get("/api/projects/KRAKEN/releases").json() == [foreign]

        release_path = f"{path}/{release['id']}"
        patch = {"expected_version": 1, "name": "v2.0", "docs_url": None}
        assert client.patch(f"/api/projects/KRAKEN/releases/{release['id']}", json=patch, headers=headers).status_code == 404
        response = client.patch(release_path, json=patch, headers=headers)
        assert response.status_code == 200, response.text
        updated = response.json()
        assert updated == {**release, "name": "v2.0", "docs_url": None, "version": 2}
        assert client.patch(release_path, json=patch, headers=headers).status_code == 409

        assert existing["release_id"] is None
        create_path = "/api/projects/NIRA/issues"
        assert client.post(create_path, json={"title": "Foreign", "release_id": foreign["id"]}, headers=headers).status_code == 400
        response = client.post(create_path, json={"title": "Released", "release_id": release["id"]}, headers=headers)
        assert response.status_code == 201, response.text
        ticket = response.json()
        assert ticket["release_id"] == release["id"]
        assert client.get("/api/issues", params={"project": "NIRA"}).json()["total"] == 2
        assert client.get("/api/issues", params={"release_id": release["id"]}).json()["items"] == [ticket]
        assert client.get("/api/issues", params={"release_id": release["id"], "project": "KRAKEN"}).json()["total"] == 0

        issue_path = f"/api/issues/{existing['key']}"
        version = existing["version"]
        assert client.patch(issue_path, json={"expected_version": version, "release_id": foreign["id"]}, headers=headers).status_code == 400
        response = client.patch(issue_path, json={"expected_version": version, "release_id": release["id"]}, headers=headers)
        assert response.status_code == 200, response.text
        assigned = response.json()
        assert assigned["release_id"] == release["id"]
        assert client.get(issue_path).json()["release_id"] == release["id"]
        exported = client.get("/api/export").json()
        assert updated in exported["releases"]
        assert next(item for item in exported["issues"] if item["id"] == existing["id"])["release_id"] == release["id"]

        response = client.patch(issue_path, json={"expected_version": assigned["version"], "release_id": None}, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["release_id"] is None
        assert client.get("/api/issues", params={"release_id": release["id"]}).json()["total"] == 1


def test_additive_release_migration_preserves_existing_issue(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'legacy.sqlite3'}")
    stamp = now()
    project_id, issue_id = str(uuid4()), str(uuid4())
    Project.__table__.create(store.engine)
    with store.engine.begin() as connection:
        connection.exec_driver_sql("""
            CREATE TABLE issues (
                id VARCHAR(36) PRIMARY KEY,
                project_id VARCHAR(36) NOT NULL REFERENCES projects (id),
                number INTEGER NOT NULL,
                parent_id VARCHAR(36) REFERENCES issues (id),
                title VARCHAR(240) NOT NULL,
                description TEXT NOT NULL,
                status VARCHAR(24) NOT NULL,
                priority VARCHAR(16) NOT NULL,
                type VARCHAR(16) NOT NULL,
                owner VARCHAR(80) NOT NULL,
                due_date VARCHAR(10),
                labels TEXT NOT NULL,
                source TEXT NOT NULL,
                source_key VARCHAR(180) UNIQUE,
                resolution TEXT NOT NULL,
                version INTEGER NOT NULL,
                created_at VARCHAR(40) NOT NULL,
                updated_at VARCHAR(40) NOT NULL,
                UNIQUE (project_id, number)
            )
        """)
        connection.execute(Project.__table__.insert().values(id=project_id, name="Legacy", key="OLD", next_number=2))
        connection.exec_driver_sql("""
            INSERT INTO issues (
                id, project_id, number, title, description, status, priority, type, owner,
                due_date, labels, source, resolution, version, created_at, updated_at
            ) VALUES (?, ?, 1, 'Existing', 'Details', 'ready', 'high', 'task', 'Evan',
                      '2026-12-10', '["old"]', 'Imported', '', 4, ?, ?)
        """, (issue_id, project_id, stamp, stamp))

    store.initialize()
    saved = store.get_issue("OLD-1")
    assert saved["id"] == issue_id
    assert (saved["description"], saved["due_date"], saved["labels"], saved["version"]) == (
        "Details", "2026-12-10", ["old"], 4,
    )
    assert saved["release_id"] is None
    schema = inspect(store.engine)
    assert any(key["referred_table"] == "releases" for key in schema.get_foreign_keys("issues"))
    assert any(index["column_names"] == ["release_id"] for index in schema.get_indexes("issues"))

    release = store.create_release("OLD", {"name": "v2"})
    store.update_issue(saved["key"], {"release_id": release["id"]}, saved["version"])
    store.initialize()
    assert store.get_issue("OLD-1")["release_id"] == release["id"]
    assert store.list_releases("OLD") == [release]


def test_release_mcp_uses_existing_scopes_and_workspace_filter(tmp_path):
    origin = "http://localhost"
    app = create_app({"database_url": f"sqlite:///{tmp_path / 'mcp.sqlite3'}", "origin": origin, "path_prefix": ""})
    store = app.state.store
    store.create_project({"key": "NIRA", "name": "Nira", "workspace_key": "plugin-company"})
    with store.tx() as session:
        session.add_all([
            Token(name="Read", digest=digest("mcp-release-read"), scope="read"),
            Token(name="Write", digest=digest("mcp-release-write"), scope="write"),
        ])

    with TestClient(app, base_url=origin) as client:
        def call(scope, tool, **arguments):
            response = client.post("/mcp/", headers={
                "Authorization": f"Bearer mcp-release-{scope}",
                "Accept": "application/json, text/event-stream",
            }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": tool, "arguments": arguments,
            }})
            assert response.status_code == 200, response.text
            return response.json()["result"]

        assert call("read", "create_release", project="NIRA", name="v1")["isError"]
        added = call("write", "create_release", project="NIRA", name="v1")
        release = json.loads(added["content"][0]["text"])
        assert call("read", "list_releases", project="NIRA")["structuredContent"] == {"result": [release]}
        assert call("read", "update_release", project="NIRA", release_id=release["id"],
                    expected_version=1, changes={"name": "v2"})["isError"]
        updated = call("write", "update_release", project="NIRA", release_id=release["id"],
                       expected_version=1, changes={"name": "v2"})
        assert json.loads(updated["content"][0]["text"])["name"] == "v2"
        created = call("write", "create_issue", project="NIRA", title="Fixture", release_id=release["id"])
        issue = json.loads(created["content"][0]["text"])
        assert issue["release_id"] == release["id"]

        def search(workspace):
            result = call("read", "search_issues", workspace=workspace, release_id=release["id"])
            return json.loads(result["content"][0]["text"])

        assert search("personal")["total"] == 0
        assert search("plugin-company")["items"] == [issue]
        cleared = call("write", "update_issue", issue=issue["key"], expected_version=issue["version"],
                       changes={"release_id": None})
        assert json.loads(cleared["content"][0]["text"])["release_id"] is None
        assert search("plugin-company")["total"] == 0
