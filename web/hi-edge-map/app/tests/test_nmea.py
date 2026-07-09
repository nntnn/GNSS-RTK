import math

import pytest

from hi_edge_map.nmea import parse_nmea, verify_checksum


def test_nofix_gga_is_valid_checksum_and_no_fix():
    parsed = parse_nmea("$GNGGA,,,,,,0,,,,,,,,*78")

    assert parsed["checksum_valid"] is True
    assert parsed["checksum_scheme"] == "nmea_xor"
    assert parsed["sentence_type"] == "GGA"
    assert parsed["fix_quality"] == 0
    assert parsed["fix_state"] == "no_fix"
    assert parsed["latitude"] is None
    assert parsed["longitude"] is None


def test_valid_gga_extracts_position():
    line = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"
    parsed = parse_nmea(line)

    assert verify_checksum(line) is True
    assert parsed["checksum_scheme"] == "nmea_xor"
    assert parsed["fix_state"] == "valid"
    assert parsed["fix_quality"] == 1
    assert parsed["satellites_used"] == 8
    assert parsed["latitude"] == pytest.approx(48.1173)
    assert parsed["longitude"] == pytest.approx(11.5166667)


def test_korea_gga_extracts_ansan_area_position():
    line = "$GPGGA,123519,3720.0400,N,12650.2800,E,1,12,0.8,30.0,M,0.0,M,,*4F"
    parsed = parse_nmea(line)

    assert verify_checksum(line) is True
    assert parsed["fix_state"] == "valid"
    assert parsed["latitude"] == pytest.approx(37.334)
    assert parsed["longitude"] == pytest.approx(126.838)


def test_rmc_invalid_status_does_not_create_position():
    parsed = parse_nmea("$GPRMC,123520,V,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W*77")

    assert parsed["rmc_valid"] is False
    assert parsed["fix_state"] == "no_fix"


def test_malformed_sentences_are_classified_without_throwing():
    fragment = parse_nmea("not-nmea")

    assert fragment["parser_error"] == "framer_fragment"
    assert fragment["checksum_valid"] is None
    assert fragment["checksum_scheme"] is None
    assert parse_nmea("$GPGGA\x01*00")["parser_error"] == "control_char"
    assert parse_nmea("$" + "A" * 300, max_line_length=80)["parser_error"] == "line_too_long"


def test_gsv_snrs_use_each_satellite_snr_field():
    line = "$GPGSV,2,1,08,01,40,083,41,02,17,308,42,03,13,172,43,04,09,301,39*77"
    parsed = parse_nmea(line)

    assert parsed["sentence_type"] == "GSV"
    assert parsed["snrs"] == [41, 42, 43, 39]


def test_vendor_hash_sentence_is_preserved_without_parser_error():
    line = "#INSPVAXA,COM1,21071,36.0,FINE,2420,216797.200;INS_ALIGNMENT_COMPLETE*abc123"
    parsed = parse_nmea(line)

    assert parsed["sentence_type"] == "INSPVAXA"
    assert parsed["talker"] == "#"
    assert parsed["checksum_valid"] is None
    assert parsed["checksum_scheme"] == "vendor_crc_unverified"
    assert parsed["parser_error"] is None


def test_inspvaxa_extracts_motion_fields():
    line = "#INSPVAXA,COM1,21071,87.0,FINE,2425,282411.180,679737,1,18;INS_ALIGNMENT_COMPLETE,INS_PSRSP,37.47995011227,126.88843255573,9.6687,22.5882,-0.0146,-0.0062,-0.0118,-2.422209129,-0.754568645,126.923850060,1.7034,1.5763,1.9009,0.0423,0.0412,0.0385,0.654674768,0.810940325,2.263000727,201,0*5add87ad"

    parsed = parse_nmea(line)

    assert parsed["sentence_type"] == "INSPVAXA"
    assert parsed["motion_source"] == "INSPVAXA"
    assert parsed["motion_valid"] is True
    assert parsed["ins_status"] == "INS_ALIGNMENT_COMPLETE"
    assert parsed["position_type"] == "INS_PSRSP"
    assert parsed["undulation_m"] == pytest.approx(22.5882)
    assert parsed["vn_mps"] == pytest.approx(-0.0146)
    assert parsed["ve_mps"] == pytest.approx(-0.0062)
    assert parsed["vu_mps"] == pytest.approx(-0.0118)
    assert parsed["horizontal_speed_mps"] == pytest.approx(((-0.0146) ** 2 + (-0.0062) ** 2) ** 0.5)
    assert parsed["speed_kmh"] == pytest.approx((((-0.0146) ** 2 + (-0.0062) ** 2) ** 0.5) * 3.6)
    assert parsed["course_deg"] == pytest.approx((math.degrees(math.atan2(-0.0062, -0.0146)) + 360.0) % 360.0)
    assert parsed["azimuth_deg"] == pytest.approx(126.923850060)
    assert parsed["lat_sigma_m"] == pytest.approx(1.7034)
    assert parsed["extended_solution_status"] == "201"
    assert parsed["time_since_update_s"] == pytest.approx(0.0)


def test_inspvaxa_aligning_none_marks_motion_invalid():
    line = "#INSPVAXA,COM1,21071,89.0,FINE,2425,282128.760,397317,0,18;INS_ALIGNING,NONE,0.00000000000,0.00000000000,-17.0000,17.0000,0.0000,0.0000,0.0000,0.000000000,0.000000000,0.000000000,0.0000,0.0000,0.0000,0.0000,0.0000,0.0000,0.000000000,0.000000000,0.000000000,1,0*562726ea"

    parsed = parse_nmea(line)

    assert parsed["sentence_type"] == "INSPVAXA"
    assert parsed["motion_valid"] is False
    assert parsed["ins_status"] == "INS_ALIGNING"
    assert parsed["position_type"] == "NONE"
    assert parsed["undulation_m"] == pytest.approx(17.0)
    assert parsed["speed_kmh"] == pytest.approx(0.0)


def test_vendor_hash_sentence_with_embedded_sentence_start_is_parser_error():
    parsed = parse_nmea("#INSPVAXA,COM1,partial$GNGGA,,,,,,0,,,,,,,,*78")

    assert parsed["sentence_type"] == "INSPVAXA"
    assert parsed["checksum_valid"] is None
    assert parsed["checksum_scheme"] == "vendor_crc_unverified"
    assert parsed["parser_error"] == "embedded_sentence_start"
