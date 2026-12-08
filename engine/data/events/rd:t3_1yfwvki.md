The Snapshot Upload endpoint insecurely deserializes payloads and uses weak authentication (static salt) for discovery clients. Unauthenticated attackers with network access can exploit this to upload malicious snapshots and execute arbitrary commands on the server. Here's the advisory: https://www.redteam-pentesting.de/en/advisories/rt-sa-2026-002/ (blog post is the linked URL)

via reddit r/netsec: RCE in Docusnap via insecure JSON.NET deserialization
