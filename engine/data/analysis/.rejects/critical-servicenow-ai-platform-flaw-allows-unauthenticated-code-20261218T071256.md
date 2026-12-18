ServiceNow shipped updates for three security flaws in the ServiceNow AI Platform, including CVE-2026-138442, a sandbox escape rated CVSS 9.3 that allows an unauthenticated user to bypass script sandbox restrictions and execute arbitrary code on an affected instance. The issue is described as having been exploited in attacks.

Because the flaw permits unauthenticated remote code execution through the platform's scripting layer, any internet-reachable ServiceNow instance running an affected version is at immediate risk. The update addresses two additional flaws alongside the critical issue.

Administrators should apply the patches urgently and audit instances for signs of unauthorized script execution or new administrative accounts, given the reported exploitation. Restricting access to the instance and reviewing custom scripts are sensible interim measures.
