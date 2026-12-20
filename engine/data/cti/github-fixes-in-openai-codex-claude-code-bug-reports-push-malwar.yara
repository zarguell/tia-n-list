rule Fake_GitHub_Fix_PowerShell_Fragment_Loader {
  meta:
    author = "Tia N. List"
    date = "2026-12-20"
    status = "experimental"
    description = "Matches the fragment-assembled PowerShell loader used in fake fixes posted to GitHub bug reports: Invoke-Expression/Invoke-RestMethod with a split syslog.sbs hostname, or the loader host and runtime.exe payload name. Derived from case reporting, not validated against a live sample."
    reference = "https://www.bleepingcomputer.com/news/security/github-fixes-in-openai-codex-claude-code-bug-reports-push-malware/"
    falsepositives = "Benign PowerShell format-string tricks with irm/iex; confirm the assembled host and the source of the command"
  strings:
    $ps1 = "iex (irm" ascii nocase
    $frag1 = "s{0}slog.{1}bs" ascii nocase
    $frag2 = "s{0}log.s{1}" ascii nocase
    $fmt = " -f " ascii
    $host = "syslog.sbs" ascii nocase
    $loader = "runtime.exe" ascii nocase
    $ip = "135.126.63.96" ascii
  condition:
    ($ps1 and ($frag1 or $frag2) and $fmt) or ($host and ($loader or $ip))
}
