"""Swarm board: goals with steps, each run by an agent in the background (in parallel), with reviews and approvals."""
import base64
import json
import re
import time

import httpx
import pytest

from tests.test_console import login
from tests.test_plugins import make, plugin


@pytest.fixture
def c(tmp_path):
    client = make(tmp_path, [plugin], openrouter_api_key="sk-or-test")
    asked = []

    def model(req: httpx.Request):
        body = json.loads(req.content)
        asked.append(body)
        if "LLM-as-a-judge" in body["messages"][0]["content"]:
            score = client.score
            text = json.dumps({"score": score, "pass": score >= 4, "summary": "Close to the goal.",
                               "checks": [{"criterion": "Covers ADT", "ok": score >= 4, "note": "seen"}]})
        else:
            text = "Make a 20-question HL7 quiz for integration engineers [check]."
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}], "usage": {}})
    client.app.state.llm_transport = httpx.MockTransport(model)
    client.asked, client.score = asked, 5
    return client


def wait(c, until):
    for _ in range(200):
        b = c.get("/api/admin/swarm").json()
        if until(b):
            return b
        time.sleep(0.03)
    raise AssertionError(f"timed out: {json.dumps(b['counts'])}")


def goal(b, title):
    return next(g for g in b["goals"] + b["archived"] if g["title"] == title)


def test_admin_only_and_seeded_goals(c):
    assert c.get("/api/admin/swarm").status_code == 401
    login(c)
    b = c.get("/api/admin/swarm").json()
    assert [g["title"] for g in b["goals"]] == ["HL7 v2 Practise quiz", "Chapter of story with AI endings"]
    hl7 = b["goals"][0]
    assert [s["title"] for s in hl7["steps"]][:3] == ["Research", "Build Database Schema", "Build UI"]
    assert {s["status"] for s in hl7["steps"]} == {"idle"}
    assert [a["name"] for a in b["agents"]][0] and "demo" not in [a["id"] for a in b["agents"]]  # demo has no agentName
    assert any(t["kind"] == "judge" for t in b["templates"]) and b["maxParallel"] == 8


def test_goals_add_edit_archive_restore_delete(c):
    login(c)
    b = c.post("/api/admin/swarm/goals", json={"title": "Landing page", "steps": ["Research", "Build UI"]}).json()
    assert [g["title"] for g in b["goals"]][-1] == "Landing page"
    lp = goal(b, "Landing page")
    b = c.put(f"/api/admin/swarm/goals/{lp['id']}", json={"title": "Landing page v2", "prompt": "A page",
                                                          "resources": [" https://x.test ", ""]}).json()
    lp = goal(b, "Landing page v2")
    assert lp["resources"] == ["https://x.test"] and lp["prompt"] == "A page"
    hl7 = goal(b, "HL7 v2 Practise quiz")
    assert c.delete(f"/api/admin/swarm/goals/{hl7['id']}").status_code == 400    # archive first
    b = c.post(f"/api/admin/swarm/goals/{hl7['id']}/archive").json()
    assert "HL7 v2 Practise quiz" not in [g["title"] for g in b["goals"]]
    assert [g["title"] for g in b["archived"]] == ["HL7 v2 Practise quiz"]
    b = c.post(f"/api/admin/swarm/goals/{hl7['id']}/restore").json()      # comes back under the others
    assert [g["title"] for g in b["goals"]] == ["Chapter of story with AI endings", "Landing page v2", "HL7 v2 Practise quiz"]
    c.post(f"/api/admin/swarm/goals/{lp['id']}/archive")
    b = c.delete(f"/api/admin/swarm/goals/{lp['id']}").json()
    assert "Landing page v2" not in [g["title"] for g in b["goals"] + b["archived"]]


