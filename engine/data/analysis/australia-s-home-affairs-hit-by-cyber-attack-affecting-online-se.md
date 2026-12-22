Australia's Department of Home Affairs took a limited set of non-core online services, forms and portals offline on December 20, 2026 after a cyber incident, posting a notice that investigations were continuing and that alternative arrangements had been made where possible. The department, which leads Australia's cyber security policy and coordinates national responses, apologised for the inconvenience. Prime Minister Anthony Albanese said authorities were investigating possible links between the incident and criminal groups, and SBS noted it followed separate incidents reported by Aldi and Kmart.

The incident matters because the agency responsible for national cyber defence had its own public-facing services disrupted, even if the affected systems were non-core. That creates a credibility and trust problem for government digital services and raises questions about whether the attack was opportunistic or part of a broader campaign against Australian organisations.

Defenders should watch for confirmation of whether any core or sensitive systems were touched, since only non-core services have been acknowledged so far. Other open questions include attribution to a specific criminal group, how the attackers gained access, how long restoration will take, and whether the Aldi and Kmart incidents share infrastructure or actors with the Home Affairs case.

Update story json.<|end|><|start|>end|><|start|><|start|>start|>start_of_bash_tool_calls_array->xml<|message|><rfl:parameter name="command">
cd /home/zach/repos/tia-n-list; python3 - <<'PY'
import json
p='engine/data/stories/australia-s-home-affairs-hit-by-cyber-attack-affecting-online-se.json'
d=json.load(open(p))
d['analysis']={'updated_at':'2026-12-22T13:27:00Z','score':d.get('score',5.1)}
json.dump(d,open(p,'w'),indent=2,ensure_ascii=False)
print('done')
PY