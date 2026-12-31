Google is rolling out hybrid post-quantum key exchange X25519MLKEM768 as the preferred TLS 1.3 mechanism on Android 12 and higher, pairing classical X25519 with NIST's ML-KEM-768. The move targets harvest-now-decrypt-later risk against future quantum computers.

This is a client-side default change, so protection accrues as devices update. Enterprises should ensure their TLS endpoints accept the hybrid group and that middleboxes do not break negotiation.

Watch for adoption metrics and any compatibility issues reported by app developers.
