Microsoft disclosed that - on top of NemesIIS - there's a vulnerability in IIS 10 (the only currently supported version) which allows a similar authentication pipeline bypass. This one has also been exploited in the wild, and is classified as RCE-capable. So, for those keeping tracke: .NET 4.8.1 earlier? Patch against NemesIIS IIS with OR without .NET installed, patch against this new vuln, CVE-2026-105519 IIS that's also running .NET 4.8.1 or earlier? Two - count them, two - patches.

via reddit r/cybersecurity: Microsoft releases second critical vulnerability - this one specifically in IIS
