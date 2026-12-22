Nestle confirmed on December 10, 2026 that an unauthorized party accessed company data covering employees, consumers and business partners, after two extortion groups, Emperador and The Cabal, claimed to have breached the Swiss food and beverage giant. Nestle said it contained the incident, engaged external cybersecurity specialists and reported no operational impact, while notifying authorities and affected individuals. Emperador claims to have stolen 51 GB across roughly 360,000 files, including about 988,000 employee records, 138,421 ID photos, 24.4 million payment log messages, OSCAR financials and NestPay data, and demands $80 million in Bitcoin or Monero by December 26, 2026. The Cabal published an archive it says holds 987,400 Microsoft Entra ID records with names, emails, phone numbers, titles, office locations and account status.

BleepingComputer verified that samples from both groups contain matching employee and external guest account records, suggesting a common data source rather than two separate intrusions. Help Net Security noted that about 61 percent of a roughly 500-account Emperador sample appeared to be external guests, with no complete card numbers or usable security codes and only one ID photo, while logs dated back to October 8, 2026. Have I Been Pwned reports that over one million email addresses were exposed from a copy of Nestle's Entra ID directory, alongside names, phone numbers, job titles, employers and geographic locations. Nestle employs about 271,000 people across 335 factories in 75 countries.

The incident matters because Nestle is the world's largest publicly traded food and beverage company, and the exposed directory blends internal staff with external guests and partners, creating downstream phishing and identity risk. The overlap between the two leak samples points to a single compromised source, but Nestle has not confirmed how the intruders got in, how many people were affected, or whether any ransom was paid. Defenders and affected individuals should watch for suspicious communications referencing Nestle, confirm any notice through known contacts, and monitor whether the December 26 deadline passes without publication of the full 51 GB archive.

Update story json.<|end|><|start|>start|>start_of_bash_tool_calls_array->xml<|message|><rfl:parameter name="command">
cd /home/zach/repos/tia-n-list; python3 - <<'PY'
import json
p='engine/data/stories/nestle-confirms-hackers-accessed-employee-and-consumer-data.json'
d=json.load(open(p))
d['analysis']={'updated_at':'2026-12-22T13:26:00Z','score':d.get('score',6.4)}
json.dump(d,open(p,'w'),indent=2,ensure_ascii=False)
print('done')
PY