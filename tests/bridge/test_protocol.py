"""Unit tests for bridge.protocol: port of tests/protocol.test.mjs + spike decodes."""

import unittest
from datetime import datetime, timedelta, timezone

from bridge import protocol
from bridge.protocol import ProtocolError
from bridge import fixtures

IDLE = bytes.fromhex("a914000100011c000f0000560f00aa0064aa3ca9")
HEAT = bytes.fromhex("a914000500011caa0f0000690f3caa0064aa3ca9")


def hx(s):
    """Hex literal -> bytes, mirroring the JS test helper `h`."""
    return bytes.fromhex(s)


class TestConstants(unittest.TestCase):
    def test_uuids(self):
        self.assertEqual(protocol.UUIDS["control"], "0000fee7-0000-1000-8000-00805f9b34fb")
        self.assertEqual(protocol.UUIDS["write"], "0000fec1-0000-1000-8000-00805f9b34fb")
        self.assertEqual(protocol.UUIDS["notify"], "0000fec2-0000-1000-8000-00805f9b34fb")
        self.assertEqual(protocol.UUIDS["deviceInfo"], "0000180a-0000-1000-8000-00805f9b34fb")
        self.assertEqual(protocol.UUIDS["battery"], "0000180f-0000-1000-8000-00805f9b34fb")

    def test_limit_ranges_match_js(self):
        self.assertEqual(protocol.LIMITS["tempF"], (250, 650))
        self.assertEqual(protocol.LIMITS["tempC"], (121, 343))
        self.assertEqual(protocol.LIMITS["holdS"], (10, 90))
        self.assertEqual(protocol.LIMITS["autoShutoffMin"], (5,  60))
        self.assertEqual(protocol.LIMITS["brightness"], (0, 100))
        self.assertEqual(protocol.LIMITS["sessionExtend"], (0, 9))
        self.assertEqual(protocol.LIMITS["presets"], (1, 5))

    def test_led_modes_and_profiles(self):
        self.assertEqual(protocol.LED_MODES[protocol.LED_MODE_CUSTOM], "Custom color")
        self.assertEqual(len(protocol.LED_MODES), 35)
        # Official app bundle (drdabber.app, read 2026-12-12): the 2024
        # holiday modes returned, plus the Christmas 2026 set.
        self.assertEqual(protocol.LED_MODES[18], "Candy Cane")
        self.assertEqual(protocol.LED_MODES[19], "Deck the Halls")
        self.assertEqual(protocol.LED_MODES[34], "Poinsettia")
        self.assertEqual(protocol.LED_MODES[35], "Icicles")
        self.assertEqual(protocol.LED_MODES[36], "Sleigh Bells")
        self.assertEqual(protocol.LED_MODES[37], "Wintergreen")
        self.assertEqual(protocol.ON, 0xAA)
        self.assertEqual(protocol.OFF, 0x00)
        self.assertEqual(protocol.UNIT_F, 0x0F)
        self.assertEqual(protocol.UNIT_C, 0x0C)
        self.assertEqual(protocol.HEATING_PROFILES, {0xA1: "Steady", 0xB1: "Ascent", 0xC1: "Descent",
                                                     0xD1: "Valley", 0xE1: "Hill"})

    def test_temp_conversions_match_hardware_frames(self):
        self.assertEqual(protocol.f_to_c(475), 246)   # from b3080301db00f6b3
        self.assertEqual(protocol.f_to_c(650), 343)
        self.assertEqual(protocol.f_to_c(250), 121)
        self.assertEqual(protocol.c_to_f(343), 649)  # 650 F rounds to 343 C, reversing gives 649.4
        # JS Math.round is half-toward-+inf; the port keeps that even though the
        # temp ranges never land on an exact .5 (9c/5 always ends in .0/.2/.4/.6/.8).
        self.assertEqual(protocol.c_to_f(125), 257)   # 225 + 32
        self.assertEqual(protocol.c_to_f(121), 250)   # 217.8 + 32 = 249.8 -> 250


def _settings_object():
    """Port of the JS `decodeFrame(IDLE)`: fields encode_settings echoes from."""
    return protocol.decode_frame(IDLE)


