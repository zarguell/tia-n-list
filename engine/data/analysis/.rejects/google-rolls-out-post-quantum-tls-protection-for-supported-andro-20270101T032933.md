Google is rolling out hybrid post-quantum key exchange X25519MLKEM768 as the preferred TLS 1.3 mechanism on supported Android 12 and newer devices, pairing classical X25519 with NIST ML-KEM-768 to resist future quantum decryption.

The change protects TLS traffic against store-now-decrypt-later attacks once cryptographically relevant quantum computers arrive. It is a client-side default, so the benefit depends on servers supporting the hybrid exchange.

Track adoption metrics and any compatibility regressions in older TLS stacks and middleboxes that may not tolerate the larger key shares.
