from hi_edge_map.config import load_config


def clear_config_env(monkeypatch):
    for name in (
        "HI_EDGE_ROOT",
        "HI_EDGE_CONFIG",
        "HI_EDGE_CONFIG_OS",
        "HI_EDGE_CONFIG_OVERLAY",
        "HI_EDGE_SERIAL_SOURCE",
        "HI_EDGE_NETWORK_HOST",
        "HI_EDGE_NETWORK_PORT",
        "HI_EDGE_NETWORK_READ_SIZE",
        "HI_EDGE_MAX_LINE_LENGTH",
        "HI_EDGE_QUEUE_MAX_SIZE",
        "HI_EDGE_INGEST_BATCH_SIZE",
        "HI_EDGE_INGEST_BATCH_MAX_WAIT_MS",
    ):
        monkeypatch.delenv(name, raising=False)


def test_load_config_applies_os_overlay(tmp_path, monkeypatch):
    clear_config_env(monkeypatch)
    base = tmp_path / "edge-map.yaml"
    overlay = tmp_path / "edge-map.linux.yaml"
    base.write_text(
        "root: D:\\HI-EDGE\n"
        "serial:\n"
        "  source: serial\n"
        "  port: COM14\n"
        "  network_host: 192.168.0.10\n"
        "  network_port: 4001\n",
        encoding="utf-8",
    )
    overlay.write_text(
        "root: %s\n"
        "serial:\n"
        "  source: tcp_client\n"
        "  network_host: 169.254.32.88\n"
        "  network_port: 12345\n" % tmp_path.as_posix(),
        encoding="utf-8",
    )

    monkeypatch.setenv("HI_EDGE_CONFIG_OS", "linux")
    config = load_config(str(base))

    assert config.root == tmp_path.resolve()
    assert config.serial.source == "tcp_client"
    assert config.serial.network_host == "169.254.32.88"
    assert config.serial.network_port == 12345
    assert config.config_overlays == (overlay,)


def test_load_config_can_disable_os_overlay(tmp_path, monkeypatch):
    clear_config_env(monkeypatch)
    base = tmp_path / "edge-map.yaml"
    overlay = tmp_path / "edge-map.linux.yaml"
    base.write_text(
        "serial:\n"
        "  source: serial\n"
        "  network_host: 192.168.0.10\n"
        "  network_port: 4001\n",
        encoding="utf-8",
    )
    overlay.write_text(
        "serial:\n"
        "  source: tcp_client\n"
        "  network_host: 169.254.32.88\n"
        "  network_port: 12345\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HI_EDGE_CONFIG_OS", "off")
    config = load_config(str(base))

    assert config.serial.source == "serial"
    assert config.serial.network_host == "192.168.0.10"
    assert config.serial.network_port == 4001
    assert config.config_overlays == ()


def test_load_config_extra_overlay_wins_after_os_overlay(tmp_path, monkeypatch):
    clear_config_env(monkeypatch)
    base = tmp_path / "edge-map.yaml"
    os_overlay = tmp_path / "edge-map.linux.yaml"
    extra_overlay = tmp_path / "local.yaml"
    base.write_text("serial:\n  source: serial\n  network_port: 4001\n", encoding="utf-8")
    os_overlay.write_text("serial:\n  source: tcp_client\n  network_port: 12345\n", encoding="utf-8")
    extra_overlay.write_text("serial:\n  network_port: 22345\n", encoding="utf-8")

    monkeypatch.setenv("HI_EDGE_CONFIG_OS", "linux")
    monkeypatch.setenv("HI_EDGE_CONFIG_OVERLAY", str(extra_overlay))
    config = load_config(str(base))

    assert config.serial.source == "tcp_client"
    assert config.serial.network_port == 22345
    assert config.config_overlays == (os_overlay, extra_overlay)
