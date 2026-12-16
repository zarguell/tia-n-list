rule RandReaper_UEFI_Wiper_Artifacts {
    meta:
        author = "Tia N. List"
        date = "2026-12-16"
        status = "experimental"
        description = "RandReaper Rust UEFI/BIOS wiper artifacts reported by ESET: the Outlook_Installer.exe dropper, uefi_eraser.efi payload, received_file.png wallpaper, We Trust You post-wipe message and targeted EFI boot loaders. Derived from published case analysis, not validated against a live sample."
        reference = "https://thehackernews.com/2026/12/new-randreaper-uefi-wiper-targets.html"
        falsepositives = "Red-team rebuilds or research copies of the published ESET artifacts; administrative UEFI utilities that reference the standard boot loader names"
    strings:
        $installer = "Outlook_Installer.exe" ascii nocase
        $payload = "uefi_eraser.efi" ascii nocase
        $wallpaper = "received_file.png" ascii nocase
        $message = "We Trust You" ascii nocase
        $efi_boot = "bootx64.efi" ascii nocase
        $efi_ms = "bootmgfw.efi" ascii nocase
    condition:
        ($installer and ($payload or $wallpaper or $message)) or (($payload or $message) and ($efi_boot or $efi_ms))
}