def test_steps_add_edit_move_remove(c):
    login(c)
    g = goal(c.get("/api/admin/swarm").json(), "Chapter of story with AI endings")
    url = f"/api/admin/swarm/goals/{g['id']}/steps"
    b = c.post(url, json={"title": "Success metrics", "prompt": "Measure it", "review": True}).json()
    st = goal(b, g["title"])["steps"][-1]
    assert (st["title"], st["review"], st["status"]) == ("Success metrics", True, "idle")
    assert c.post(url, json={"title": "X", "agent": "nobody"}).status_code == 400
    b = c.post(f"{url}/{st['id']}/move", json={"by": -1}).json()
    assert goal(b, g["title"])["steps"][-2]["id"] == st["id"]
    b = c.put(f"{url}/{st['id']}", json={"title": "Metrics", "kind": "judge"}).json()
    assert next(s for s in goal(b, g["title"])["steps"] if s["id"] == st["id"])["kind"] == "judge"
    b = c.delete(f"{url}/{st['id']}").json()
    assert st["id"] not in [s["id"] for s in goal(b, g["title"])["steps"]]


def test_run_goal_goes_step_by_step_and_judge_scores(c):
    login(c)
    with c:
        g = goal(c.get("/api/admin/swarm").json(), "HL7 v2 Practise quiz")
        titles = [s["title"] for s in g["steps"]]
        assert titles.index("Commit") == titles.index("Preview and LLM as a judge") + 1 and "Deploy" in titles
        b = c.post(f"/api/admin/swarm/goals/{g['id']}/run").json()
        assert goal(b, g["title"])["auto"] and goal(b, g["title"])["steps"][0]["status"] in ("queued", "running", "done")
        # Commit is checked before it's done, so the goal pauses there
        b = wait(c, lambda b: next(s for s in goal(b, g["title"])["steps"] if s["title"] == "Commit")["status"] == "review")
    steps = goal(b, g["title"])["steps"]
    assert "Mock agent" in steps[0]["output"] and goal(b, g["title"])["auto"]    # paused: Accept goes on to Deploy
    judge = next(s for s in steps if s["kind"] == "judge")
    assert judge["status"] == "done" and judge["verdict"]["score"] == 5 and judge["output"].startswith("Score 5/5")
    assert next(s for s in steps if s["title"] == "Deploy")["status"] == "idle"
    asked = next(a for a in c.asked if "LLM-as-a-judge" in a["messages"][0]["content"])["messages"][1]["content"]
    assert "HL7 v2 Practise quiz" in asked and "### Research" in asked      # earlier results go to the judge


def test_next_iteration_fixes_the_judges_issues_then_judges_again(c):
    login(c)
    c.score = 2
    with c:
        g = goal(c.get("/api/admin/swarm").json(), "Chapter of story with AI endings")
        judge = next(s for s in g["steps"] if s["kind"] == "judge")
        c.post(f"/api/admin/swarm/goals/{g['id']}/steps/{judge['id']}/run")
        b = wait(c, lambda b: next(s for s in goal(b, g["title"])["steps"] if s["id"] == judge["id"])["status"] == "review")
        check = next(s for s in goal(b, g["title"])["steps"] if s["id"] == judge["id"])["verdict"]["checks"][0]
        assert not check["ok"] and check["fix"]
        url = f"/api/admin/swarm/goals/{g['id']}/steps/{judge['id']}/iterate"
        assert c.post(url, json={"fixes": []}).status_code == 422
        c.score = 5
        b = c.post(url, json={"fixes": ["Add ORU questions", "Shorter intro"]}).json()
        gg = goal(b, g["title"])
        maker = next(s for s in gg["steps"] if s["title"] == "Review and improve")       # the last step before the judge
        assert gg["iteration"] == 2 and gg["until"] == judge["id"] and "- Add ORU questions" in maker["feedback"]
        b = wait(c, lambda b: next(s for s in goal(b, g["title"])["steps"] if s["id"] == judge["id"])["status"] == "done")
        gg = goal(b, g["title"])
        assert not gg["auto"] and gg["until"] is None
        runs = c.get(f"/api/admin/swarm/runs?goal={g['id']}").json()
        assert [r["iteration"] for r in runs["runs"]][:2] == [2, 2] and runs["runs"][-1]["score"] == 2
        assert {m["kind"] for m in runs["models"]} == {"agent", "judge"}
        judged = next(m for m in runs["models"] if m["kind"] == "judge")
        assert judged["runs"] == 2 and judged["avg_score"] == 3.5 and judged["model"].startswith("anthropic/claude-sonnet")
        full = c.get(f"/api/admin/swarm/runs/{runs['runs'][0]['id']}").json()
        assert full["output"].startswith("Score 5/5")


