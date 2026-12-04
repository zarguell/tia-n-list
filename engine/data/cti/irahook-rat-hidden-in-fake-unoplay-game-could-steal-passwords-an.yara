rule IRAHook_UnoPlay_Java_RAT {
    meta:
        author = "Tia N. List"
        date = "2026-12-04"
        status = "experimental"
        description = "IRAHook is the Java RAT and stealer delivered by a fake UnoPlay game installer (UnoPlay-Setup-1.0.0.exe) that wraps an Electron loader around an obfuscated JAR run through javaw.exe. The recovered code carries hidden-desktop (HVNC) channel markers, selective keylogging and shell command tokens, and resolves its command-and-control endpoint from the ewa text record of the ENS name el.turko.eth through public Ethereum JSON-RPC providers before switching to a WebSocket channel. Derived from published case analysis - NOT validated against a live sample."
        reference = "https://blog.gdatasoftware.com/2026/12/38519-irahook-electron-java-rat"
        reference_investigation = "https://walliez.xyz/unoplaytogether"
        falsepositives = "Other Java HVNC or remote-control toolkits that reuse the same channel marker vocabulary, and obfuscated Java game launchers that ship an ENS resolver; require the ENS name or at least two channel markers and corroborate with a javaw.exe process whose parent is an Electron application in a user-writable path"
    strings:
        $ens_name = "el.turko.eth" ascii nocase
        $hvnc_start = "HVNC_STARTED" ascii
        $hvnc_clip_get = "HVNC_CLIP_GET" ascii
        $hvnc_clip_set = "HVNC_CLIP_SET" ascii
        $keylog_token = ".keylog_start" ascii
        $shell_token = ".shutdown" ascii
    condition:
        $ens_name or 2 of ($hvnc_start, $hvnc_clip_get, $hvnc_clip_set, $keylog_token, $shell_token)
}
