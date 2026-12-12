eSentire disclosed a Microsoft Store app campaign delivering Vinci RAT, a previously undocumented PowerShell backdoor that gives operators persistent control over Windows computers. The intrusion chain used search redirection to a bogus snipping-tool site, a Microsoft-signed installer named Snipping-Tool.exe, an obfuscated Electron application, and remotely delivered PowerShell payloads.

The Microsoft signature belonged to the store installer and did not establish publisher legitimacy. Victims reported unfamiliar applications appearing in Windows startup programs.

Remove the malicious app, hunt for PowerShell payloads and startup entries, and treat store-distributed installers as a supply-chain risk until independently verified.