def test_old_boards_get_commit_and_deploy(tmp_path):
    c = make(tmp_path, [plugin])
    login(c)
    b = c.get("/api/admin/swarm").json()
    db = c.app.state.db
    board = db.get_setting("swarm.board")
    hl7 = board["goals"][0]
    hl7["steps"] = [s for s in hl7["steps"] if s["title"] not in ("Commit", "Deploy")]
    board.pop("version")
    db.set_setting("swarm.board", board)
    c2 = make(tmp_path, [plugin])
    login(c2)
    titles = [s["title"] for s in c2.get("/api/admin/swarm").json()["goals"][0]["steps"]]
    assert titles[titles.index("Preview and LLM as a judge") + 1:][:2] == ["Commit", "Deploy"]


def test_low_score_and_review_wait_for_you(c):
    login(c)
    c.score = 2
    with c:
        g = goal(c.get("/api/admin/swarm").json(), "Chapter of story with AI endings")
        judge = next(s for s in g["steps"] if s["kind"] == "judge")
        b = c.post(f"/api/admin/swarm/goals/{g['id']}/steps/{judge['id']}/run").json()
        b = wait(c, lambda b: next(s for s in goal(b, g["title"])["steps"] if s["id"] == judge["id"])["status"] == "review")
        assert b["counts"]["waiting"] == 1
        b = c.post(f"/api/admin/swarm/goals/{g['id']}/steps/{judge['id']}/accept").json()
        assert next(s for s in goal(b, g["title"])["steps"] if s["id"] == judge["id"])["status"] == "done"
        assert c.post(f"/api/admin/swarm/goals/{g['id']}/steps/{judge['id']}/accept").status_code == 409


def test_approval_and_feedback(c):
    login(c)
    with c:
        g = goal(c.get("/api/admin/swarm").json(), "HL7 v2 Practise quiz")
        url = f"/api/admin/swarm/goals/{g['id']}/steps"
        b = c.post(url, json={"title": "Deploy", "prompt": "install the quiz on the server"}).json()
        st = goal(b, g["title"])["steps"][-1]
        c.post(f"{url}/{st['id']}/run", json={"feedback": "Use port 8090"})
        b = wait(c, lambda b: goal(b, g["title"])["steps"][-1]["status"] == "approval")
        st = goal(b, g["title"])["steps"][-1]
        assert "install" in st["approval"]["prompt"] and st["feedback"] == "Use port 8090"
        b = c.post(f"{url}/{st['id']}/approve", json={"approve": True}).json()
        st = goal(b, g["title"])["steps"][-1]
        assert st["status"] == "done" and "Done (mock)" in st["output"] and st["approval"] is None


def test_parallel_limit_queues_and_stop(tmp_path):
    c = make(tmp_path, [plugin], swarm_max_parallel=1)
    c.app.state.agent.delay = 0.05
    login(c)
    with c:
        b = c.post("/api/admin/swarm/run-all").json()
        assert b["started"] == 2
        b = wait(c, lambda b: b["counts"]["running"] == 1 and b["counts"]["queued"] == 1)
        queued = next(g for g in b["goals"] if g["steps"][0]["status"] == "queued")
        b = c.post(f"/api/admin/swarm/goals/{queued['id']}/stop").json()
        st = goal(b, queued["title"])["steps"][0]
        assert st["status"] == "stopped" and not goal(b, queued["title"])["auto"]
        for g in b["goals"]:
            c.post(f"/api/admin/swarm/goals/{g['id']}/stop")


def test_board_survives_restart_and_running_steps_stop(tmp_path):
    c = make(tmp_path, [plugin])
    c.app.state.agent.delay = 0.2
    login(c)
    with c:
        g = c.get("/api/admin/swarm").json()["goals"][0]
        c.post(f"/api/admin/swarm/goals/{g['id']}/run")
        c.post("/api/admin/swarm/goals", json={"title": "Mine"})
    c2 = make(tmp_path, [plugin])
    login(c2)
    b = c2.get("/api/admin/swarm").json()
    assert [x["title"] for x in b["goals"]][-1] == "Mine" and len(b["goals"]) == 3     # not seeded twice
    assert goal(b, g["title"])["steps"][0]["status"] in ("stopped", "done")


