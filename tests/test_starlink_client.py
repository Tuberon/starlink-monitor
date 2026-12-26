"""Тести app/starlink_client.py get_status() — найдовша "чиста логіка" проєкту (~100 рядків), що парсить
~20 полів protobuf-відповіді getattr-ланцюжками; вже двічі давала реальні проблеми (версії прошивки,
software_version). Замість gRPC — fake-об'єкт із полями справжньої DishGetStatusResponse: перевіряється
парсинг (getattr-fallback'и, enum-мапінг, одиниці), не мережа.
"""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app import starlink_client
from app.starlink_client import DishStatus, RouterInfo, StarlinkClient


def make_resp(**overrides):
    """Мінімальна реалістична protobuf-подібна відповідь. SimpleNamespace
    поводиться як protobuf для getattr-доступу, що і використовує
    get_status() (навмисно не dict()/namedtuple - той API нестабільний
    між версіями, як зазначено в коді)."""
    base = dict(
        device_state=SimpleNamespace(uptime_s=12345),
        device_info=SimpleNamespace(
            software_version="2026.07.16.mr82459.1",
            hardware_version="mini1_panda_prod2",
            id="ut51c88d90-02724404-198fc3bd",
        ),
        obstruction_stats=SimpleNamespace(fraction_obstructed=0.0234, currently_obstructed=False),
        downlink_throughput_bps=150_000_000.0,
        uplink_throughput_bps=15_000_000.0,
        pop_ping_latency_ms=42.37,
        pop_ping_drop_rate=0.0012,
        disablement_code="OKAY",
        software_update_stats=SimpleNamespace(
            software_update_state=1,  # IDLE
            software_update_progress=0.0,
            update_requires_reboot=False,
        ),
        alerts=SimpleNamespace(),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture
def client_with_resp():
    """Повертає фабрику: підставляє fake-відповідь замість реального
    gRPC-виклику, повертає розпарсений DishStatus."""
    def _run(resp) -> DishStatus:
        fake_grpc = SimpleNamespace(
            ChannelContext=lambda target: SimpleNamespace(close=lambda: None),
            get_status=lambda ctx: resp,
        )
        with patch.object(starlink_client, "starlink_grpc", fake_grpc):
            return StarlinkClient().get_status()
    return _run


# ---- Базовий парсинг і конвертація одиниць ----

def test_parses_full_valid_response(client_with_resp):
    s = client_with_resp(make_resp())
    assert s.online is True
    assert s.error == ""
    assert s.uptime_s == 12345
    assert s.software_version == "2026.07.16.mr82459.1"
    assert s.hardware_version == "mini1_panda_prod2"
    assert s.dish_id == "ut51c88d90-02724404-198fc3bd"


def test_converts_bps_to_mbps(client_with_resp):
    """bps -> Mbps (÷1e6), не Mib/s (÷2^20) - помилка тут дала б
    ~5% розбіжність з офіційним застосунком, важко помітну на око."""
    s = client_with_resp(make_resp(
        downlink_throughput_bps=150_000_000.0,
        uplink_throughput_bps=15_000_000.0,
    ))
    assert s.downlink_mbps == 150.0
    assert s.uplink_mbps == 15.0


def test_rounds_values_to_expected_precision(client_with_resp):
    s = client_with_resp(make_resp())
    assert s.ping_latency_ms == 42.4       # 1 знак
    assert s.ping_drop_ratio == 0.0012     # 4 знаки
    assert s.obstruction_fraction == 0.0234  # 4 знаки


# ---- getattr-fallback'и: відсутні поля НЕ мають ламати парсинг ----

def test_missing_optional_fields_do_not_crash(client_with_resp):
    """Реальний сценарій: різні версії прошивки dish віддають різний
    набір полів. Відсутність необов'язкових полів МАЄ давати нулі,
    а не виняток і не online=False."""
    s = client_with_resp(SimpleNamespace())  # взагалі порожня відповідь
    assert s.online is True, "порожня відповідь - це НЕ ознака offline"
    assert s.uptime_s == 0
    assert s.downlink_mbps == 0.0
    assert s.software_version == ""
    assert s.active_alerts == []


def test_missing_ping_drop_rate_is_not_offline_signal(client_with_resp):
    """Явно задокументовано в коді: pop_ping_drop_rate не завжди
    присутнє в цій версії протоколу - його відсутність не є ознакою
    недоступності dish."""
    resp = make_resp()
    del resp.pop_ping_drop_rate
    s = client_with_resp(resp)
    assert s.online is True
    assert s.ping_drop_ratio == 0.0


def test_none_values_treated_as_zero(client_with_resp):
    """protobuf може віддати None замість числа - `or 0.0` fallback."""
    s = client_with_resp(make_resp(
        downlink_throughput_bps=None,
        pop_ping_latency_ms=None,
    ))
    assert s.downlink_mbps == 0.0
    assert s.ping_latency_ms == 0.0


def test_missing_device_info_gives_empty_strings_not_none(client_with_resp):
    """None у version-полях зламав би порівняння версій (db.is_older_
    version очікує str) - тому саме порожні рядки, не None."""
    s = client_with_resp(make_resp(device_info=None))
    assert s.software_version == ""
    assert s.hardware_version == ""
    assert s.dish_id == ""


# ---- enum-мапінг update_state (реальне джерело минулих проблем) ----

@pytest.mark.parametrize("raw,expected", [
    (1, "IDLE"),
    (2, "FETCHING"),
    (6, "REBOOT_REQUIRED"),
    (8, "FAULTED"),
])
def test_maps_int_enum_to_state_name(client_with_resp, raw, expected):
    """protobuf enum приходить як int - мапиться через точну таблицю
    з grpcurl describe. Помилка тут зламала б auto-reboot логіку
    (яка спрацьовує саме на REBOOT_REQUIRED)."""
    s = client_with_resp(make_resp(software_update_stats=SimpleNamespace(
        software_update_state=raw, software_update_progress=0.0, update_requires_reboot=False,
    )))
    assert s.update_state == expected


def test_unknown_enum_int_falls_back_to_string(client_with_resp):
    """Нове, невідоме значення enum (майбутня версія прошивки) НЕ має
    ламати парсинг - показуємо сире число як рядок."""
    s = client_with_resp(make_resp(software_update_stats=SimpleNamespace(
        software_update_state=99, software_update_progress=0.0, update_requires_reboot=False,
    )))
    assert s.update_state == "99"


def test_string_enum_passed_through_unchanged(client_with_resp):
    """Якщо версія протоколу вже віддає рядок - лишаємо як є."""
    s = client_with_resp(make_resp(software_update_stats=SimpleNamespace(
        software_update_state="REBOOT_REQUIRED", software_update_progress=0.0, update_requires_reboot=False,
    )))
    assert s.update_state == "REBOOT_REQUIRED"


def test_update_progress_converted_to_percent(client_with_resp):
    """0.0-1.0 fraction -> 0-100 відсотків."""
    s = client_with_resp(make_resp(software_update_stats=SimpleNamespace(
        software_update_state=4, software_update_progress=0.457, update_requires_reboot=False,
    )))
    assert s.update_progress_pct == 45.7


# ---- alerts: bool-прапорці, не список ----

def test_collects_only_active_alerts(client_with_resp):
    """DishAlerts - набір bool-полів (не список). Збираємо назви
    ЛИШЕ активних."""
    s = client_with_resp(make_resp(alerts=SimpleNamespace(
        motors_stuck=True,
        thermal_throttle=False,
        roaming=True,
        install_pending=False,
    )))
    assert set(s.active_alerts) == {"motors_stuck", "roaming"}


def test_install_pending_extracted_separately(client_with_resp):
    """install_pending читається окремо (не лише в active_alerts) -
    від нього залежить auto-reboot-при-готовому-оновленні."""
    s = client_with_resp(make_resp(alerts=SimpleNamespace(install_pending=True)))
    assert s.update_install_pending is True


def test_no_alerts_object_gives_empty_list(client_with_resp):
    s = client_with_resp(make_resp(alerts=None))
    assert s.active_alerts == []
    assert s.update_install_pending is False


# ---- disablement_code -> state ----

def test_okay_disablement_gives_okay_state(client_with_resp):
    s = client_with_resp(make_resp(disablement_code="OKAY"))
    assert s.state == "OKAY"


def test_real_disablement_code_becomes_state(client_with_resp):
    """Реальний сценарій, який користувач бачив у сторонньому
    застосунку: ACCOUNT_DISABLED."""
    s = client_with_resp(make_resp(disablement_code="ACCOUNT_DISABLED"))
    assert s.state == "ACCOUNT_DISABLED"


def test_empty_disablement_gives_okay_state(client_with_resp):
    s = client_with_resp(make_resp(disablement_code=""))
    assert s.state == "OKAY"


# ---- Обробка помилок ----

def test_grpc_exception_returns_offline_with_error(client_with_resp):
    """get_status() НІКОЛИ не кидає виняток назовні (документовано) -
    помилка кладеться в поле error, watchdog далі сам вирішує, що
    робити з offline-станом."""
    fake_grpc = SimpleNamespace(
        ChannelContext=lambda target: SimpleNamespace(close=lambda: None),
        get_status=lambda ctx: (_ for _ in ()).throw(RuntimeError("connection refused")),
    )
    with patch.object(starlink_client, "starlink_grpc", fake_grpc):
        s = StarlinkClient().get_status()

    assert s.online is False
    assert "connection refused" in s.error


def test_missing_grpc_module_returns_offline(client_with_resp):
    with patch.object(starlink_client, "starlink_grpc", None):
        s = StarlinkClient().get_status()
    assert s.online is False
    assert "missing" in s.error


def test_channel_closed_even_on_exception():
    """Витік gRPC-каналів при кожній невдалій спробі (кожні ~10с)
    вичерпав би ресурси Pi Zero 2W за години - finally-блок МАЄ
    закривати канал навіть при винятку."""
    closed = []
    fake_grpc = SimpleNamespace(
        ChannelContext=lambda target: SimpleNamespace(close=lambda: closed.append(True)),
        get_status=lambda ctx: (_ for _ in ()).throw(RuntimeError("боом")),
    )
    with patch.object(starlink_client, "starlink_grpc", fake_grpc):
        StarlinkClient().get_status()

    assert closed == [True], "канал МАЄ закриватись навіть при винятку"


def test_channel_close_failure_is_logged_not_swallowed_silently(caplog):
    """Якщо провалюється саме close() (рідкісний edge case), це НЕ має перекривати результат (online
    залежить лише від успіху get_status()), але й не бути зовсім тихим: потрібен debug-слід для
    діагностики.
    """
    fake_context = SimpleNamespace(close=lambda: (_ for _ in ()).throw(RuntimeError("канал уже закритий")))
    fake_grpc = SimpleNamespace(
        ChannelContext=lambda target: fake_context,
        get_status=lambda ctx: SimpleNamespace(),
    )
    with caplog.at_level("DEBUG"):
        with patch.object(starlink_client, "starlink_grpc", fake_grpc):
            s = StarlinkClient().get_status()

    assert s.online is True, "помилка close() не мала вплинути на результат get_status()"
    assert "закрити gRPC-канал" in caplog.text


# ---- to_dict(): серіалізація для БД ----

def test_to_dict_serializes_alerts_as_json(client_with_resp):
    """active_alerts - список, а SQLite не має типу list: серіалізація
    в JSON-рядок МАЄ відбуватись саме тут, інакше db.insert_metric()
    отримав би непідтримуваний тип."""
    s = client_with_resp(make_resp(alerts=SimpleNamespace(motors_stuck=True, roaming=True)))
    d = s.to_dict()
    assert isinstance(d["active_alerts"], str)
    assert "motors_stuck" in d["active_alerts"]


# =====================================================================
# get_router_info() - ІНШИЙ шлях, ніж get_status(): subprocess.run
# ["grpcurl", ...] + json.loads() з camelCase-ключами (grpcurl JSON-
# вивід), не protobuf-об'єкт через getattr. Симетрична функція, той
# самий клас ризику (парсинг сирої відповіді), АЛЕ інший механізм
# mock'ування - тому окремий блок тестів, не перевикористання
# client_with_resp fixture вище.
# =====================================================================

def make_router_payload(**overrides):
    """Мінімальна реалістична grpcurl JSON-відповідь для router
    (camelCase-ключі - так реально віддає grpcurl, на відміну від
    protobuf-об'єкта для dish)."""
    base = {
        "wifiGetStatus": {
            "deviceInfo": {
                "softwareVersion": "2025.10.03.mr61821",
                "hardwareVersion": "rev2",
                "bootcount": 3,
            },
            "softwareUpdateStats": {"state": 4, "softwareDownloadProgress": 0.0},
            "alerts": {},
            "clients": [],
        }
    }
    if overrides:
        base["wifiGetStatus"].update(overrides)
    return base


def run_router_info(returncode=0, stdout="", stderr="", raise_exc=None, grpcurl_found=True) -> RouterInfo:
    """Mock subprocess.run - точка входу get_router_info() у зовнішній
    світ, аналогічно до того, як client_with_resp mock'ує starlink_grpc
    для dish."""
    def fake_which(name):
        return "/usr/bin/grpcurl" if grpcurl_found else None

    def fake_run(*args, **kwargs):
        if raise_exc:
            raise raise_exc
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    with patch("shutil.which", side_effect=fake_which), patch("subprocess.run", side_effect=fake_run):
        return StarlinkClient().get_router_info()


# ---- Базовий парсинг і конвертація camelCase ----

def test_router_parses_full_valid_response():
    import json
    r = run_router_info(stdout=json.dumps(make_router_payload()))
    assert r.online is True
    assert r.error == ""
    assert r.software_version == "2025.10.03.mr61821"
    assert r.hardware_version == "rev2"
    # bootcount є у відповіді, але клієнт його не читає (ніхто не споживав) - розбір не ламається


def test_router_missing_grpcurl_returns_offline():
    r = run_router_info(grpcurl_found=False)
    assert r.online is False
    assert "grpcurl" in r.error


def test_router_nonzero_returncode_returns_offline_with_stderr():
    r = run_router_info(returncode=1, stderr="connection refused")
    assert r.online is False
    assert "connection refused" in r.error


def test_router_timeout_returns_offline():
    import subprocess as sp
    r = run_router_info(raise_exc=sp.TimeoutExpired(cmd="grpcurl", timeout=5))
    assert r.online is False
    assert r.error == "timeout"


def test_router_invalid_json_returns_offline_not_crash():
    """grpcurl міг би віддати щось нечисленне (обірваний вивід при
    мережевому збої) - JSONDecodeError МАЄ ловитись, не поширюватись."""
    r = run_router_info(stdout="це не json{{{")
    assert r.online is False
    assert "parse error" in r.error


def test_router_empty_device_info_returns_offline():
    import json
    payload = make_router_payload()
    payload["wifiGetStatus"]["deviceInfo"] = {}
    r = run_router_info(stdout=json.dumps(payload))
    assert r.online is False
    assert "empty deviceInfo" in r.error


def test_router_generic_exception_returns_offline_not_raises():
    r = run_router_info(raise_exc=PermissionError("немає прав"))
    assert r.online is False
    assert "немає прав" in r.error


# ---- enum-мапінг update_state (той самий клас ризику, що для dish) ----

@pytest.mark.parametrize("raw,expected", [
    (0, "NOT_RUN"),
    (2, "DOWNLOADING_UPDATE_IMAGE"),
    (4, "NO_UPDATE_REQUIRED"),
    (5, "REBOOT_PENDING"),
])
def test_router_maps_int_state_to_name(raw, expected):
    import json
    payload = make_router_payload(softwareUpdateStats={"state": raw, "softwareDownloadProgress": 0.0})
    r = run_router_info(stdout=json.dumps(payload))
    assert r.update_state == expected


def test_router_state_as_string_digit_is_converted():
    """grpcurl інколи віддає enum як РЯДОК із цифрою ('4'), не число -
    код явно перевіряє .isdigit() саме для цього випадку."""
    import json
    payload = make_router_payload(softwareUpdateStats={"state": "2", "softwareDownloadProgress": 0.0})
    r = run_router_info(stdout=json.dumps(payload))
    assert r.update_state == "DOWNLOADING_UPDATE_IMAGE"


def test_router_unknown_state_int_falls_back_to_string():
    import json
    payload = make_router_payload(softwareUpdateStats={"state": 999, "softwareDownloadProgress": 0.0})
    r = run_router_info(stdout=json.dumps(payload))
    assert r.update_state == "999"


def test_router_update_progress_converted_to_percent():
    import json
    payload = make_router_payload(softwareUpdateStats={"state": 2, "softwareDownloadProgress": 0.357})
    r = run_router_info(stdout=json.dumps(payload))
    assert r.update_progress_pct == 35.7


def test_router_missing_software_update_stats_gives_defaults():
    import json
    payload = make_router_payload()
    payload["wifiGetStatus"]["softwareUpdateStats"] = {}
    r = run_router_info(stdout=json.dumps(payload))
    assert r.update_state == ""
    assert r.update_progress_pct == 0.0


# ---- alerts: snake_case -> camelCase конвертація (специфічно для router) ----

def test_router_snake_to_camel_conversion_matches_real_json_keys():
    """thermal_throttle (наш snake_case) МАЄ мапитись на thermalThrottle
    (реальний camelCase-ключ grpcurl) - помилка конвертації тихо
    'загубила' б попередження, не помітно без цього тесту."""
    import json
    payload = make_router_payload(alerts={"thermalThrottle": True, "installPending": False})
    r = run_router_info(stdout=json.dumps(payload))
    assert "thermal_throttle" in r.active_alerts


def test_router_install_pending_extracted_separately():
    import json
    payload = make_router_payload(alerts={"installPending": True})
    r = run_router_info(stdout=json.dumps(payload))
    assert r.update_install_pending is True


def test_router_no_alerts_key_gives_empty_list():
    import json
    payload = make_router_payload()
    del payload["wifiGetStatus"]["alerts"]
    r = run_router_info(stdout=json.dumps(payload))
    assert r.active_alerts == []
    assert r.update_install_pending is False


# ---- clients: список підключених WiFi-пристроїв ----

def test_router_parses_connected_clients():
    import json
    payload = make_router_payload(clients=[
        {"name": "телефон", "macAddress": "AA:BB:CC:DD:EE:FF", "ipAddress": "192.168.1.10",
         "iface": "wlan0", "signalStrength": -55, "role": "STA", "associatedTimeS": 3600},
    ])
    r = run_router_info(stdout=json.dumps(payload))
    assert len(r.clients) == 1
    assert r.clients[0]["name"] == "телефон"
    assert r.clients[0]["mac"] == "AA:BB:CC:DD:EE:FF"
    assert r.clients[0]["signal"] == -55


def test_router_client_without_name_falls_back_to_mac():
    """Деякі клієнти не мають hostname (напр. IoT-пристрої) - MAC
    як fallback, не порожній рядок чи None (список у UI мав би чим
    ідентифікувати пристрій)."""
    import json
    payload = make_router_payload(clients=[{"macAddress": "11:22:33:44:55:66"}])
    r = run_router_info(stdout=json.dumps(payload))
    assert r.clients[0]["name"] == "11:22:33:44:55:66"


def test_router_no_clients_gives_empty_list():
    import json
    payload = make_router_payload()
    del payload["wifiGetStatus"]["clients"]
    r = run_router_info(stdout=json.dumps(payload))
    assert r.clients == []


def test_router_state_as_non_digit_string_passed_through():
    """На відміну від dish (де non-digit рядок теж лишається як є),
    тут МАЄ спрацювати саме гілка `elif raw_state:` (не .isdigit()
    шлях) - майбутня версія протоколу могла б віддавати текстовий
    стан напряму."""
    import json
    payload = make_router_payload(softwareUpdateStats={"state": "SOME_FUTURE_STATE", "softwareDownloadProgress": 0.0})
    r = run_router_info(stdout=json.dumps(payload))
    assert r.update_state == "SOME_FUTURE_STATE"


def test_router_to_dict_serializes_clients_and_alerts_as_json():
    """RouterInfo.to_dict() (окремо від DishStatus.to_dict(), вже
    перевіреного вище) - clients теж список, теж потребує JSON-
    серіалізації для SQLite."""
    import json
    payload = make_router_payload(
        alerts={"thermalThrottle": True},
        clients=[{"macAddress": "AA:BB:CC:DD:EE:FF"}],
    )
    r = run_router_info(stdout=json.dumps(payload))
    d = r.to_dict()
    assert isinstance(d["active_alerts"], str) and "thermal_throttle" in d["active_alerts"]
    assert isinstance(d["clients"], str) and "AA:BB:CC:DD:EE:FF" in d["clients"]


# ---- router_reachable(): реальний TCP, без моків ----

def test_router_reachable_true_for_listening_port():
    import socket
    from app.starlink_client import StarlinkClient
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        assert StarlinkClient(router_addr=f"127.0.0.1:{port}").router_reachable(timeout=1.0) is True
    finally:
        srv.close()


def test_router_reachable_false_for_closed_port_and_bad_addr():
    import socket
    from app.starlink_client import StarlinkClient
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()   # порт гарантовано вільний -> connection refused
    assert StarlinkClient(router_addr=f"127.0.0.1:{port}").router_reachable(timeout=1.0) is False
    assert StarlinkClient(router_addr="не-адреса").router_reachable(timeout=1.0) is False



def test_obstruction_map_reset_dropped_at_source(client_with_resp):
    """obstruction_map_reset відкидається вже в get_status(): не потрапляє
    в БД, журнал, дашборд, дисплей і лічильник Telegram /status. Інші
    попередження з тієї самої відповіді - на місці."""
    resp = make_resp(alerts=SimpleNamespace(obstruction_map_reset=True, thermal_throttle=True))
    s = client_with_resp(resp)
    assert s.active_alerts == ["thermal_throttle"]


def test_router_ignored_alert_dropped_at_source():
    """wired_mesh_not_using_wan_iface відкидається вже при розборі відповіді
    роутера - одна точка для всіх читань (монітор, check_updates_now,
    Telegram /status). Інші попередження з тієї ж відповіді - на місці."""
    import json
    payload = make_router_payload()
    payload["wifiGetStatus"]["alerts"] = {"wiredMeshNotUsingWanIface": True, "thermalThrottle": True}
    r = run_router_info(stdout=json.dumps(payload))
    assert r.active_alerts == ["thermal_throttle"]


@pytest.mark.parametrize("camel", ["wiredMeshNotUsingWanIface", "lanEthSlowLink100"])
def test_every_ignored_router_alert_is_dropped_at_source_while_others_stay(camel):
    """Кожен код з IGNORED_ROUTER_ALERTS відкидається при розборі; інше попередження з тієї ж відповіді - на місці."""
    import json
    payload = make_router_payload()
    payload["wifiGetStatus"]["alerts"] = {camel: True, "thermalThrottle": True}
    assert run_router_info(stdout=json.dumps(payload)).active_alerts == ["thermal_throttle"]


def test_only_the_100_mbps_slow_lan_alert_is_ignored_not_the_10_mbps_one():
    """"Повільне LAN Ethernet з'єднання (100 Мбіт/с)" не виводиться, а варіант на 10 Мбіт/с - справжня деградація - так."""
    import json
    payload = make_router_payload()
    payload["wifiGetStatus"]["alerts"] = {"lanEthSlowLink10": True, "lanEthSlowLink100": True}
    assert run_router_info(stdout=json.dumps(payload)).active_alerts == ["lan_eth_slow_link_10"]


def test_ignored_alert_codes_are_real_alert_fields():
    """Опечатка в коді мовчки вимкнула б фільтр (рядок ніколи не збігся б з полем відповіді)."""
    assert starlink_client.IGNORED_ROUTER_ALERTS <= set(starlink_client.ROUTER_ALERT_FIELD_NAMES)
    assert starlink_client.IGNORED_DISH_ALERTS <= set(starlink_client.ALERT_FIELD_NAMES)


def _poll_router_with_alerts(alerts):
    """Справжній розбір відповіді роутера -> Watchdog.poll_router(): (надіслані сповіщення, типи подій журналу, alerts у БД)."""
    import json
    from unittest.mock import patch
    from app import db, monitor
    payload = make_router_payload()
    payload["wifiGetStatus"]["alerts"] = alerts
    info = run_router_info(stdout=json.dumps(payload))
    watchdog = monitor.Watchdog()
    sent = []
    watchdog._notify = sent.append
    watchdog.prev_router_alerts = set()                       # стан уже ініціалізовано: нове попередження - подія
    with patch.object(watchdog.client, "get_router_info", return_value=info):
        watchdog.poll_router()
    kinds = [event["kind"] for event in db.get_recent_events(50)]
    return sent, kinds, str(db.get_router_status()["active_alerts"])


def test_slow_lan_100_alert_produces_no_notification_no_journal_event_and_no_db_record(db_path):
    sent, kinds, stored = _poll_router_with_alerts({"lanEthSlowLink100": True})
    assert sent == [] and "router_alert" not in kinds and "lan_eth_slow_link_100" not in stored


def test_control_other_router_alerts_still_notify_and_are_recorded(db_path):
    """Контроль: без нього попередній тест проходив би й при зламаному опитуванні роутера."""
    sent, kinds, stored = _poll_router_with_alerts({"lanEthSlowLink10": True})
    assert len(sent) == 1 and "10" in sent[0] and "router_alert" in kinds and "lan_eth_slow_link_10" in stored


# ---- reboot_dish(): функція, заради якої існує watchdog, раніше не виконувалась жодним тестом ----

def _reboot_client():
    from app.starlink_client import StarlinkClient
    return StarlinkClient(dish_addr="192.168.100.1:9200")


def _completed(returncode=0, stdout="", stderr=""):
    from types import SimpleNamespace
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_reboot_dish_builds_exact_grpcurl_command():
    """Той самий виклик, що робить вендорна бібліотека:
    stub.Handle(Request(reboot={})) = SpaceX.API.Device.Device/Handle."""
    import json
    from unittest.mock import patch
    client = _reboot_client()
    with patch("shutil.which", return_value="/usr/local/bin/grpcurl"), \
         patch("subprocess.run", return_value=_completed(0)) as run:
        ok, msg = client.reboot_dish()
    assert (ok, msg) == (True, "reboot command sent")
    cmd = run.call_args.args[0]
    assert cmd[0] == "/usr/local/bin/grpcurl" and cmd[1] == "-plaintext"
    assert json.loads(cmd[cmd.index("-d") + 1]) == {"reboot": {}}
    assert cmd[-2:] == ["192.168.100.1:9200", "SpaceX.API.Device.Device/Handle"]
    assert run.call_args.kwargs["timeout"] == client.timeout + 5


def test_reboot_dish_reports_missing_grpcurl_without_running_anything():
    from unittest.mock import patch
    with patch("shutil.which", return_value=None), patch("subprocess.run") as run:
        ok, msg = _reboot_client().reboot_dish()
    assert ok is False and "grpcurl" in msg
    run.assert_not_called()


@pytest.mark.parametrize("stdout,stderr,expected", [
    ("", "Failed to dial target host", "Failed to dial target host"),      # stderr має пріоритет
    ("error on stdout", "", "error on stdout"),
    ("", "", "unknown error"),
    ("", "x" * 900, "x" * 500),                                            # обрізається до 500 символів
])
def test_reboot_dish_nonzero_exit_returns_error_text(stdout, stderr, expected):
    from unittest.mock import patch
    with patch("shutil.which", return_value="/bin/grpcurl"), \
         patch("subprocess.run", return_value=_completed(1, stdout, stderr)):
        assert _reboot_client().reboot_dish() == (False, expected)


def test_reboot_dish_timeout_and_unexpected_errors_never_raise():
    import subprocess
    from unittest.mock import patch
    client = _reboot_client()
    with patch("shutil.which", return_value="/bin/grpcurl"):
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("grpcurl", 10)):
            assert client.reboot_dish() == (False, "timeout")
        with patch("subprocess.run", side_effect=PermissionError("немає прав")):
            assert client.reboot_dish() == (False, "немає прав")


