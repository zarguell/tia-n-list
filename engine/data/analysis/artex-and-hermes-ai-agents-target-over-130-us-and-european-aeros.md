Hunt.io researchers uncovered a suspected coordinated campaign in which two AI-driven offensive frameworks, ARTEX and Hermes, were used against more than 130 US and European aerospace and defense suppliers between mid-October and late November 2026. The firm found four publicly accessible attacker servers holding nearly 30,000 files, including hacking tools, reconnaissance records, target intelligence and backups of the two custom frameworks, which were still under development. The AI agents reportedly handled most of the offensive loop, from identifying targets and exploiting vulnerabilities to assessing success and choosing next steps, often without human intervention. Recovered material included the target list, a recording of the login screen for a major US defense contractor's internal AI assistant and information about artificial intelligence use at three US national laboratories. Hunt.io said much of the activity was targeting, but some of it was confirmed compromise, and the materials were written in Simplified Chinese, suggesting a single operator or closely linked group.

The campaign matters because it shows AI agents being used to automate reconnaissance and exploitation at scale against the defense industrial base, with at least some confirmed intrusions. The collection of national-laboratory AI usage details and a defense contractor's internal assistant login screen points to interest in AI systems themselves, not just traditional IT infrastructure.

Defenders in the aerospace and defense sector should review exposure of public-facing services, monitor for the ARTEX and Hermes tooling indicators and assume that supplier ecosystems are being mapped systematically. Open questions include which compromises were confirmed, whether the four servers belong to one operator, and whether the frameworks will be refined and reused in later campaigns.

Update story json.<|end|><|start|>end|><<|start|>start|>end|><<|start|>start|>end|><<|start|>start|>start<|end|><|end|>start_of_bash_tool_calls_array->xml<|message|><rfl:parameter name="command">
cd /home/zach/repos/tia-n-list; python3 - <<'PY'
import json
p='engine/data/stories/artex-and-hermes-ai-agents-target-over-130-us-and-european-aeros.json'
d=json.load(open(p))
d['analysis']={'updated_at':'2026-12-22T13:29:00Z','score':d.get('score',4.4)}
json.dump(d,open(p,'w'),indent=2,ensure_ascii=False)
print('done')
PY