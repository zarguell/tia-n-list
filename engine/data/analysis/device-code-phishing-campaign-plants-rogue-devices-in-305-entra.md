An ongoing device code phishing campaign has registered more than 400 rogue Windows devices inside Microsoft Entra ID tenants at 305 organizations, according to reporting via BleepingComputer and Huntress. Victims are tricked into completing a legitimate-looking device code flow, after which the attacker-held device persists as a trusted endpoint inside the victim tenant and holds access to the Microsoft 365 account.

The persistence angle is what makes this more than routine credential phishing. A rogue registered device survives password resets and keeps session material the attacker can reuse, so cleanup means finding and removing the unknown device objects, not just resetting the user.

Watch for Huntress or Microsoft to publish detector guidance and for the victim count to move. Entra admins should audit device registrations for unfamiliar Windows endpoints and consider blocking or tightly constraining the device code flow where it is not needed.