# ---- стан оновлення роутера: grpcurl віддає enum і числом, і числовим рядком, і ІМЕНЕМ ----

@pytest.mark.parametrize("raw,expected", [
    ("REBOOT_PENDING", "REBOOT_PENDING"),      # ім'я - те, що реально друкує grpcurl
    (None, ""),                                # поля немає
    ("", ""),
])
def test_router_update_state_accepts_enum_names_and_missing(raw, expected):
    import json
    payload = make_router_payload()
    payload["wifiGetStatus"]["softwareUpdateStats"] = {"state": raw} if raw is not None else {"softwareDownloadProgress": 0.5}
    assert run_router_info(stdout=json.dumps(payload)).update_state == expected


def test_router_update_state_accepts_numeric_forms():
    import json
    from app.starlink_client import ROUTER_UPDATE_STATE_NAMES
    number, name = next(iter(ROUTER_UPDATE_STATE_NAMES.items()))
    for raw in (number, str(number)):
        payload = make_router_payload()
        payload["wifiGetStatus"]["softwareUpdateStats"] = {"state": raw}
        assert run_router_info(stdout=json.dumps(payload)).update_state == name


# ---- локальна несправність (модуль starlink_grpc недоступний) - не збій тарілки ----

def test_missing_module_is_marked_as_local_fault():
    with patch.object(starlink_client, "starlink_grpc", None):
        s = StarlinkClient().get_status()
    assert s.online is False and s.local_fault is True
    assert s.to_dict()["local_fault"] is True


