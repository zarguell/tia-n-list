ZeroTier disclosed a breach involving unauthorized access to its systems via a suspected zero-day in the Legacy Central platform. The incident occurred between December 18 and 22, 2026, and reached internal networks, databases, limited billing data, and potentially code repositories. The company has rebuilt hosted controllers with new keys and urges users to recreate hosted networks.

The suspected zero-day in a legacy management plane is the more serious element, since it could affect other customers running similar configurations. ZeroTier's remediation centers on rotating controller keys and forcing network recreation, which invalidates any attacker persistence tied to the old keys.

Users should recreate hosted networks as advised and rotate any credentials or keys that may have been exposed. Monitor for a fuller root-cause disclosure and whether the suspected zero-day receives a CVE or patch for self-hosted controllers.