class TestStatus(unittest.TestCase):
    def test_status_parse_idle_frame_captured_on_hardware(self):
        s = protocol.decode_frame(IDLE)
        self.assertEqual(s["type"], "status")
        self.assertEqual(s["preset"], 1)
        self.assertFalse(s["heating"])
        self.assertEqual(s["currentTemp"], 86)
        self.assertEqual(s["unit"], "F")
        self.assertEqual(s["battery"], 100)
        self.assertTrue(s["charging"])
        self.assertEqual(s["brightness"], 60)
        self.assertTrue(s["haptic"])
        self.assertEqual(s["autoShutoffMin"], 15)
        self.assertEqual(s["ledMode"], 28)
        self.assertEqual(protocol.LED_MODES[s["ledMode"]], "Purple Urkle")

    def test_status_parse_heating_frame_captured_on_hardware(self):
        s = protocol.decode_frame(HEAT)
        self.assertTrue(s["heating"])
        self.assertEqual(s["preset"], 5)
        self.assertEqual(s["currentTemp"], 105)
        self.assertEqual(s["sessionLeftSec"], 60)
        self.assertEqual(s["battery"], 100)

    def test_malformed_frames_degrade_instead_of_throwing(self):
        self.assertEqual(protocol.decode_frame(IDLE[:-1])["type"], "malformed_status")
        with self.assertRaises(ProtocolError):
            protocol.decode_frame(b"")

    def test_base_fields_present_on_status(self):
        # wellFormed holds: len byte matches, both op bytes present — plus base fields.
        s = protocol.decode_frame(IDLE)
        self.assertEqual(s["flags"], IDLE[2])
        self.assertIn("raw", s)
        self.assertEqual(s["hex"], IDLE.hex())
        self.assertEqual(s["opcode"], 0xA9)


class TestSettings(unittest.TestCase):
    def setUp(self):
        self.st = _settings_object()

    def test_settings_frame_matches_hardware_confirmed_frame(self):
        self.assertEqual(protocol.encode_settings(self.st, {"preset": 2}).hex(),
                         "b914000200001c000f0f00aa003c0000000000b9")
        self.assertEqual(protocol.encode_settings(self.st, {"heating": True})[10], 0xAA)
        self.assertEqual(protocol.encode_settings(self.st, {"unit": "C"})[9], 0x0C)
        self.assertEqual(protocol.encode_settings(self.st, {"brightness": 40})[13], 0x28)
        self.assertEqual(protocol.encode_settings(self.st, {"ledMode": 0})[6], 0)
        self.assertEqual(protocol.encode_settings(self.st, {"ledMode": 34})[6], 34)

    def test_single_change_leaves_other_bytes_identical(self):
        f = protocol.encode_settings(self.st, {"heating": True})
        base = protocol.encode_settings(self.st, {})
        diffs = sum(1 for a, b in zip(f, base) if a != b)
        self.assertEqual(diffs, 1)
        self.assertEqual(f[10], 0xAA)

    def test_settings_rejects_out_of_range_values(self):
        for bad in [{"preset": 6}, {"brightness": 101}, {"autoShutoffMin": 2}, {"autoShutoffMin": 61},
                    {"ledMode": 22}, {"ledMode": 38}, {"ledMode": -1},
                    {"unit": "K"}, {"sessionExtend": 10}]:
            with self.subTest(bad=bad):
                with self.assertRaises(ProtocolError):
                    protocol.encode_settings(self.st, bad)

    def test_settings_deliberate_float_mode_normalizes(self):
        """JS cannot tell 18.0 from 18 (Number.isInteger(18.0) is true),
        so the Python twin must accept integral floats too — a raw
        `f[6] = 18.0` used to raise a cryptic TypeError at frame assembly.
        Non-integral floats stay rejected like every unknown write."""
        self.assertEqual(protocol.encode_settings(self.st, {"ledMode": 18.0})[6], 18)
        with self.assertRaises(ProtocolError):
            protocol.encode_settings(self.st, {"ledMode": 22.5})

    def test_settings_echo_unknown_led_mode(self):
        """A newer firmware's unnamed mode must not block unrelated writes.

        The echoed current mode passes through (any byte 0..255); a byte
        that cannot fit the frame still raises; deliberate changes stay
        known-modes-only (the picker offers no others).
        """
        st38 = dict(self.st, ledMode=38)
        self.assertEqual(protocol.encode_settings(st38, {"brightness": 40})[6], 38)
        self.assertEqual(protocol.encode_settings(st38, {})[6], 38)
        st999 = dict(self.st, ledMode=999)
        with self.assertRaises(ProtocolError):
            protocol.encode_settings(st999, {})
        with self.assertRaises(ProtocolError):
            protocol.encode_settings(self.st, {"ledMode": 38})

    def test_settings_requires_status(self):
        with self.assertRaises(ProtocolError):
            protocol.encode_settings(None, {})


