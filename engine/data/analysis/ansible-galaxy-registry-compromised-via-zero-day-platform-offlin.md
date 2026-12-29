The Ansible community confirmed on 28 December 2026 that attackers compromised Ansible Galaxy (galaxy.ansible.com), the public registry teams use to download Ansible collections and roles. The site has been offline since 26 December. Public reporting says the attacker obtained AWS access keys and administrative credentials, and planted code seeking users' GitHub OAuth tokens.

Security firm Lava says an attacker used a zero-day to compromise production infrastructure and advises checking any collections downloaded since 7 December. Red Hat has not said whether any published collection was altered, so the integrity of artifacts already fetched from Galaxy is unresolved.

Watch for Red Hat to state whether published collections were modified and when Galaxy returns online. Until then, treat collections pulled from Galaxy after 7 December as potentially tampered, rotate any credentials stored in automation pipelines, and review GitHub OAuth grants tied to Ansible tooling.
