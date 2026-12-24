#!/usr/bin/env python3
"""Stands in for Claude in the rehearsal: gives the shortest valid answer and does the least a member would do."""
import json, os, re, sys, time
from pathlib import Path

if "--version" in sys.argv:
    print("0"); sys.exit()
args = sys.argv
task = json.loads(sys.stdin.readline())["message"]["content"][0]["text"]
schema = json.loads(args[args.index("--json-schema") + 1]) if "--json-schema" in args else None
note = Path(os.environ["HOME"], "rehearsal.txt")
kind, size = (Path(os.environ["HOME"], "rehearse").read_text().split() + ["small"])[:2]


def least(s, name=""):
    if "enum" in s: return {"kind": kind, "size": size}.get(name, s["enum"][-1])
    t = s["type"]
    if t == "object": return {k: least(v, k) for k, v in s["properties"].items()}
    if t == "array": return [least(s["items"]) for _ in range(s.get("minItems", 0))]
    return {"string": "text", "boolean": True, "integer": 9}[t]


answer = least(schema) if schema else None
where = re.search(r"Write one file, (\S+)/mockup\.html", task)
if where: Path(where[1], "mockup.html").write_text("<h1>Design</h1>")
if schema:
    props = schema["properties"]
    if "checks" in props:
        for n, c in enumerate(answer["checks"]): c["id"] = f"h{n}"
    if "results" in props:
        ids = re.findall(r'"id": "([^"]+)"', task)
        answer["results"] = [{**least(props["results"]["items"]), "id": i} for i in ids]
    if "before" in props:
        answer["promises"] = [{"id": i, "seen": "it works", "kept": True} for i in re.findall(r"^(P\d+):", task, re.M)]
        answer["before"] = [{"id": i, "fixed": True, "seen": "s"} for i in re.findall(r'"id": "(I\d+)"', task)]
    if "delight" in props:   # the first look finds something, so fixing is rehearsed too
        first = not note.exists() or "found" not in note.read_text()
        if first: answer["issues"] = [{**least(props["issues"]["items"]), "severity": "major", "title": "Too plain"}]
        with note.open("a") as out: out.write("found\n" if first else "")
    if "waves" in props and size != "small":
        answer["waves"] = [[{"id": i, "title": f"Part {i}", "owns": [f"src/{i}.ts"], "work": "w", "contract": "c"} for i in "ab"]]
part = re.search(r"\(id ([ab])\)", task)
if part and "building one part" in task:
    Path("src").mkdir(exist_ok=True); Path("src", part[1] + ".ts").write_text(f"export const {part[1]} = 1;\n")
if kind == "tool" and size != "medium" and ("Build this product yourself" in task or "First build the shared base" in task):
    Path("hello.sh").write_text("echo hello\n")
    Path("factory.json").write_text(json.dumps({"setup": "true", "check": "sh hello.sh", "full": "sh hello.sh", "start": None, "path": "/", "use": "sh hello.sh"}))
if kind == "tool" and size == "medium" and "Build this product yourself" in task:   # something nobody manages to repair
    Path("factory.json").write_text(json.dumps({"setup": "true", "check": "echo the same thing is broken every time; exit 1", "full": None, "start": None, "path": "/", "use": "true"}))
with note.open("a") as out: out.write(("goes on: " if "--resume" in args else "") + task.strip().split("\n")[0][:60] + "\n")
print(json.dumps({"type": "assistant", "session_id": "s", "message": {"content": []}}), flush=True)
print(json.dumps({"type": "result", "result": "done", "structured_output": answer, "session_id": "s", "total_cost_usd": 0}), flush=True)
