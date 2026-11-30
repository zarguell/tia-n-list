A threat actor used a Microsoft Store application to deliver Vinci RAT, a remote access trojan. According to eSentire, the intrusion starts with a redirect to a bogus sniping-tool site (snipp.codes-team.com), from which a Microsoft-signed installer named "Snipping-Tool.exe" is delivered, lending the payload a veneer of legitimacy.

The use of a Microsoft Store channel and a signed installer lowers the barrier for victims to trust and run the malware, making this a notable supply-chain-style delivery technique rather than a conventional phishing attachment.

Defenders should block the known malicious domain, review installations of the fake snipping tool, and monitor for Vinci RAT indicators on endpoints.
