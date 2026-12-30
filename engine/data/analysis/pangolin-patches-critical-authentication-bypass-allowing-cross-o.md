Pangolin before 1.26.0 contains a critical authentication bypass in verifyResourceSession(), tracked as CVE-2026-160887. Session validation is cached by token alone and cache hits skip the resource binding check, so a session issued for one resource can be reused to reach a protected resource belonging to another organization.

The flaw needs an existing session first: an attacker holding a password, PIN, or email-whitelist session for any one resource can reuse it within 5 seconds against another organization's resource. That constraint matters for triage, since this is cross-organization session confusion rather than a login-free takeover of a fresh target.

Operators should update Pangolin to 1.26.0. Watch for Pangolin's own advisory wording on affected deployments and for any follow-on disclosure about other session handling issues in the same release train, since resource-scoped sessions are the trust boundary this bypass crossed.
