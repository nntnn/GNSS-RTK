import math
from typing import Any, Dict, List, Optional


def verify_checksum(line: str) -> bool:
    text = line.strip()
    if not text.startswith("$") or "*" not in text:
        return False
    body, checksum_text = text[1:].split("*", 1)
    checksum_text = checksum_text[:2]
    try:
        expected = int(checksum_text, 16)
    except ValueError:
        return False
    actual = 0
    for char in body:
        actual ^= ord(char)
    return actual == expected


def checksum_metadata(line: str) -> Dict[str, Any]:
    text = line.strip()
    if text.startswith("$"):
        return {"checksum_scheme": "nmea_xor", "checksum_valid": verify_checksum(text)}
    if text.startswith("#"):
        return {"checksum_scheme": "vendor_crc_unverified", "checksum_valid": None}
    return {"checksum_scheme": None, "checksum_valid": None}


def _float(value: str) -> Optional[float]:
    if value == "":
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _int(value: str) -> Optional[int]:
    if value == "":
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _coord(value: str, hemisphere: str, is_lon: bool = False) -> Optional[float]:
    if not value or not hemisphere:
        return None
    degree_len = 3 if is_lon else 2
    try:
        degrees = int(value[:degree_len])
        minutes = float(value[degree_len:])
        decimal = degrees + minutes / 60.0
        if hemisphere in ("S", "W"):
            decimal *= -1
        if not (-90.0 <= decimal <= 90.0) and not is_lon:
            return None
        if not (-180.0 <= decimal <= 180.0) and is_lon:
            return None
        return decimal
    except (ValueError, IndexError):
        return None


def _snrs(fields: List[str]) -> List[Optional[int]]:
    result: List[Optional[int]] = []
    for idx in range(6, len(fields), 4):
        if idx < len(fields):
            result.append(_int(fields[idx]))
    return result


def parse_nmea(line: str, max_line_length: int = 1024) -> Dict[str, Any]:
    raw = line.strip("\r\n")
    checksum = checksum_metadata(raw)
    parsed: Dict[str, Any] = {
        "raw": raw,
        "checksum_scheme": checksum["checksum_scheme"],
        "checksum_valid": checksum["checksum_valid"],
        "sentence_type": "UNKNOWN",
        "talker": None,
        "parser_error": None,
    }
    if len(raw) > max_line_length:
        parsed["parser_error"] = "line_too_long"
        return parsed
    if any(ord(ch) < 32 and ch not in "\r\n\t" for ch in raw):
        parsed["parser_error"] = "control_char"
        return parsed
    if not raw.startswith("$"):
        if raw.startswith("#"):
            body = raw[1:].split("*", 1)[0]
            header, data = body.split(";", 1) if ";" in body else (body, "")
            header_parts = header.split(",")
            data_fields = data.split(",") if data else []
            parsed.update(
                {
                    "talker": "#",
                    "sentence_type": header_parts[0] or "PROPRIETARY",
                    "fields": header_parts[1:] + data_fields,
                    "header_fields": header_parts[1:],
                    "data_fields": data_fields,
                }
            )
            if "$" in body or "#" in body:
                parsed["parser_error"] = "embedded_sentence_start"
            if parsed["sentence_type"] == "INSPVAXA":
                _parse_inspvaxa(parsed, data_fields)
            return parsed
        parsed["parser_error"] = "framer_fragment"
        return parsed
    body = raw[1:].split("*", 1)[0]
    parts = body.split(",")
    if not parts or len(parts[0]) < 5:
        parsed["parser_error"] = "missing_sentence_id"
        return parsed
    talker = parts[0][:2]
    sentence_type = parts[0][2:]
    fields = parts[1:]
    parsed.update({"talker": talker, "sentence_type": sentence_type, "fields": fields})
    try:
        if sentence_type == "GGA":
            _parse_gga(parsed, fields)
        elif sentence_type == "RMC":
            _parse_rmc(parsed, fields)
        elif sentence_type == "GSA":
            _parse_gsa(parsed, fields)
        elif sentence_type == "GSV":
            _parse_gsv(parsed, fields)
        elif sentence_type == "VTG":
            _parse_vtg(parsed, fields)
        elif sentence_type == "GST":
            _parse_gst(parsed, fields)
    except Exception as exc:  # Defensive parser boundary; raw evidence is preserved.
        parsed["parser_error"] = "parse_exception:%s" % exc.__class__.__name__
    return parsed


