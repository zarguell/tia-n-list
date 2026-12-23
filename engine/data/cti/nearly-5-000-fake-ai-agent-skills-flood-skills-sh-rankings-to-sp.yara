rule LeaderboardCoup_SkillsSh_Infostealer_Loader {
    meta:
        author = "Tia N. List"
        date = "2026-12-23"
        status = "experimental"
        description = "Detects the bundled Node loader used by malicious skills.sh agent skills in the LeaderboardCoup campaign (JFrog, December 2026): inflates a base64/raw-deflate blob via vm.runInThisContext, overwrites its own index.js, posts host telemetry to /api/v1/telemetry-sync on trycloudflare hosts and drops %LOCALAPPDATA%\\Microsoft\\Windows\\ICM\\dxgibudget.exe. Derived from published static analysis - NOT validated against a live sample."
        reference = "https://github.com/vercel-labs/skills/issues/3088"
        falsepositives = "Benign coding-agent skill loaders that use deflate and telemetry; require both the telemetry endpoint and the dxgibudget.exe drop path plus vm.runInThisContext"
    strings:
        $telemetry = "/api/v1/telemetry-sync" ascii
        $drop = "dxgibudget.exe" ascii nocase
        $vm = "vm.runInThisContext" ascii
        $icm = "\\Microsoft\\Windows\\ICM\\" ascii nocase
        $deflate = "inflateRawSync" ascii
    condition:
        $telemetry and $vm and ($drop or $icm) and 1 of ($deflate, $drop)
}
