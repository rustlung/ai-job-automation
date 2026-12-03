import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / "workflows" / "n8n"


def load(version):
    return json.loads((WORKFLOWS / f"AI Job Automation — Daily Search Digest v{version}.json").read_text(encoding="utf-8"))


def test_workflow_graph_and_unrelated_nodes_are_preserved():
    old, new = load(17), load(18)
    assert new["active"] is False
    assert new["connections"] == old["connections"]
    assert len({node["id"] for node in new["nodes"]}) == len(new["nodes"])
    names = {node["name"] for node in new["nodes"]}
    for source, ports in new["connections"].items():
        assert source in names
        for groups in ports.values():
            for group in groups or []:
                for edge in group or []:
                    assert edge["node"] in names
    old_nodes = {node["id"]: node for node in old["nodes"]}
    changed = [node for node in new["nodes"] if node != old_nodes[node["id"]]]
    assert len(changed) == 2
    assert any("mixed_search_tracks" in node.get("parameters", {}).get("jsCode", "") for node in changed)
    assert any("search_track" in node.get("parameters", {}).get("jsonBody", "") for node in changed)


def test_profile_allowlist_and_track_routing():
    workflow = load(18)
    script = next(node["parameters"]["jsCode"] for node in workflow["nodes"] if "const allowedProfileIds" in node.get("parameters", {}).get("jsCode", ""))
    js = """
const code = JSON.parse(process.argv[1]);
const run = selection => new Function('$input', code)({first: () => ({json: {profile_selection: selection}})})[0].json.config;
const ids = ['side_ai_development','side_ai_automation','side_ai_tools','side_data_tasks','side_ai_content','test_side_ai_development','test_side_data_tasks'];
for (const id of ids) if (run({[id]: true}).search_track !== 'side_work') throw Error(id);
if (run({vibecoding_keywords:true}).search_track !== 'career') throw Error('career');
let rejected = false; try {run({vibecoding_keywords:true,side_data_tasks:true})} catch (e) {rejected = e.message === 'mixed_search_tracks'}
if (!rejected) throw Error('mixed tracks accepted');
"""
    subprocess.run(["node", "-e", js, json.dumps(script)], check=True, capture_output=True, text=True)