def test_prompt_helper(c):
    login(c)
    assert c.post("/api/admin/swarm/help", json={}).status_code == 400
    r = c.post("/api/admin/swarm/help", json={"title": "HL7 v2 Practise quiz", "resources": ["https://hl7.org"]}).json()
    assert "[check]" in r["prompt"] and r["model"].startswith("anthropic/claude-haiku")
    assert "https://hl7.org" in c.asked[-1]["messages"][1]["content"]


def test_commit_facts_are_read_for_the_approval_card():
    from app.routers.swarm import facts
    reply = ("Done! I committed the quiz.\n\n**REPO:** DashCoder/hl7-quiz\nBRANCH: `swarm/hl7-v2-practise-quiz`\n"
             "COMMIT: 3f9c2ab\nPULL REQUEST: https://github.com/DashCoder/hl7-quiz/pull/12\nFILES:\n- index.html\n"
             "- schema.sql\n")
    f = facts(reply)
    assert f == {"repo": "DashCoder/hl7-quiz", "branch": "swarm/hl7-v2-practise-quiz", "commit": "3f9c2ab",
                 "pr": "https://github.com/DashCoder/hl7-quiz/pull/12", "files": ["index.html", "schema.sql"]}
    loose = facts("I pushed branch `feat/quiz` and opened https://github.com/a/b/pull/3 for review.")
    assert loose == {"branch": "feat/quiz", "pr": "https://github.com/a/b/pull/3"}
    assert facts("BRANCH: <branch name>\nURL: n/a") == {}
    d = facts("ENVIRONMENT: staging\nURL: https://quiz.staging.example\nROLLBACK: redeploy commit 1a2b3c4")
    assert d["environment"] == "staging" and d["url"].startswith("https://") and "1a2b3c4" in d["rollback"]


def test_old_commit_prompts_ask_for_the_facts(tmp_path):
    from app.routers.swarm import OLD_COMMIT
    c = make(tmp_path, [plugin])
    login(c)
    c.get("/api/admin/swarm")
    db = c.app.state.db
    board = db.get_setting("swarm.board")
    commit = next(s for s in board["goals"][0]["steps"] if s["title"] == "Commit")
    commit["prompt"] = OLD_COMMIT
    board["version"] = 2
    db.set_setting("swarm.board", board)
    c2 = make(tmp_path, [plugin])
    login(c2)
    st = next(s for s in c2.get("/api/admin/swarm").json()["goals"][0]["steps"] if s["title"] == "Commit")
    assert "BRANCH: <branch name>" in st["prompt"] and "PULL REQUEST:" in st["prompt"]


def test_each_goal_has_its_own_repository_and_branch(tmp_path):
    from app.routers.swarm import brief
    c = make(tmp_path, [plugin], swarm_github_owner="DashCoder", swarm_github_agent="inagenticai")
    login(c)
    b = c.get("/api/admin/swarm").json()
    hl7 = goal(b, "HL7 v2 Practise quiz")
    assert hl7["code"] == {"owner": "", "repo": "HL7-v2-Practise-quiz", "branch": "swarm/hl7-v2-practise-quiz", "create": True}
    assert b["github"] == {"owner": "DashCoder", "agent": "inagenticai", "protected": ["agent-api", "agent-ui", "inagentic-server"]}
    commit = next(s for s in hl7["steps"] if s["title"] == "Commit")
    assert "Where the code goes" in commit["prompt"] and "BRANCH:" in commit["prompt"]
    text = brief(hl7, commit, "DashCoder")
    assert "Repository: DashCoder/HL7-v2-Practise-quiz — if it doesn't exist yet, create it as a private repository" in text
    assert "Branch for this work: swarm/hl7-v2-practise-quiz" in text and "not agent-api, agent-ui, inagentic-server" in text
    url = f"/api/admin/swarm/goals/{hl7['id']}"
    body = {"title": hl7["title"], "code": {"owner": "", "repo": "agent-ui", "branch": "x", "create": True}}
    assert c.put(url, json=body).status_code == 400                                  # never the board's own code
    assert c.put(url, json={**body, "code": {**body["code"], "repo": "quiz", "branch": "main"}}).status_code == 400
    assert c.put(url, json={**body, "code": {**body["code"], "repo": "bad name"}}).status_code == 422
    b = c.put(url, json={**body, "code": {"owner": "acme", "repo": "quiz", "branch": "feature/v2", "create": False}}).json()
    assert goal(b, hl7["title"])["code"] == {"owner": "acme", "repo": "quiz", "branch": "feature/v2", "create": False}
    assert "create it" not in brief(goal(b, hl7["title"]), commit, "DashCoder")
    new = c.post("/api/admin/swarm/goals", json={"title": "Chapter 2: the twist!"}).json()
    assert goal(new, "Chapter 2: the twist!")["code"]["repo"] == "Chapter-2-the-twist"


