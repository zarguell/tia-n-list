Maintainers disclosed CVE-2026-136270, a GNU C Library flaw dating to November 2000 that lets a local attacker gain elevated privileges through setuid programs. It is scored CVSS 7.8 and affects glibc versions 2.2 onward in the reported range. Fixed packages are already available for Ubuntu and Debian.

The risk is local privilege escalation on widely deployed Linux hosts rather than remote compromise. Patch glibc on exposed multiuser systems and prioritize hosts where untrusted local users or sandboxed workloads can execute code.