class TestEncoders(unittest.TestCase):
    def test_preset_temp_frames(self):
        # Hardware-verified frame: preset 3 at 475 F encodes both F and C targets.
        self.assertEqual(protocol.encode_set_preset_temp(3, 475).hex(), "b3080301db00f6b3")
        for slot, temp in [(0, 475), (6, 475), (3, 249), (3, 651), (3, 250.5)]:
            with self.subTest(slot=slot, temp=temp):
                with self.assertRaises(ProtocolError):
                    protocol.encode_set_preset_temp(slot, temp)
        self.assertEqual(protocol.encode_set_preset_temp(1, 650).hex(), "b30801028a0157b3")
        self.assertEqual(protocol.encode_set_preset_temp(1, 250).hex(), "b3080100fa0079b3")

    def test_cleaning_frame_matches_hardware_frame(self):
        self.assertEqual(protocol.encode_cleaning(True).hex(), "c604aac6")
        self.assertEqual(protocol.encode_cleaning(False).hex(), "c60400c6")

    def test_request_dump(self):
        self.assertEqual(protocol.REQUEST_DUMP.hex(), "b204ffb2")

    def test_clock_sync_fixed_date(self):
        # 2026-11-23T22:57Z — matches the A1 clock echo in the spike dump.
        clock = protocol.clock_sync(datetime(2026, 11, 23, 22, 57, tzinfo=timezone.utc))
        self.assertEqual(len(clock), 9)
        self.assertEqual(clock[0], 0xB1)
        self.assertEqual((clock[2] << 8) | clock[3], 0x07EA)
        self.assertEqual(clock[4], 11)
        self.assertEqual(clock[5], 23)
        self.assertEqual(clock[6], 22)
        self.assertEqual(clock[7], 57)
        self.assertEqual(clock.hex(), "b10907ea0b171639b1")

    def test_clock_sync_converts_to_utc(self):
        # 23:57+01:00 is 22:57Z — same frame as the fixed-date test.
        clock = protocol.clock_sync(datetime(2026, 11, 23, 23, 57,
                                             tzinfo=timezone(timedelta(hours=1))))
        self.assertEqual(clock.hex(), "b10907ea0b171639b1")

    def test_clock_sync_defaults_to_now(self):
        clock = protocol.clock_sync()
        self.assertEqual(len(clock), 9)
        self.assertEqual(clock[0], 0xB1)
        self.assertEqual(clock[8], 0xB1)

    def test_hold_time_frames(self):
        # b7 06 slot s16 b7 layout mirrors the a7 echo captured on hardware.
        self.assertEqual(protocol.encode_set_hold_time(3, 50).hex(), "b706030032b7")
        with self.assertRaises(ProtocolError):
            protocol.encode_set_hold_time(3, 9)
        with self.assertRaises(ProtocolError):
            protocol.encode_set_hold_time(3, 91)

    def test_heating_profile_frames(self):
        self.assertEqual(protocol.encode_set_heating_profile(2, 0xB1).hex(), "b50502b1b5")
        with self.assertRaises(ProtocolError):
            protocol.encode_set_heating_profile(2, 0x42)
        with self.assertRaises(ProtocolError):
            protocol.encode_set_heating_profile(9, 0xA1)

    def test_custom_color_frames(self):
        self.assertEqual(protocol.encode_custom_color(1, 255, 0, 128).hex(), "bd06ff0080bd")
        self.assertEqual(protocol.encode_custom_color(2, 0, 255, 0).hex(), "be0600ff00be")
        self.assertEqual(protocol.encode_custom_color(3, 0, 0, 255).hex(), "bf060000ffbf")

    def test_device_name_frames(self):
        c1, c2 = protocol.encode_device_name("Switch 2")
        self.assertEqual(len(c1), 20)
        self.assertEqual(len(c2), 15)
        self.assertEqual(c1[0], 0xD1)
        self.assertEqual(c2[0], 0xD2)
        self.assertEqual(c1[2:10].decode(), "Switch 2")

    def test_device_name_max_length(self):
        c1, c2 = protocol.encode_device_name("a" * 29)
        self.assertEqual(len(c1), 20)
        self.assertEqual(len(c2), 15)
        long_c1, long_c2 = protocol.encode_device_name("a" * 40)
        self.assertEqual(long_c1[2:19].decode(), "a" * 17)
        self.assertEqual(long_c2[2:-1].decode().rstrip("\x00"), "a" * 12)

    def test_frame_layout(self):
        # [op, len, *payload, op] with len = payload+3
        self.assertEqual(protocol.frame(0x99, [1, 2, 3]).hex(), "990601020399")


