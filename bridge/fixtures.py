"""Switch 2 sample frames with synthetic device identifiers.

Connect log: clock sync (B1 written to FEC1), dump request (B2 04 FF B2),
then the device's full state dump (plus 2 Hz A9 status frames, one kept here).
"""

SPIKE_DUMP = [
    bytes.fromhex("a1 09 00 06 0b 17 16 39 a1"),                          # clock echo: 2026-11-23 22:57
    # Synthetic usage counters for demo sessions.
    bytes.fromhex("a2 13 01 db 00 cc 00 0c 00 03 00 02 f1 0b 00 00 00 46 a2"),
    bytes.fromhex("a2 0b 00 00 00 14 00 00 00 78 a2"),
    bytes.fromhex("a2 0d 00 00 00 03 00 08 00 01 00 00 a2"),
    bytes.fromhex("a3 08 01 01 90 00 cc a3"),                             # preset 1: 400 F / 204 C
    bytes.fromhex("a3 08 02 01 c2 00 e8 a3"),                             # preset 2: 450 F / 232 C
    bytes.fromhex("a3 08 03 01 db 00 f6 a3"),                             # preset 3: 475 F / 246 C
    bytes.fromhex("a3 08 04 01 f4 01 04 a3"),                             # preset 4: 500 F / 260 C
    bytes.fromhex("a3 08 05 02 1c 01 1a a3"),                             # preset 5: 540 F / 282 C
    bytes.fromhex("a5 05 01 c1 a5"), bytes.fromhex("a5 05 02 c1 a5"),
    bytes.fromhex("a5 05 03 f1 a5"), bytes.fromhex("a5 05 04 a1 a5"),
    bytes.fromhex("a5 05 05 c1 a5"),                                      # heating profile echoes
    bytes.fromhex("a7 06 01 00 1e a7"), bytes.fromhex("a7 06 02 00 50 a7"),
    bytes.fromhex("a7 06 03 00 46 a7"), bytes.fromhex("a7 06 04 00 3c a7"),
    bytes.fromhex("a7 06 05 00 1e a7"),                                   # hold-time echoes
    bytes.fromhex("aa 13 01 01 90 00 cc 00 01 72 00 bb 1e 00 00 00 00 00 aa"),  # custom curve pts 1-3
    bytes.fromhex("ab 13 01 00 00 00 00 00 00 00 00 00 00 00 00 00 00 ab"),     # custom curve pts 4-6 (empty)
    bytes.fromhex("ad 06 ff 00 00 ad"), bytes.fromhex("ae 06 00 ff 00 ae"),
    bytes.fromhex("af 06 00 00 ff af"),                                   # custom colors slots 1-3
    b"\xc1\x14Switch 2 Demo\x00\x00\x00\x00\xc1",                    # name chunk 1
    bytes.fromhex("c2 0f 00 00 00 00 00 00 00 00 00 00 00 00 c2"),        # name chunk 2 (empty)
    b"\xc3\x0b00000001\xc3",                                              # example serial
    bytes.fromhex("c4 0b 53 77 69 74 63 68 20 32 c4"),                    # info: "Switch 2"
]

SPIKE_A9 = bytes.fromhex("a9 14 00 03 00 01 0b 00 0f 00 00 56 0f 00 aa 00 2b 00 32 a9")
