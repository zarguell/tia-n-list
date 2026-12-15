import "hash"

rule SecretBlizzard_ShadowWraith_FrostyStash_Published_Samples {
    meta:
        author = "Tia N. List"
        date = "2026-12-15"
        status = "experimental"
        description = "Exact SHA-256 matches for the five .NET samples published by Microsoft on 11 December 2026: two ShadowWraith backdoor assemblies and the bridge, network and system components of the FrostyStash (STOCKSTAY) framework used by Secret Blizzard sub-clusters. Hash-only rule: no sample content was available for string extraction, so no generic behavioural strings are asserted."
        reference = "https://www.microsoft.com/en-us/security/blog/2026/12/11/shadowwraith-frostymorph-reverse-engineering-secret-blizzards-net-arsenal/"
        falsepositives = "None known: an exact match to a published state-actor sample hash; verify provenance before attributing an intrusion"
    condition:
        hash.sha256(0, filesize) == "c215f5a83d31fcf0e4c09866676c553a934c0885aed6914c41cbce9b56bc7f16" or
        hash.sha256(0, filesize) == "5e83b384a2f3d824611152e9dc7e7537b8f97908a9e86920ad83ecffa8687b71" or
        hash.sha256(0, filesize) == "2af7b513c05e76d7da5f75bb0a223c894a706c99ef2c2ddfe4eae542f95a08e0" or
        hash.sha256(0, filesize) == "dfd5cb91d06b9649d4cab500343af80ad1144a9e46641cc406f43dd169003c22" or
        hash.sha256(0, filesize) == "e1d16fb635060d23e889b0617d77f0cf06d00cc19b43a2c8b5ac53ac027ac722"
}
