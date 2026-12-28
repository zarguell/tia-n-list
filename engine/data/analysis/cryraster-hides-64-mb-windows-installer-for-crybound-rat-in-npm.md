SafeDep researchers disclosed a malware campaign dubbed CryRaster that distributes a Windows remote access trojan, CryBound RAT, through three seemingly harmless npm packages. The kit hides a 64 MB Windows installer in an npm package's SVG logo, according to the report.

The malware kit is split across the three packages so that no single package detonates the attack, a structure aimed at defeating per-package analysis. The three packages have been taken down from npm.

Anyone who installed the implicated packages before removal should treat the host as potentially compromised and hunt for CryBound RAT artifacts rather than relying on package removal alone. Watch for SafeDep to name the three packages and publish indicators, since the available excerpt ends before listing them.