def test_real_dish_failure_is_not_marked_local(client_with_resp):
    from types import SimpleNamespace
    with patch.object(starlink_client, "starlink_grpc", SimpleNamespace(
            ChannelContext=lambda target: SimpleNamespace(close=lambda: None),
            get_status=lambda ctx: (_ for _ in ()).throw(RuntimeError("timeout")))):
        s = StarlinkClient().get_status()
    assert s.online is False and s.local_fault is False


@pytest.mark.parametrize("content,label", [
    ("half = ", "обірваний файл (SyntaxError)"),
    ("import module_that_does_not_exist_xyz\n", "відсутня залежність (ModuleNotFoundError)"),
    ("raise RuntimeError('boom at import')\n", "виняток при ініціалізації модуля"),
])
def test_broken_vendor_file_does_not_stop_the_monitor_from_starting(tmp_path, content, label):
    """Раніше обірваний starlink_grpc.py давав SyntaxError при імпорті
    app.starlink_client - монітор не стартував узагалі (crash-loop), хоча
    reboot тарілки через grpcurl від цього файлу не залежить."""
    import shutil
    import subprocess
    import sys
    root = Path(__file__).resolve().parent.parent
    shutil.copytree(root / "app", tmp_path / "app", ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "app" / "vendor" / "starlink_grpc.py").write_text(content, encoding="utf-8")
    code = ("from app import starlink_client as c; s = c.StarlinkClient().get_status(); "
            "print(s.local_fault, s.online, s.error)")
    out = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    assert out.returncode == 0, (label, out.stderr[-300:])
    assert out.stdout.startswith("True False starlink_grpc module missing"), out.stdout