def _parse_gga(parsed: Dict[str, Any], fields: List[str]) -> None:
    lat = _coord(fields[1] if len(fields) > 1 else "", fields[2] if len(fields) > 2 else "", is_lon=False)
    lon = _coord(fields[3] if len(fields) > 3 else "", fields[4] if len(fields) > 4 else "", is_lon=True)
    fix_quality = _int(fields[5] if len(fields) > 5 else "")
    sats = _int(fields[6] if len(fields) > 6 else "")
    hdop = _float(fields[7] if len(fields) > 7 else "")
    altitude = _float(fields[8] if len(fields) > 8 else "")
    parsed.update(
        {
            "gnss_time": fields[0] if fields else None,
            "latitude": lat,
            "longitude": lon,
            "fix_quality": fix_quality,
            "satellites_used": sats,
            "hdop": hdop,
            "altitude_m": altitude,
            "fix_state": "valid" if fix_quality and fix_quality > 0 and lat is not None and lon is not None else "no_fix",
        }
    )


def _parse_rmc(parsed: Dict[str, Any], fields: List[str]) -> None:
    valid = len(fields) > 1 and fields[1] == "A"
    lat = _coord(fields[2] if len(fields) > 2 else "", fields[3] if len(fields) > 3 else "", is_lon=False)
    lon = _coord(fields[4] if len(fields) > 4 else "", fields[5] if len(fields) > 5 else "", is_lon=True)
    speed_knots = _float(fields[6] if len(fields) > 6 else "")
    course = _float(fields[7] if len(fields) > 7 else "")
    parsed.update(
        {
            "rmc_valid": valid,
            "latitude": lat,
            "longitude": lon,
            "speed_kmh": speed_knots * 1.852 if speed_knots is not None else None,
            "course_deg": course,
            "fix_state": "valid" if valid and lat is not None and lon is not None else "no_fix",
        }
    )


def _parse_gsa(parsed: Dict[str, Any], fields: List[str]) -> None:
    parsed.update(
        {
            "selection_mode": fields[0] if len(fields) > 0 else None,
            "gsa_fix_mode": _int(fields[1] if len(fields) > 1 else ""),
            "pdop": _float(fields[14] if len(fields) > 14 else ""),
            "hdop": _float(fields[15] if len(fields) > 15 else ""),
            "vdop": _float(fields[16] if len(fields) > 16 else ""),
        }
    )


def _parse_gsv(parsed: Dict[str, Any], fields: List[str]) -> None:
    parsed.update(
        {
            "gsv_total_messages": _int(fields[0] if len(fields) > 0 else ""),
            "gsv_message_number": _int(fields[1] if len(fields) > 1 else ""),
            "satellites_in_view": _int(fields[2] if len(fields) > 2 else ""),
            "snrs": _snrs(fields),
        }
    )


def _parse_vtg(parsed: Dict[str, Any], fields: List[str]) -> None:
    parsed.update(
        {
            "course_deg": _float(fields[0] if len(fields) > 0 else ""),
            "speed_kmh": _float(fields[6] if len(fields) > 6 else ""),
        }
    )


def _parse_gst(parsed: Dict[str, Any], fields: List[str]) -> None:
    parsed.update(
        {
            "rms": _float(fields[1] if len(fields) > 1 else ""),
            "sigma_lat": _float(fields[5] if len(fields) > 5 else ""),
            "sigma_lon": _float(fields[6] if len(fields) > 6 else ""),
            "sigma_alt": _float(fields[7] if len(fields) > 7 else ""),
        }
    )