class TestDecode(unittest.TestCase):
    def test_notification_decoders_against_captured_frames(self):
        cleaning = protocol.decode_frame(hx("f105aa1df1"))
        self.assertEqual((cleaning["active"], cleaning["secondsLeft"]), (True, 29))

        aa = protocol.decode_frame(hx("aa130301db00f600020d0111320000000000aa"))
        self.assertEqual(aa["type"], "custom_profile")
        self.assertEqual(aa["preset"], 3)
        self.assertEqual(aa["points"][0]["tempF"], 475)
        self.assertEqual(aa["points"][0]["tempC"], 246)

        # a7 echo captured on hardware: slot 3, 50 s
        hold = protocol.decode_frame(hx("a706030032a7"))
        self.assertEqual((hold["preset"], hold["seconds"]), (3, 50))

        # a3 preset-temp echo layout per switch-studio: a3 07 slot ff16 cc16 a3
        a3 = protocol.decode_frame(hx("a3070301db00f6a3"))
        self.assertEqual((a3["preset"], a3["tempF"], a3["tempC"]), (3, 475, 246))

        an = protocol.decode_frame(hx("a21401db00f6000300020064b11c00320002"))
        self.assertEqual(an["type"], "analytics")
        self.assertEqual(an["subtype"], 0x14)
        self.assertEqual(an["favoriteTempF"], 475)
        self.assertEqual(an["favoriteTempC"], 246)
        self.assertEqual(an["totalHeatingCycles"], 3)
        self.assertEqual(an["mostCyclesInADay"], 2)
        self.assertEqual(an["totalChargeCycles"], 100)
        self.assertEqual(an["favoriteHeatingProfile"], 0xB1)
        self.assertEqual(an["favoriteLightMode"], 28)
        self.assertEqual(an["totalTimeMin"], 50)
        self.assertEqual(an["totalDeviceResets"], 2)

        name1 = protocol.decode_frame(hx("c1034fc1"))
        self.assertEqual(name1["type"], "name_chunk")
        self.assertTrue(name1["first"])

        info = protocol.decode_frame(hx("c40a") + "V2.0.0 B".encode())
        self.assertEqual(info["type"], "info")
        self.assertEqual(info["text"], "V2.0.0 B")

    def test_unknown_opcode_is_reported_not_fatal(self):
        u = protocol.decode_frame(hx("99deadbeef99"))
        self.assertEqual(u["type"], "unknown")


