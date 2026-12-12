rule WalletLink_Browser_Extension_Fraud_Kit {
    meta:
        author = "Tia N. List"
        date = "2026-12-11"
        status = "experimental"
        description = "Hunts artifacts of the WalletLink man-in-the-browser banking fraud kit disclosed by Cleafy and D3Lab: the Cloud-named Chrome extension ID, its Windows native messaging host, the ste_jstest2 campaign tag and the reported C2 domains. Derived from published reporting - NOT validated against a live sample."
        reference = "https://www.cleafy.com/cleafy-labs/walletlink-a-malicious-browser-extension-adapted-for-fraud-operations"
        falsepositives = "Legitimate extensions rarely reuse this exact identifier pair; require the campaign tag or native host alongside an extension or C2 artifact, and confirm on an affected banking endpoint."
    strings:
        $ext_id = "gghagmhimhgfeajfdmjkgmmehbokmglg" ascii nocase
        $native = "com.vn105rkj64.tr7qprrt7g" ascii nocase
        $name = "Cloud vn105rkj64" ascii nocase
        $campaign = "ste_jstest2" ascii nocase
        $c2_a = "sport9green2026.com" ascii nocase
        $c2_b = "cnd-lin-2026.com" ascii nocase
        $c2_c = "cdn2.info" ascii nocase
        $c2_d = "ext2.info" ascii nocase
    condition:
        ($ext_id and ($native or $name or $campaign))
        or (($c2_a or $c2_b or $c2_c or $c2_d) and ($native or $name or $campaign))
}
