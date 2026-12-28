Unknown actors pushed nine malicious versions of the Python library adalflow to PyPI over about two hours on Dec. 24, 2026, according to StepSecurity findings reported by The Hacker News. The backdoored releases were versions 1.1.5 through 1.1.13 and carried a credential stealer.

The stealer targets AI API keys, cloud credentials and SSH material, which puts developer machines and CI environments that installed the affected versions at risk well beyond ordinary application data. The reported ability of the stealer to survive uninstallation makes simple removal of the package an unreliable cleanup step on its own.

Anyone who installed adalflow 1.1.5 to 1.1.13 during the Dec. 24 window should treat credentials present on that host as exposed, rotate AI and cloud keys and SSH credentials, and look for the persistence mechanism StepSecurity describes. Watch for StepSecurity follow-up on how the backdoor was introduced and whether downstream projects pinned the affected releases.
