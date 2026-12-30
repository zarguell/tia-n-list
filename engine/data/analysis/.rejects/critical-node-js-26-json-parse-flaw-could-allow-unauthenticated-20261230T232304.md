A critical flaw in Node.js 26 JSON.parse could allow unauthenticated remote code execution. The issue affects parsing of untrusted JSON input, enabling attackers to trigger code execution without credentials on exposed services.

Because JSON.parse sits on the request path of countless Node.js applications, the blast radius is large. Any service that parses attacker-controlled JSON without strict validation is at risk, including APIs and serverless functions.

Apply the patched Node.js release and audit dependencies for transitive exposure. Add input validation and size limits as defense in depth while patching completes.
