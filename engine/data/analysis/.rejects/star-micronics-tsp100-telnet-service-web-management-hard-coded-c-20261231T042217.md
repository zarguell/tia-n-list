Star Micronics TSP100 receipt printers expose a telnet service and web management interface protected only by hard-coded credentials (CVE-2026-161538), scored CVSS 10.0. Proof-of-concept exploit code is already published and usable remotely; the vendor was contacted but did not respond, so no official fix is available.

These devices are ubiquitous in retail point-of-sale environments and often sit on flat networks with weak segmentation. Hard-coded credentials mean any exposed management interface is trivially compromisable, and the published PoC lowers the barrier further. Unpatched units will be scanned and exploited.

Until Star ships a fix, isolate TSP100 management interfaces from untrusted networks, disable telnet where possible, and monitor for unauthorized access to printer management ports. Retail operators should inventory deployed units.
