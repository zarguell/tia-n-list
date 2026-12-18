rule RandApp_DotNetAgent_Umpdc_Backdoor {
    meta:
        author = "Tia N. List"
        date = "2026-12-18"
        status = "experimental"
        description = "Hardcoded artifacts of the RandApp backdoors staged by the Iranian espionage campaign that serves lookalike CBS News and Atlantic Council invitation pages: the macOS DotNetAgent payload that installs the com.updatechecker.myrandapp LaunchAgent, and the Windows umpdc.dll stager that drops comdll.dll and aa.xml into C:\\ProgramData, registers CLSID {58FB76B9-AC85-4E55-AC04-427593B1D060} and creates the 'Check System Updates' scheduled task running DataExchangeHost.exe. Derived from the published case analysis - NOT validated against a live sample."
        reference = "https://www.iru.com/blog/randapp-iranian-espionage-campaign"
        falsepositives = "Update checkers or installers that create a task literally named 'Check System Updates'; require at least three of the listed artifacts and correlate with the RandApp lure domains or C2 paths /edr/ and /scf/api/"
    strings:
        $clsid = "58FB76B9-AC85-4E55-AC04-427593B1D060" ascii nocase
        $comdll = "comdll.dll" ascii nocase
        $exch = "DataExchangeHost.exe" ascii nocase
        $task = "Check System Updates" ascii
        $aa = "aa.xml" ascii
        $umpdc = "umpdc.dll" ascii nocase
        $agent = "com.updatechecker.myrandapp" ascii nocase
        $out = "/tmp/updatechecker.out" ascii
        $dir = "updatecheckerApp" ascii nocase
        $c2edr = "/edr/" ascii
        $c2scf = "/scf/api/" ascii
    condition:
        3 of them
}