def _heading_from_velocity(north_mps: Optional[float], east_mps: Optional[float]) -> Optional[float]:
    if north_mps is None or east_mps is None:
        return None
    if abs(north_mps) < 1e-9 and abs(east_mps) < 1e-9:
        return None
    return (math.degrees(math.atan2(east_mps, north_mps)) + 360.0) % 360.0


def _parse_inspvaxa(parsed: Dict[str, Any], fields: List[str]) -> None:
    ins_status = fields[0] if len(fields) > 0 else None
    position_type = fields[1] if len(fields) > 1 else None
    latitude = _float(fields[2] if len(fields) > 2 else "")
    longitude = _float(fields[3] if len(fields) > 3 else "")
    height_m = _float(fields[4] if len(fields) > 4 else "")
    undulation_m = _float(fields[5] if len(fields) > 5 else "")
    north_velocity_mps = _float(fields[6] if len(fields) > 6 else "")
    east_velocity_mps = _float(fields[7] if len(fields) > 7 else "")
    up_velocity_mps = _float(fields[8] if len(fields) > 8 else "")
    roll_deg = _float(fields[9] if len(fields) > 9 else "")
    pitch_deg = _float(fields[10] if len(fields) > 10 else "")
    azimuth_deg = _float(fields[11] if len(fields) > 11 else "")
    horizontal_speed_mps = None
    speed_3d_mps = None
    if north_velocity_mps is not None and east_velocity_mps is not None:
        horizontal_speed_mps = math.hypot(north_velocity_mps, east_velocity_mps)
        speed_3d_mps = horizontal_speed_mps if up_velocity_mps is None else math.sqrt(horizontal_speed_mps ** 2 + up_velocity_mps ** 2)
    status_key = ins_status.upper() if isinstance(ins_status, str) else ""
    position_type_key = position_type.upper() if isinstance(position_type, str) else ""
    invalid_statuses = {"INS_ALIGNING", "INS_INACTIVE", "INS_NOT_READY", "INS_INSUFFICIENT_OBS"}
    motion_valid = (
        horizontal_speed_mps is not None
        and bool(position_type_key)
        and position_type_key != "NONE"
        and status_key not in invalid_statuses
    )
    parsed.update(
        {
            "motion_source": "INSPVAXA",
            "motion_valid": motion_valid,
            "ins_status": ins_status,
            "position_type": position_type,
            "ins_latitude": latitude,
            "ins_longitude": longitude,
            "ins_height_m": height_m,
            "undulation_m": undulation_m,
            "vn_mps": north_velocity_mps,
            "ve_mps": east_velocity_mps,
            "vu_mps": up_velocity_mps,
            "horizontal_speed_mps": horizontal_speed_mps,
            "speed_mps": speed_3d_mps,
            "speed_kmh": horizontal_speed_mps * 3.6 if horizontal_speed_mps is not None else None,
            "speed_3d_kmh": speed_3d_mps * 3.6 if speed_3d_mps is not None else None,
            "vertical_speed_mps": up_velocity_mps,
            "course_deg": _heading_from_velocity(north_velocity_mps, east_velocity_mps),
            "roll_deg": roll_deg,
            "pitch_deg": pitch_deg,
            "azimuth_deg": azimuth_deg,
            "lat_sigma_m": _float(fields[12] if len(fields) > 12 else ""),
            "lon_sigma_m": _float(fields[13] if len(fields) > 13 else ""),
            "height_sigma_m": _float(fields[14] if len(fields) > 14 else ""),
            "vn_sigma_mps": _float(fields[15] if len(fields) > 15 else ""),
            "ve_sigma_mps": _float(fields[16] if len(fields) > 16 else ""),
            "vu_sigma_mps": _float(fields[17] if len(fields) > 17 else ""),
            "roll_sigma_deg": _float(fields[18] if len(fields) > 18 else ""),
            "pitch_sigma_deg": _float(fields[19] if len(fields) > 19 else ""),
            "azimuth_sigma_deg": _float(fields[20] if len(fields) > 20 else ""),
            "extended_solution_status": fields[21] if len(fields) > 21 else None,
            "time_since_update_s": _float(fields[22] if len(fields) > 22 else ""),
        }
    )
