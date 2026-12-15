CVE-2026-150649 concerns the Letta compose.yaml deployment file, which publishes a PostgreSQL database using the username and password letta/letta. The disclosure rates the issue CVSS 9.8 and identifies the exposed account as a PostgreSQL superuser, so the credentials are not a low-privilege application login left at a vendor default.

That combination is the risk. compose.yaml files are meant to be copied to get a service running quickly, and a published database port with known superuser credentials removes the need for an attacker to exploit a software bug at all. Anyone who can reach the published PostgreSQL instance and knows the widely documented letta/letta pair holds the highest database privileges for that deployment.

The fix owners should look for is in the deployment configuration rather than in application code: remove the published database port where external access is not required, and stop shipping a known superuser password in the compose file. Operators who already deployed with the default file should treat the credential as compromised, change it, and check who has connected to the database.

Watch for an updated compose file or advisory from the Letta project and for reports of exposed instances in the wild. Until the default configuration changes, fresh installs that follow the file verbatim will keep recreating the same exposed superuser login.