def test_fix_an_issue_found_in_the_preview_at_any_stage(c):
    login(c)
    with c:
        g = goal(c.get("/api/admin/swarm").json(), "HL7 v2 Practise quiz")
        ui = next(s for s in g["steps"] if s["title"] == "Build UI")
        commit = next(s for s in g["steps"] if s["title"] == "Commit")
        judge = next(s for s in g["steps"] if s["kind"] == "judge")
        url = f"/api/admin/swarm/goals/{g['id']}/steps/{ui['id']}/fix"
        assert c.post(f"/api/admin/swarm/goals/{g['id']}/steps/{judge['id']}/fix", json={"feedback": "xxx"}).status_code == 400
        assert c.post(url, json={"feedback": "xxx", "until": g["steps"][0]["id"]}).status_code == 400   # must be after
        # 1) fix, then stop so I can preview again
        b = c.post(url, json={"feedback": "Answer buttons drop the first letter: 'ertical bar (|)'"}).json()
        gg = goal(b, g["title"])
        st = next(s for s in gg["steps"] if s["id"] == ui["id"])
        assert "drop the first letter" in st["feedback"] and gg["until"] == ui["id"] and gg["iteration"] == 2
        b = wait(c, lambda b: next(s for s in goal(b, g["title"])["steps"] if s["id"] == ui["id"])["status"] == "done")
        gg = goal(b, g["title"])
        assert not gg["auto"] and next(s for s in gg["steps"] if s["id"] == judge["id"])["status"] == "idle"
        # 2) fix, then run the judge and Commit again
        c.post(url, json={"feedback": "Same issue on the score page", "until": commit["id"]})
        b = wait(c, lambda b: next(s for s in goal(b, g["title"])["steps"] if s["id"] == commit["id"])["status"] == "review")
        gg = goal(b, g["title"])
        assert next(s for s in gg["steps"] if s["id"] == judge["id"])["status"] == "done" and not gg["auto"]
        assert next(s for s in gg["steps"] if s["title"] == "Deploy")["status"] == "idle"


