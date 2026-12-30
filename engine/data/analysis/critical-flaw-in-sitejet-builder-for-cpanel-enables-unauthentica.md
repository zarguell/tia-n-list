CVE-2026-152738 is an argument injection flaw in Sitejet Builder for cPanel before version 4.15.6, rated CVSS 9.8, that allows remote attackers to execute arbitrary commands as the hosting account user. No authentication is required, and the issue is fixed in 4.15.6.

The risk sits at the hosting layer: Sitejet Builder runs inside cPanel environments, so a successful exploit executes with the privileges of the hosting account, exposing site files, databases, and credentials for every site on that account. On shared hosting, one vulnerable builder instance can become a foothold for lateral movement across hosted tenants.

Upgrade Sitejet Builder to 4.15.6 or later through cPanel and verify the installed version. Where patching is delayed, restrict access to the builder and review account-level command execution and file changes. Watch for public proof-of-concept code and for exploitation against internet-facing cPanel hosts running older builder versions.
