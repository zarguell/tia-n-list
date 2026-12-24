rule AIDownloadHijack_RuntimeBroker_Bot {
    meta:
        author = "Tia N. List"
        date = "2026-12-24"
        status = "experimental"
        description = "Artifacts of the December 2026 AI-assisted download-site hijacking loader setup-instaler.exe and its RuntimeBroker.exe remote-control bot: mutex, staged path, C2 domains, scheduled task names and published SHA-256. Derived from published Censys analysis, not validated against a live sample."
        reference = "https://censys.com/blog/agentic-offensive-framework-rom-game-mod-malware/"
        falsepositives = "Sandbox or research copies of the published loader; security tooling quoting the published indicators"
    strings:
        $mutex = "Global\\RuntimeBrokerAds" ascii nocase
        $path = "C:\\ProgramData\\Windows\\Microsoft\\RuntimeBroker.exe" ascii nocase
        $loader = "setup-instaler.exe" ascii nocase
        $c2_1 = "moooooooooooops.cv" ascii nocase
        $c2_2 = "intelij.cv" ascii nocase
        $c2_3 = "msicenterservice.com" ascii nocase
        $c2_4 = "mops.to" ascii nocase
        $task_1 = "ProgramDataUpdate" ascii
        $task_2 = "ScheduledDef" ascii
        $task_3 = "MicrosoftUpdaterMachineCore" ascii
        $task_4 = "SvcRestartTaskWindowsLogins" ascii
        $sha256 = "246359a93a19e01aa6e340a8de4aa7991a92a38b7218824d8c975a28f2cfd211" ascii nocase
    condition:
        ($mutex or $path or $loader) and (2 of ($c2_*, $task_*) or $sha256)
}
