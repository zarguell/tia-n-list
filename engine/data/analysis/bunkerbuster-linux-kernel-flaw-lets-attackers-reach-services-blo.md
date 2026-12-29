Researchers at Ikotas Labs demonstrated a Linux kernel flaw, called BunkerBuster and tracked as CVE-2026-157642, that lets traffic from the public IPv6 internet reach an SSH service that the server's own firewall blocks. The Hacker News report stresses that this flaw needs its own fix, separate from an earlier IPv6 firewall bypass patched this month.

A firewall bypass aimed at SSH matters because administrators often rely on network rules to keep the SSH port unreachable from the internet while leaving the host otherwise exposed. The demonstration stopped at SSH, and the available text does not report exploitation in the wild, affected kernel versions, or a fixed release.

Watch for the kernel fix and distro backports for CVE-2026-157642, and for confirmation of which configurations expose the bypass. Until patches land, hosts that depend on IPv6 firewall rules to shield SSH should not treat those rules as a substitute for key-only authentication and patched kernels.