# ---- ледаче завантаження vendored gRPC-модуля (пам'ять веб-процесу) ----

def _run_python(code, cwd=None):
    import subprocess
    import sys
    import os
    return subprocess.run([sys.executable, "-c", code], cwd=cwd or Path(__file__).resolve().parent.parent,
                          capture_output=True, encoding="utf-8", errors="replace", timeout=90,
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"})      # дочірній процес пише кирилицю незалежно від локалі


@pytest.mark.parametrize("module", ["app.starlink_client", "app.webapp", "app.services", "app.telegram_bot", "app.monitor"])
def test_importing_the_module_does_not_load_the_grpc_stack(module):
    """gRPC + protobuf + yagrc + vendored файл - ~13 МБ RSS і ~50 мс при імпорті (x86). Веб-процес
    імпортує клієнта заради двох кнопок, тож тримав це все життя; тепер стек вантажиться при
    першому зверненні до тарілки."""
    out = _run_python(f"import sys, {module}; print(sorted({{m.split('.')[0] for m in sys.modules}} & {{'grpc', 'yagrc'}}))")
    assert out.returncode == 0, out.stderr[-300:]
    assert out.stdout.strip() == "[]", out.stdout


def test_first_status_call_loads_the_vendored_module_once():
    out = _run_python("import sys; from app import starlink_client as c; before = 'grpc' in sys.modules; "
                      "import types; m1 = c._grpc_module(); m2 = c._grpc_module(); "
                      "print(before, m1 is m2 and isinstance(m1, types.ModuleType) and hasattr(m1, 'get_status'), 'grpc' in sys.modules)")
    assert out.returncode == 0, out.stderr[-300:]
    assert out.stdout.strip() == "False True True", out.stdout


def test_concurrent_first_calls_with_a_broken_module_log_the_error_once(tmp_path):
    """get_status викликають потоки монітора, Telegram-бота й веб-запитів: без блокування
    кожен із них пробував би імпорт і писав би власне повідомлення про помилку."""
    import shutil
    root = Path(__file__).resolve().parent.parent
    shutil.copytree(root / "app", tmp_path / "app", ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "app" / "vendor" / "starlink_grpc.py").write_text("raise RuntimeError('boom at import')\n", encoding="utf-8")
    code = (
        "import logging, sys, threading\n"
        "logging.basicConfig(stream=sys.stderr, level=logging.ERROR, format='%(message)s')\n"
        "from app import starlink_client as c\n"
        "bar = threading.Barrier(8); res = []\n"
        "def work():\n"
        "    bar.wait(); res.append(c.StarlinkClient().get_status().local_fault)\n"
        "threads = [threading.Thread(target=work) for _ in range(8)]\n"
        "[t.start() for t in threads]; [t.join() for t in threads]\n"
        "print(all(res), len(res))\n"
    )
    out = _run_python(code, cwd=tmp_path)
    assert out.returncode == 0, out.stderr[-300:]
    assert out.stdout.strip() == "True 8"
    assert out.stderr.count("starlink_grpc недоступний") == 1, out.stderr


def test_grpcurl_output_is_decoded_explicitly_as_utf8_with_replacement():
    """text=True декодував за локаллю (C/ASCII - UnicodeDecodeError, а некоректний UTF-8 робив роутер \"недоступним\")."""
    import json
    seen = []

    def fake_run(*args, **kwargs):
        seen.append(kwargs)
        return SimpleNamespace(returncode=0, stdout=json.dumps(make_router_payload()), stderr="")

    with patch("shutil.which", return_value="/usr/bin/grpcurl"), patch("subprocess.run", side_effect=fake_run):
        StarlinkClient().get_router_info()
        StarlinkClient().reboot_dish()
    assert len(seen) >= 2
    for kwargs in seen:
        assert kwargs.get("encoding") == "utf-8" and kwargs.get("errors") == "replace" and "text" not in kwargs


def test_response_helpers_tolerate_missing_parts():
    from app import starlink_client as sc
    assert sc._dish_identity(None) == ("", "", "")
    assert sc._dish_update_fields(None) == ("", 0.0, False)
    assert sc._dish_alerts(None) == ([], False)
    assert sc._router_update_fields({}) == ("", 0.0)
    assert sc._router_alerts({}) == ([], False)
    assert sc._router_clients({"clients": None}) == []
    assert sc._router_update_fields({"state": "3", "softwareDownloadProgress": 0.5})[1] == 50.0


def test_dish_timeout_setting_reaches_the_vendored_grpc_module(monkeypatch):
    from app import config
    monkeypatch.setattr(config, "DISH_HTTP_TIMEOUT", 3.5)
    monkeypatch.setattr(starlink_client, "starlink_grpc", starlink_client._UNLOADED)
    module = starlink_client._grpc_module()
    try:
        assert module is not None and module.REQUEST_TIMEOUT == 3.5
    finally:
        if module is not None:
            module.REQUEST_TIMEOUT = 10        # vendored-модуль спільний для всього процесу тестів


# ---- reboot_reason / swupdate_reboot_* (лише для журналу) ----

def test_update_diagnostic_fields_are_parsed(client_with_resp):
    s = client_with_resp(make_resp(reboot_reason=3, swupdate_reboot_ready=True,
                                   seconds_until_swupdate_reboot_possible=42))
    assert (s.reboot_reason, s.swupdate_reboot_ready, s.swupdate_reboot_wait_s) == ("SWUPDATE_NOW", True, 42)


def test_bad_update_diagnostic_fields_keep_dish_online(client_with_resp):
    s = client_with_resp(make_resp(reboot_reason="junk"))
    assert s.online and s.reboot_reason == ""
