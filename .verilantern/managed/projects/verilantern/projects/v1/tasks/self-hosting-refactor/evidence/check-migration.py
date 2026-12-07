"""复核文档迁移，需保留基线 Git 提交并安装 PyYAML。"""

import json
import re
import subprocess
import sys
from graphlib import TopologicalSorter
from hashlib import sha256
from pathlib import Path
from urllib.parse import unquote, urlsplit

import yaml

BASE = "2de343b"
DOCS = Path("docs")
PROJECT = DOCS / "projects/verilantern"
V1 = PROJECT / "projects/v1"


def old(path):
    return subprocess.check_output(["git", "show", f"{BASE}:{path.as_posix()}"])


def read(path):
    return path.read_text(encoding="utf-8")


def check_ref(origin, link):
    url = urlsplit(link)
    if url.scheme or url.netloc:
        return
    dest = origin.parent / unquote(url.path) if url.path else origin
    assert dest.exists(), (origin, link)
    if url.fragment and dest.suffix == ".md":
        headings = re.findall(r"^#{1,6} (.+)$", read(dest), re.M)
        anchors = {re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-") for title in headings}
        assert unquote(url.fragment) in anchors, (origin, link)


def markdown_refs():
    count = 0
    names = subprocess.check_output(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    markdown = sorted({Path(name) for name in names.decode().split("\0") if name.endswith(".md")})
    for path in markdown:
        if not path.is_file():
            continue
        prose = re.sub(r"^\s*(`{3,}|~{3,}).*?^\s*\1\s*$", "", read(path), flags=re.M | re.S)
        for link in re.findall(r"\]\(([^)\s]+)\)", prose):
            if not urlsplit(link).scheme:
                check_ref(path, link)
                count += 1
    return count


def structured_refs():
    fields = {
        "prompt", "plan", "status", "spec", "memory", "projects", "tasks", "report",
        "source", "state", "evidence", "milestone_states", "maintenance_states",
        "task_states", "child_projects", "acceptance_report", "acceptance_spec",
        "task", "maintenance_tasks",
    }
    count = 0
    for path in (*PROJECT.rglob("*.yaml"), *PROJECT.rglob("state.json"),
                 *PROJECT.rglob("status.json"), *PROJECT.rglob("*.jsonl")):
        entries = list(map(json.loads, read(path).splitlines())) if path.suffix == ".jsonl" else [yaml.safe_load(read(path))]
        for doc in entries:
            for row in [doc, *doc.get("milestones", [])]:
                for key in row.keys() & fields:
                    value = row[key]
                    for item in value if isinstance(value, list) else [value]:
                        if isinstance(item, str) and re.search(r"\.(md|yaml|jsonl?)(#|$)", item):
                            check_ref(path, item)
                            count += 1
    return count


def task_ids(project):
    definition = yaml.safe_load(read(project / "project.yaml"))
    tasks = {}
    states = set()
    for path in definition.get("tasks", []):
        manifest = project / path
        task = yaml.safe_load(read(manifest))
        plan = yaml.safe_load(read(manifest.parent / task["plan"]))
        state_path = manifest.parent / task["state"]
        state = json.loads(read(state_path))
        assert task["id"] == manifest.parent.name == plan["task_id"] == state["task_id"]
        assert task["project_id"] == definition["id"]
        assert task["id"] not in tasks
        states.add(state_path.relative_to(project).as_posix())
        tasks[task["id"]] = task["depends_on"]
        nodes = {node["id"]: node["depends_on"] for node in plan["nodes"]}
        assert len(nodes) == len(plan["nodes"])
        assert all(set(deps) <= nodes.keys() for deps in nodes.values())
        assert tuple(TopologicalSorter(nodes).static_order())
    assert all(set(deps) <= tasks.keys() for deps in tasks.values())
    assert len(tuple(TopologicalSorter(tasks).static_order())) == len(tasks)
    summary = json.loads(read(project / "status.json"))
    indexed = [state for key in ("milestone_states", "maintenance_states", "task_states")
               for state in summary.get(key, [])]
    assert len(indexed) == len(states) and set(indexed) == states and "status" not in summary
    return tasks


def history():
    snapshot = V1 / "prompt.md"
    assert read(snapshot).encode() == old(V1 / "design-spec.md")
    print("V1 prompt SHA-256:", sha256(read(snapshot).encode()).hexdigest())
    original = old(V1 / "plan.md").decode()
    spec = read(V1 / "spec/acceptance.md")
    criteria = r"^\| A\d\d \| .+$"
    assert re.findall(criteria, spec, re.M)[:15] == re.findall(criteria, read(snapshot), re.M)[:15]
    plan = yaml.safe_load(read(V1 / "plan.yaml"))
    assert len(plan["milestones"]) == 8
    tasks = task_ids(V1)
    assert not task_ids(PROJECT)
    assert not (PROJECT / "tasks").exists()
    children = yaml.safe_load(read(PROJECT / "project.yaml"))["projects"]
    summary = json.loads(read(PROJECT / "status.json"))
    child_states = [Path(path).with_name("status.json").as_posix() for path in children]
    assert sorted(child_states) == sorted(summary["child_projects"])
    self_hosting = PROJECT / "projects/self-hosting"
    assert len(task_ids(self_hosting)) == 3
    assert yaml.safe_load(read(self_hosting / "project.yaml"))["parent_id"] == "verilantern"

    for i, milestone in enumerate(plan["milestones"]):
        id = f"p{i}"
        folder = V1 / "tasks" / id
        previous = yaml.safe_load(old(folder / "task.yaml"))
        assert milestone["id"] == id and milestone["depends_on"] == tasks[id] == previous["depends_on"]
        assert previous["initial_request"] in read(folder / "prompt.md")
        assert yaml.safe_load(read(folder / "task.yaml"))["exit_criteria"] == previous["exit_criteria"]
        line, = re.findall(rf"^\| P{i} .+$", original, re.M)
        assert milestone["acceptance"] == ([f"A{n:02}" for n in range(1, 16)] if i == 7
                                           else re.findall(r"A\d\d", line.split("|")[-2]))
        state = read(folder / "state.json").replace("evidence/P0-results.json", "P0-results.json")
        report = read(folder / "report.md").replace("(evidence/P0-results.json)", "(P0-results.json)")
        assert state.encode() == old(folder / "state.json")
        assert report.replace("(../../plan.yaml)", "(../../plan.md)").encode() == old(folder / "report.md")
        baseline = json.loads(state)["implementation_commit"]
        subprocess.run(["git", "cat-file", "-e", f"{baseline}^{{commit}}"], check=True)
    p0 = V1 / "tasks/p0"
    assert read(p0 / "evidence/P0-results.json").encode() == old(p0 / "P0-results.json")
    print("P0–P7 states, reports, dependency graph, commit references and A01–A15 mappings verified.")


def check_archive(archive):
    index = json.loads(read(V1 / "tasks/p0/evidence/P0-results.json"))
    paths = {"junit.xml": index["junit_sha256"], "pytest.log": index["pytest_log_sha256"]}
    facts = map(json.loads, read(V1 / "memory/accepted-facts.jsonl").splitlines())
    fact = next(item for item in facts if item["id"] == "v1-p0-modelsim-counter")
    paths["modelsim.log"] = fact["evidence_sha256"]
    for run in index["runs"]:
        paths[run["result"]] = run["sha256"]
        for name, digest in run["artifacts"].items():
            paths[Path(run["result"]).with_name(name)] = digest
    for path, digest in paths.items():
        assert sha256((archive / path).read_bytes()).hexdigest() == digest, path
    print(f"External P0 archive: {len(paths)} files match their recorded SHA-256.")


if __name__ == "__main__":
    history()
    print(f"{markdown_refs()} local Markdown refs and {structured_refs()} structured refs verified.")
    if len(sys.argv) == 2:
        check_archive(Path(sys.argv[1]))