class TestSpikeDecodes(unittest.TestCase):
    def test_decode_spike_a9(self):
        f = protocol.decode_frame(fixtures.SPIKE_A9)
        self.assertEqual(f["type"], "status")
        self.assertEqual((f["preset"], f["ledMode"], f["heating"]), (3, 11, False))
        self.assertEqual((f["currentTemp"], f["unit"], f["battery"]), (86, "F", 43))
        # Byte-verified: d14=0xAA in this capture → haptic True. This corrects the
        # pre-flight ruling, which mis-indexed d14 as 0x00 (confirmed with controller).
        self.assertEqual((f["haptic"], f["sessionExtend"], f["brightness"]), (True, 0, 50))
        self.assertEqual((f["autoShutoffMin"], f["autoShutoffRemainMin"], f["sessionLeftSec"]), (15, 0, 0))

    def test_decode_spike_dump(self):
        decoded = [protocol.decode_frame(f) for f in fixtures.SPIKE_DUMP]
        # First occurrence wins, so subtype-19/11/13 analytics and each preset stay
        # reachable (a last-wins dict would keep only the *last* analytics frame).
        by = {}
        for f in decoded:
            by.setdefault(f["type"], f)
        self.assertEqual(by["analytics"]["totalHeatingCycles"], 12)   # a2 subtype 19
        self.assertEqual(by["analytics"]["favoriteHoldTime"], 70)
        self.assertEqual(by["preset_temp"]["tempF"], 400)               # slot 1
        self.assertEqual(min((f for f in decoded if f["type"] == "preset_temp" and f["preset"] == 5),
                             key=lambda f: f["tempF"])["tempF"], 540)
        self.assertEqual(by["heating_profile"]["preset"], 1)            # at least one echoes
        self.assertEqual(by["hold_time"]["preset"], 1)
        self.assertEqual(by["name_chunk"]["chunk"], b"Switch 2 Demo\x00\x00\x00\x00")
        self.assertEqual(by["serial"]["serial"], "00000001")
        self.assertEqual(by["info"]["text"], "Switch 2")

    def test_decode_a9_unit_c(self):
        # same layout as SPIKE_A9 but byte 12 = 0x0C and temp in C
        f = protocol.decode_frame(bytes.fromhex(
            "a9 14 00 03 00 01 0a 00 0f 00 00 32 0c 00 aa 00 2b 00 32 a9"))
        self.assertEqual((f["unit"], f["currentTemp"]), ("C", 50))

    def test_decode_malformed_status(self):
        self.assertEqual(protocol.decode_frame(bytes.fromhex("a9 08 00 03 a9"))["type"],
                         "malformed_status")

    def test_truncated_frames_raise(self):
        # non-A9 frames with too few bytes raise instead of mis-reading.
        with self.assertRaises(ProtocolError):
            protocol.decode_frame(hx("a30341a3"))       # preset_temp needs >= 7
        with self.assertRaises(ProtocolError):
            protocol.decode_frame(hx("a70305a7"))       # hold_time needs >= 5

    def test_decode_spike_dump_all_types(self):
        ok = {"clock", "analytics", "preset_temp", "heating_profile",
              "hold_time", "custom_profile", "custom_profile_marker",
              "custom_color", "name_chunk", "serial", "info",
              "malformed_status", "unknown"}
        for f in fixtures.SPIKE_DUMP:                      # cast of Review Focus #1
            with self.subTest(frame=f.hex()):
                self.assertIn(protocol.decode_frame(f)["type"], ok)

    def test_decode_custom_color_echoes(self):
        # AD/AE/AF: the custom LED color echoes (slot r g b), one per
        # color slot. Lived as "unknown" in the log until live testing
        # flagged them; now they decode first-class so the frame log
        # reads honestly. (Splice: the AD frame reuses the spike bytes.)
        f = protocol.decode_frame(hx("ad 06 ff 00 00 ad"))
        self.assertEqual((f["type"], f["preset"], f["r"], f["g"], f["b"]),
                         ("custom_color", 1, 255, 0, 0))
        f = protocol.decode_frame(hx("ae 06 00 ff 00 ae"))
        self.assertEqual((f["type"], f["preset"], f["r"], f["g"], f["b"]),
                         ("custom_color", 2, 0, 255, 0))
        f = protocol.decode_frame(hx("af 06 00 00 ff af"))
        self.assertEqual((f["type"], f["preset"]), ("custom_color", 3))
        self.assertTrue(f["b"] == 255)

    def test_decode_spike_dump_has_no_unknown_left(self):
        # With AD/AE/AF first-class, every frame in the real capture
        # decodes to a known type: "unknown" in the dump would now be a
        # regression (a frame we stopped modeling).
        for f in fixtures.SPIKE_DUMP:
            with self.subTest(frame=f.hex()):
                self.assertNotEqual(protocol.decode_frame(f)["type"], "unknown")

    def test_empty_raises(self):
        with self.assertRaises(ProtocolError):
            protocol.decode_frame(b"")


if __name__ == "__main__":
    unittest.main()