class FakeGitHub:
    """Just enough of the GitHub REST API for the swarm_git tools."""
    def __init__(self):
        self.calls, self.repos, self.refs, self.prs = [], {"other/lib": {"default_branch": "main"}}, {}, []

    def __call__(self, req: httpx.Request):
        p, m = req.url.path, req.method
        auth = req.headers.get("authorization")
        self.calls.append((m, p, auth))
        body = json.loads(req.content) if req.content else {}
        if auth != "Bearer github_pat_goaltoken1234567890ab":
            return httpx.Response(401, json={"message": "Bad credentials"})
        if p == "/user":
            return httpx.Response(200, json={"login": "inagenticai"})
        if p == "/user/repos" and m == "POST":
            self.repos[f"inagenticai/{body['name']}"] = {"default_branch": "main"}
            self.refs[(f"inagenticai/{body['name']}", "main")] = "base0"
            return httpx.Response(201, json={"default_branch": "main"})
        mm = re.match(r"^/repos/([^/]+/[^/]+)(.*)$", p)
        if not mm:
            return httpx.Response(404, json={})
        full, rest = mm.groups()
        if full not in self.repos:
            return httpx.Response(404, json={"message": "Not Found"})
        if rest == "":
            return httpx.Response(200, json=self.repos[full])
        if rest.startswith("/contents"):
            if full == "other/lib" and rest == "/contents/src/util.js":
                return httpx.Response(200, json={"encoding": "base64", "size": 9, "content": base64.b64encode(b"export 1;").decode()})
            if rest == "/contents/":
                return httpx.Response(200, json=[{"name": "README.md", "type": "file", "size": 3}])
            return httpx.Response(404, json={})
        if rest.startswith("/git/ref/heads/"):
            sha = self.refs.get((full, rest.split("/git/ref/heads/")[1]))
            return httpx.Response(200, json={"object": {"sha": sha}}) if sha else httpx.Response(404, json={})
        if rest == "/git/refs" and m == "POST":
            self.refs[(full, body["ref"].removeprefix("refs/heads/"))] = body["sha"]
            return httpx.Response(201, json={})
        if rest.startswith("/git/commits/"):
            return httpx.Response(200, json={"tree": {"sha": "tree0"}})
        if rest == "/git/trees":
            self.tree = body
            return httpx.Response(201, json={"sha": "tree1"})
        if rest == "/git/commits":
            return httpx.Response(201, json={"sha": "c0ffee1234567890"})
        if rest.startswith("/git/refs/heads/") and m == "PATCH":
            self.refs[(full, rest.split("/git/refs/heads/")[1])] = body["sha"]
            return httpx.Response(200, json={})
        if rest.startswith("/pulls") and m == "GET":
            return httpx.Response(200, json=self.prs)
        if rest == "/pulls" and m == "POST":
            pr = {"html_url": f"https://github.com/{full}/pull/1", "number": 1}
            self.prs.append(pr)
            return httpx.Response(201, json=pr)
        return httpx.Response(404, json={})


def test_goal_github_token_reads_other_repos_and_pushes_only_to_its_own(c):
    import asyncio as _a
    from app.routers.mcp import call_tool
    fake = FakeGitHub()
    c.app.state.github_transport = httpx.MockTransport(fake)
    login(c)
    g = goal(c.get("/api/admin/swarm").json(), "HL7 v2 Practise quiz")
    url = "/api/admin/swarm/github-token"
    assert c.put(url, json={"token": "nope", "goal": g["id"]}).status_code == 400
    assert c.put(url, json={"token": "github_pat_wrongwrongwrongwrongwr", "goal": g["id"]}).status_code == 400
    b = c.put(url, json={"token": "github_pat_goaltoken1234567890ab", "goal": g["id"]}).json()
    gg = goal(b, g["title"])
    assert gg["uses"]["github"] == {"login": "inagenticai", "hint": "…90ab"}
    assert "github_pat_goaltoken" not in json.dumps(b)                      # never sent back
    commit = next(s for s in gg["steps"] if s["title"] == "Commit")
    from app.routers.swarm import brief
    assert f'goal_id "{g["id"]}"' in brief(gg, commit, "", True) and "swarm_git_commit" in brief(gg, commit, "", True)

    def call(name, args):
        c.app.state.active_turns["t"] = {"role": "admin", "email": None}
        try:
            out = _a.run(call_tool(c.app, name, args))
        finally:
            c.app.state.active_turns.pop("t", None)
        return out["isError"], json.loads(out["content"][0]["text"])

    err, r = call("swarm_git_read", {"goal_id": g["id"], "repo": "other/lib", "path": "src/util.js"})
    assert not err and r["content"] == "export 1;"                          # reference code in another repository
    err, r = call("swarm_git_commit", {"goal_id": g["id"], "message": "Quiz", "files": [{"path": "index.html", "content": "<h1>Q</h1>"}]})
    assert not err, r
    assert r["repo"] == "inagenticai/HL7-v2-Practise-quiz" and r["branch"] == "swarm/hl7-v2-practise-quiz" and r["files"] == ["index.html"]
    assert ("POST", "/user/repos", "Bearer github_pat_goaltoken1234567890ab") in fake.calls       # made it (private)
    assert fake.refs[("inagenticai/HL7-v2-Practise-quiz", "swarm/hl7-v2-practise-quiz")] == "c0ffee1234567890"
    r = c.get(f"/api/admin/swarm/goals/{g['id']}/file?path=").json()       # the page the agents committed
    assert r["entries"] == [{"name": "README.md", "type": "file", "size": 3}]
    assert c.get(f"/api/admin/swarm/goals/{g['id']}/file?path=missing.html").status_code == 404
    err, r = call("swarm_git_pull_request", {"goal_id": g["id"], "title": "Quiz"})
    assert not err and r["pr"] == "https://github.com/inagenticai/HL7-v2-Practise-quiz/pull/1"
    err, r = call("swarm_git_commit", {"goal_id": g["id"], "message": "x", "files": [{"path": "../etc/passwd", "content": "x"}]})
    assert err and "Not an allowed" in r["error"]
    story = goal(c.get("/api/admin/swarm").json(), "Chapter of story with AI endings")
    err, r = call("swarm_git_read", {"goal_id": story["id"], "path": ""})                     # no token on this goal
    assert err and "no GitHub token" in r["error"]
    b = c.put(url, json={"token": "", "goal": g["id"]}).json()
    assert goal(b, g["title"])["uses"]["github"] is None


