Broadcom issued VMSA-2026-0012, addressing 13 vulnerabilities across VMware ESX, vCenter, Workstation, Fusion, and Remote Console, including four critical issues that allow arbitrary code execution on the host. CVE-2026-149556 (CVSS 9.3) is a heap out-of-bounds memory access in the SVGA device. The Canadian Centre for Cyber Security tracked the advisory as AV26-1279.

Affected versions include ESXi prior to 80U3m-25926933 and 9.0.2.0200-25953133, Workstation and Fusion prior to 26H2, Remote Console prior to 13.1.2, and several Cloud Foundation and Telco Cloud Platform builds. No in-the-wild exploitation has been reported.

Administrators should apply the updates to all listed products, prioritizing ESXi hosts and vCenter servers that expose management interfaces. Because four of the flaws enable VM escape and host code execution, patching should precede any reliance on guest isolation as a control.
