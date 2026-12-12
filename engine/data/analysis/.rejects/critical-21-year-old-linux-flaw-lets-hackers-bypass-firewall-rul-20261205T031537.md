CVE-2026-139281 is a 21-year-old Linux kernel Netfilter conntrack flaw (CVSS 9.1) that lets remote attackers bypass firewall rules by sending specially crafted IPv6 fragments with long extension headers, overflowing an internal byte offset and corrupting packet headers during reassembly.

The bug affects kernels since version 2.6.15. A crafted packet can be recorded by conntrack as traffic destined for UDP port 53 while its payload is delivered to a different port such as 9999, allowing unauthenticated remote attackers to reach restricted services behind stateful firewall rules.

Administrators should patch affected kernels and review IPv6 fragment handling. Firewall rules that rely on connection tracking are unreliable on unpatched systems.
