The Astroid Joomla template framework fixed stored XSS flaws, tracked as CVE-2026-160904 (CVSS 8.4) and CVE-2026-160905 (CVSS 8.3), plus a medium-severity SAML private-key exposure in the ro_single_sign_on extension (CVE-2026-160903, CVSS 5.7) and an open redirect (CVE-2026-160375, CVSS 5.1). The XSS bugs allow stored cross-site scripting through the template framework, which can compromise admin sessions on affected Joomla sites.

Because the flaws are in a widely used template framework, many Joomla installations inherit them until updated. The SAML key exposure is particularly serious for sites using single sign-on, as leaked private keys undermine authentication trust.

What to watch: patching Astroid and the ro_single_sign_on extension to fixed versions, and auditing SAML configurations for key rotation. Joomla administrators should treat the stored XSS as high priority given its session-hijacking potential.
