rule EAGERBEE_PhantomNet_HelloNet_Implants {
    meta:
        author = "Tia N. List"
        date = "2026-12-05"
        status = "experimental"
        description = "HelloNet espionage toolset (Kaspersky, 2026): EAGERBEE/ShadowRelay/PhantomNet service DLL names and hardcoded C2 domains/IPs observed in Russia and Belarus. Derived from public reporting, NOT validated against a live sample."
        reference = "https://securelist.com/eagerbee-phantomnet-2026-backdoors-hellonet/122145/"
        falsepositives = "Generic service names such as Irmon are common in Windows; require a distinctive DLL name or C2 string plus PE context and endpoint telemetry"
    strings:
        $svc_ntmssvc = "Ntmssvc" ascii nocase
        $svc_irmon = "Irmon" ascii nocase
        $dll_zomnet = "zomnet.dll" ascii nocase
        $dll_imsman = "imsman.dll" ascii nocase
        $dll_ntmsvers = "ntmsvers.dll" ascii nocase
        $dll_tsvipsrv = "tsvipsrv.dll" ascii nocase
        $c2_domain1 = "top.argshipgis.com" ascii nocase
        $c2_domain2 = "top.glongtim.com" ascii nocase
        $c2_ip1 = "45.89.229.19" ascii
        $c2_ip2 = "176.32.39.195" ascii
    condition:
        uint16(0) == 0x5A4D and (2 of ($dll_*) or (1 of ($dll_*) and 1 of ($c2_*)) or (1 of ($svc_*) and 1 of ($c2_*)))
}
