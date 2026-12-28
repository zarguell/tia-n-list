Apache disclosed flaws in MINA SSHD, a Java SSH library, on December 26. The first report in this story describes five flaws including pre-auth memory exhaustion. A later report says version 2.21.0 fixes six vulnerabilities, including the high-severity authentication bypass CVE-2026-145781 and the pre-auth denial of service CVE-2026-133125.

The pairing matters because both highlighted flaws are reachable before authentication: an auth bypass threatens access control on an SSH component, and a pre-auth denial of service threatens availability without valid credentials. Neither post in this story states that exploitation has been observed.

Operators should confirm the full flaw list against the Apache disclosure, since the two reports here differ on count, five versus six, and upgrade to 2.21.0 where that release applies. Watch for any follow-up advisory detail on affected versions or exploitation.
