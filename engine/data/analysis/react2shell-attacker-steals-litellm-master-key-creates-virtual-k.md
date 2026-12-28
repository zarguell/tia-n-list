Broadcom researchers detailed a campaign, active Oct. 10 to 16, 2026, in which an unknown actor targeted AI infrastructure to steal credentials and compromise cloud accounts, using a single IP address. The Hacker News reports the activity under the React2Shell heading and says the attacker stole a LiteLLM master key.

With that master key, the attacker created a virtual key carrying a $1 million budget, according to the report title and Broadcom findings. A LiteLLM master key is the control credential for the gateway, so its theft matters more than the compromise of a single application key: it can be used to mint new virtual keys and spend against the deployment.

Operators should treat any LiteLLM master key exposed during the Oct. 10 to 16 window as compromised, revoke and rotate it, and audit virtual keys created in that period for unauthorized budgets. Watch for Broadcom's full indicator set and for confirmation of which LiteLLM deployments the single source IP reached.
