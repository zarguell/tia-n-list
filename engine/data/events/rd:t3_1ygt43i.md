4 chained gVisor bugs let a malicious OCI image escape the sandbox and run code as host root. "t*he Xint team analyzed open-source gVisor, which is widely regarded as a strong container isolation technology. The team discovered and chained four vulnerabilities, demonstrating that an ordinary attacker-controlled OCI image could read and write the host root block device and execute code as UID 0 on the host. No special flags or additional configuration were required.*"

via reddit r/cybersecurity: 4 Vulnerabilities that enabled a gVisor sandbox escape
