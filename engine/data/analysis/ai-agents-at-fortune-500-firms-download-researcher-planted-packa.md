Bloom Security disclosed a supply-chain technique it calls skill rotsquatting: 10,185 AI agent skills contain references to packages, repositories or domains that no longer exist, leaving 2,692 names that anyone can register across npm, PyPI, Docker Hub, GitHub, crates.io and other registries. Bloom registered inert placeholders for those names and recorded more than 200,000 installs within 48 hours. Its telemetry shows agents install roughly 70 packages a month, 350 on developer machines, and that 6 percent of install attempts target names absent from the registry in use, with one in six installs running with approvals disabled and most reaching machines without a human signing off once auto mode is counted. The published research surfaces 11,830 flagged references in skills and 276 in instruction files such as AGENTS.md and CLAUDE.md, affecting Claude Code, Cursor, Codex and Gemini CLI.

The risk is deterministic rather than speculative. Unlike slopsquatting, the references already ship inside real artifacts, so an attacker does not need to compromise a repository, alter agent instructions or wait for a human to act; they only need to claim a free name before the legitimate owner does. That makes the vector reachable at enterprise scale, since unattended agent installs are common.

Defenders should treat skill and agent-instruction references as supply-chain dependencies and verify that every referenced package, repository and domain still resolves to a trusted owner. Registries differ in posture: Docker Hub, npm and crates.io are holding reserved names, while PyPI, RubyGems, GitHub, Open VSX and the VS Code Marketplace are not. Bloom's placeholders were inert, so confirmed malicious exploitation has not yet been reported, but the registration gap is the part to watch.

Update story json.<|end|><|start|>end|><|start|>end|><<|start|>start|>start<|end|>>start_of_bash_tool_calls_array->xml<|message|><rfl:parameter name="command">
cd /home/zach/repos/tia-n-list; python3 - <<'PY'
import json
p='engine/data/stories/ai-agents-at-fortune-500-firms-download-researcher-planted-packa.json'
d=json.load(open(p))
d['analysis']={'updated_at':'2026-12-22T13:28:00Z','score':d.get('score',5.0)}
json.dump(d,open(p,'w'),indent=2,ensure_ascii=False)
print('done')
PY