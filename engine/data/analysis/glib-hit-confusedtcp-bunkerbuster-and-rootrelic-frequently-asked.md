Tenable published a FAQ covering four Linux vulnerabilities: glib*hit, ConfusedTCP, BunkerBuster, and RootRelic. ConfusedTCP is a remote kernel memory corruption flaw (CVE-2026-157840) in the Linux networking stack, disclosed on openwall, that can corrupt kernel memory on default configurations. The FAQ consolidates impact, affected versions, and mitigation guidance for all four.

The bundled treatment matters because administrators often patch one of the four without addressing the others, leaving residual exposure. ConfusedTCP in particular is remotely reachable, so internet-facing Linux hosts are the priority.

What to watch: distribution security updates for the kernel and glibc, plus host-level detection for exploitation attempts against the networking stack. Environments running older kernels should apply vendor patches promptly.