def test_run_goal_again_from_the_start_or_continue_past_a_review(c):
    login(c)
    c.score = 2
    with c:
        g = goal(c.get("/api/admin/swarm").json(), "Chapter of story with AI endings")
        judge = next(s for s in g["steps"] if s["kind"] == "judge")
        c.post(f"/api/admin/swarm/goals/{g['id']}/run")
        wait(c, lambda b: next(s for s in goal(b, g["title"])["steps"] if s["id"] == judge["id"])["status"] == "review")
        r = c.post(f"/api/admin/swarm/goals/{g['id']}/run")
        assert r.status_code == 409 and "waiting for you" in r.json()["detail"]
        b = c.post(f"/api/admin/swarm/goals/{g['id']}/run", json={"start": "continue"}).json()   # accept; nothing after it
        assert {s["status"] for s in goal(b, g["title"])["steps"]} == {"done"}
        b = c.post(f"/api/admin/swarm/goals/{g['id']}/run", json={"start": "start"}).json()
        gg = goal(b, g["title"])
        assert gg["iteration"] == 2 and gg["steps"][0]["status"] in ("queued", "running", "done")
        assert all(s["status"] == "idle" and not s["output"] for s in gg["steps"][1:])
        wait(c, lambda b: next(s for s in goal(b, g["title"])["steps"] if s["id"] == judge["id"])["status"] == "review")


def test_build_steps_return_the_page_and_reruns_get_their_last_result(c):
    from app.routers.swarm import brief
    login(c)
    g = goal(c.get("/api/admin/swarm").json(), "HL7 v2 Practise quiz")
    ui = next(s for s in g["steps"] if s["title"] == "Build UI")
    commit = next(s for s in g["steps"] if s["title"] == "Commit")
    assert "complete main page" in brief(g, ui) and "complete main page" not in brief(g, commit)
    assert "complete main page" not in brief(g, g["steps"][0])                    # Research
    ui["feedback"] = "Fix the first letters"
    text = brief(g, ui, prev="<h1>old page</h1>")
    ui["feedback"] = ""
    assert "Your last result" in text and "<h1>old page</h1>" in text
    with c:
        url = f"/api/admin/swarm/goals/{g['id']}/steps/{ui['id']}"
        c.post(f"{url}/run")
        wait(c, lambda b: next(s for s in goal(b, g["title"])["steps"] if s["id"] == ui["id"])["status"] == "done")
        c.post(f"{url}/run", json={"feedback": "Fix the first letters"})
        b = wait(c, lambda b: next(s for s in goal(b, g["title"])["steps"] if s["id"] == ui["id"])["status"] == "done")
    out = next(s for s in goal(b, g["title"])["steps"] if s["id"] == ui["id"])["output"]
    assert "Your last result" in out and "Mock agent" in out                      # the mock echoes what it was asked
