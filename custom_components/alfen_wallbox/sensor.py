"""Support for Alfen Eve Single Proline Wallbox."""

from dataclasses import dataclass
import datetime
from typing import Any, Final

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType

from . import charging, charging_insights
from .const import CAT, ID, SERVICE_REBOOT_WALLBOX, VALUE, WEEKDAYS
from .coordinator import AlfenConfigEntry
from .entity import AlfenEntity


@dataclass(frozen=True)
class AlfenSensorDescriptionMixin:
    """Define an entity description mixin for sensor entities."""

    api_param: str | None
    unit: str | None
    round_digits: int | None


@dataclass(frozen=True)
class AlfenSensorDescription(SensorEntityDescription, AlfenSensorDescriptionMixin):
    """Class to describe an Alfen sensor entity."""


STATUS_DICT: Final[dict[int, str]] = {
    0: "Unknown",
    1: "Off",
    2: "Booting",
    3: "Check Mains",
    4: "Available",
    5: "Authorizing",
    6: "Authorized",
    7: "Cable connected",
    8: "EV Connected",
    9: "Preparing Charging",
    10: "Wait Vehicle Charging",
    11: "Charging Normal",
    12: "Charging Simplified",
    13: "Suspended Over-Current",
    14: "Suspended HF Switching",
    15: "Suspended EV Disconnected",
    16: "Finish Wait Vehicle",
    17: "Finish Wait Disconnect",
    18: "Error Protective Earth",
    19: "Error Power Failure",
    20: "Error Contactor Fault",
    21: "Error Charging",
    22: "Error Power Failure",
    23: "Error Error Temperature",
    24: "Error Illegal CP Value",
    25: "Error Illegal PP Value",
    26: "Error Too Many Restarts",
    27: "Error",
    28: "Error Message",
    29: "Error Message Not Authorised",
    30: "Error Message Cable Not Supported",
    31: "Error Message S2 Not Opened",
    32: "Error Message Time-Out",
    33: "Reserved",
    34: "In Operative",
    35: "Load Balancing Limited",
    36: "Load Balancing Forced Off",
    38: "Not Charging",
    39: "Solar Charging Wait",
    40: "Charging Non Charging",
    41: "Solar Charging",
    42: "Charge Point Ready, Waiting For Power",
    43: "Partial Solar Charging",
}

DISPLAY_ERROR_DICT: Final[dict[int, str]] = {
    0: "No Error",
    1: "Not able to charge. Please call for support.",
    2: "Charging not started yet, to continue please reconnect cable",
    3: "Too many retries. Please check your charging cable",
    4: "One moment please... Your charging session will resume shortly.",
    5: "One moment please... Your charging session will resume shortly.",
    6: "One moment please... Your charging session will resume shortly.",
    7: "S2 not open. Please reconnect cable.",
    101: "Error in installation. Please check installation",
    102: "Not able to charge. Please call for support.",
    103: "Input voltage too low, not able to charge.",
    104: "Not able to charge. Please call for support.",
    105: "Not able to charge. Please call for support.",
    106: "Not able to charge. Please call for support.",
    108: "Not displayed",
    109: "Not displayed",
    201: "Error in installation. Please check installation or call for support.",
    202: "Input voltage too low, not able to charge. Please call your installer.",
    203: "Inside temperature high. Charging will resume shortly.",
    204: "Temporary set to unavailable.",
    206: "Temporary set to unavailable. Contact CPO or try again later.",
    208: "Not displayed",
    209: "Not displayed",
    210: "Not displayed",
    211: "Not able to lock cable. Please call for support.",
    212: "Error in installation. Please check installation or call for support.",
    213: "Not displayed",
    301: "One moment please your charging session will resume shortly.",
    302: "One moment please your charging session will resume shortly.",
    303: "One moment please your charging session will resume shortly.",
    304: "Charging not started yet to continue please reconnect cable.",
    401: "Inside temperature high. Charging will resume shortly.",
    402: "Inside temperature low. Charging will resume shortly.",
    404: "Not able to lock cable. Please reconnect cable.",
    405: "Cable not supported. Please try connecting your cable again.",
    406: "No communication with vehicle. Please check your charging cable.",
    407: "Not displayed",
}

# The wallbox reports these display states while it is switching between states,
# for example during solar charging. In both cases the display refers to the
# error number (3190_2/3191_2) for the actual error, so the display state alone
# is not enough to report one: state 27 is the generic "Error" and state 28 the
# "Error Message" screen of a wallbox that has an error number to show.
DISPLAY_ERROR_STATES: Final[frozenset[int]] = frozenset({27, 28})

# Display state parameter -> error number parameter, per socket
DISPLAY_ERROR_NUMBER_API_PARAMS: Final[dict[str, str]] = {
    "3190_1": "3190_2",
    "3191_1": "3191_2",
}

MODE_3_STAT_DICT: Final[dict[int, str]] = {
    160: "STATE_A",
    161: "STATE_A1",
    162: "STATE_A1",
    177: "STATE_B1",
    178: "STATE_B2",
    193: "STATE_C1",
    194: "STATE_C2",
    209: "STATE_D1",
    210: "STATE_D2",
    224: "STATE_E",
    240: "STATE_F",
}

ALLOWED_PHASE_DICT: Final[dict[int, str]] = {1: "1 Phase", 3: "3 Phases"}

POWER_STATES_DICT: Final[dict[int, str]] = {
    0: "Normal Operation",
    1: "Inactive",
    2: "Connected ISO15118",
    3: "Wait for EV Connect",
    4: "EV Connected",
    5: "Active",
    6: "Wait for S2 Close",
    7: "Wait for S2 Open",
    8: "Suspended",
    9: "Ventilating",
    10: "Wakeup State E",
    11: "Wakeup State B1",
    12: "Error",
    13: "Error EV Detect",
    14: "Wait for EV Disconnect",
    15: "Prepared",
    16: "Connected ISO15118 Error",
    17: "Count",
}

MAIN_STATE_DICT: Final[dict[int, str]] = {
    -1: "Illegal",
    0: "Unknown",
    1: "Booting",
    2: "Available",
    3: "Cable Connected",
    4: "Cable Connected Timeout",
    5: "EV Connected",
    6: "Button Activated",
    7: "NFC Available",
    8: "NFC Authorised",
    9: "Wait for EV Connect",
    10: "Charging Test Relays",
    11: "Charging Power Off",
    12: "Charging Power Off Low Max Current",
    13: "Charging Power Starting",
    14: "Charging Power On",
    15: "Charging Power On Simplified",
    16: "Charging Wait for EV Reconnect",
    17: "Charging Terminating",
    18: "Charging Wakeup",
    19: "Wait for Disconnect",
    20: "Wait for Release Authorisation",
    21: "Charging Recover from Outage",
    22: "Error",
    23: "Error Message",
    24: "Error Message Cable not Supported",
    25: "Error Illegal Mode 3",
    26: "Error Too Many Restarts",
    27: "Error Charging",
    28: "Error Charging Overcurrent",
    29: "Error Charging HF Contactor Switching",
    30: "Error S2 Not Opened",
    31: "Error Protective Earth",
    32: "Error Relays",
    33: "Error Low Supply Voltage",
    34: "Error Internal Voltage",
    35: "Error Powermeter",
    36: "Error Temperature",
    37: "Suspended",
    38: "Inoperative",
    39: "Reserved",
    40: "Error Charging RCD Signaled",
    41: "Charging Power Off Ventilating",
    42: "Charging Power Off Suspended",
    43: "Charging Power Off Phase Change",
    44: "Wait for Start Metervalue",
    45: "Wait for Stop Metervalue",
    46: "Error Socket Motor",
    47: "Cable Conencted Type E",
    48: "Cable Connected Time out Type E",
    49: "Charging Type E",
    50: "Wait for Disconnect Type E",
    51: "Charging Suspended Type E",
    52: "Charging Low Max Current Type E",
    53: "Invalid Card",
    54: "EV Connected Unauthorized",
    55: "Wait for Disconnect PP",
}

MAIN_STATE__TMP_DICT: Final[dict[int, str]] = {
    0: "Unknown",
    1: "Available",
    2: "Authorising",
    4: "EV Connected",
    5: "Active",
    8: "Rejected",
    15: "Booting",
    16: "Cable Connected",
    17: "Count",
    19: "Cable Connected Authorising",
    20: "Cable Connected Authorised",
    24: "Cable Connected Rejected",
    48: "EV Connected",
    50: "EV Connected Authorising",
    52: "EV Connected Authorised",
    56: "EV Connected Rejected",
    65: "Cable Locked",
    66: "Cable Started",
    67: "Charging",
    68: "Charging Finishing",
    69: "Charging Finished",
    70: "Cable Unlock",
    71: "Suspended EV",
    72: "Suspended EVSE",
    79: "Wait for Cable Disconnect",
    128: "Timeout Waiting for Cable",
    129: "Timeout Waiting for EV Connect",
    130: "Timeout Waiting for Authorisation",
    131: "Timeout Waiting for S2",
    132: "Timeout Waiting for Cable Removal",
    159: "Offline",
    160: "Inoperative",
    161: "Reserved",
    192: "Error Mask",
    193: "Error Relay",
    194: "Error Temperature",
    195: "Error Overcurrent",
    196: "Error Socket Motor",
    197: "Error Illegal Mode 3",
    198: "Error Energy Meter",
    199: "Error Phase",
    200: "Error Internal RCD",
    201: "Error HF Switching",
    202: "Error Low Supply Voltage",
}

OCPP_BOOT_NOTIFICATION_STATUS_DICT: Final[dict[int, str]] = {
    0: "Not Sent",
    1: "Awaiting Reply",
    2: "Rejected",
    3: "Accepted",
    4: "Pending",
}

MODBUS_CONNECTION_STATES_DICT: Final[dict[int, str]] = {
    0: "Idle",
    1: "Initializing",
    2: "Normal",
    3: "Warning",
    4: "Error",
}

WIFI_STATUS_DICT: Final[dict[int, str]] = {
    0: "Not Initialized",
    1: "Not Configured",
    2: "Not Connected",
    3: "Connected",
}

ALFEN_SENSOR_TYPES: Final[tuple[AlfenSensorDescription, ...]] = (
    AlfenSensorDescription(
        key="status_socket_1",
        name="Status Code Socket 1",
        icon="mdi:ev-station",
        api_param="2501_2",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="uptime",
        name="System Uptime",
        icon="mdi:timer-outline",
        api_param="2060_0",
        unit=UnitOfTime.MILLISECONDS,
        round_digits=0,
        device_class=SensorDeviceClass.DURATION,
    ),
    AlfenSensorDescription(
        key="last_modify_datetime",
        name="Last Modify Config datetime",
        icon="mdi:timer-outline",
        api_param="2187_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="system_date_time",
        name="Clock Difference",
        icon="mdi:timer-outline",
        api_param="2059_0",
        unit=UnitOfTime.MINUTES,
        round_digits=None,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.DURATION,
    ),
    AlfenSensorDescription(
        key="bootups",
        name="Number of bootups",
        icon="mdi:reload",
        api_param="2056_0",
        unit=None,
        round_digits=None,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    AlfenSensorDescription(
        key="frequency_socket_1",
        name="Frequency Socket 1",
        icon="mdi:information-outline",
        api_param="2221_12",
        unit=UnitOfFrequency.HERTZ,
        round_digits=0,
    ),
    AlfenSensorDescription(
        key="voltage_l1_socket_1",
        name="Voltage L1N Socket 1",
        icon="mdi:flash",
        api_param="2221_3",
        unit=UnitOfElectricPotential.VOLT,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.VOLTAGE,
    ),
    AlfenSensorDescription(
        key="voltage_l2_socket_1",
        name="Voltage L2N Socket 1",
        icon="mdi:flash",
        api_param="2221_4",
        unit=UnitOfElectricPotential.VOLT,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.VOLTAGE,
    ),
    AlfenSensorDescription(
        key="voltage_l3_socket_1",
        name="Voltage L3N Socket 1",
        icon="mdi:flash",
        api_param="2221_5",
        unit=UnitOfElectricPotential.VOLT,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.VOLTAGE,
    ),
    # AlfenSensorDescription(
    #     key="voltage_l1l2_socket_1",
    #     name="Voltage L1L2 Socket 1",
    #     icon="mdi:flash",
    #     api_param="2221_6",
    #     unit=UnitOfElectricPotential.VOLT,
    #     round_digits=1,
    #     state_class=SensorStateClass.MEASUREMENT,
    #     device_class=SensorDeviceClass.VOLTAGE,
    # ),
    # AlfenSensorDescription(
    #     key="voltage_l2l3_socket_1",
    #     name="Voltage L2L3 Socket 1",
    #     icon="mdi:flash",
    #     api_param="2221_7",
    #     unit=UnitOfElectricPotential.VOLT,
    #     round_digits=1,
    #     state_class=SensorStateClass.MEASUREMENT,
    #     device_class=SensorDeviceClass.VOLTAGE,
    # ),
    # AlfenSensorDescription(
    #     key="voltage_l3l1_socket_1",
    #     name="Voltage L3L1 Socket 1",
    #     icon="mdi:flash",
    #     api_param="2221_8",
    #     unit=UnitOfElectricPotential.VOLT,
    #     round_digits=1,
    #     state_class=SensorStateClass.MEASUREMENT,
    #     device_class=SensorDeviceClass.VOLTAGE,
    # ),
    AlfenSensorDescription(
        key="current_n_socket_1",
        name="Current N Socket 1",
        icon="mdi:current-ac",
        api_param="2221_9",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="current_l1_socket_1",
        name="Current L1 Socket 1",
        icon="mdi:current-ac",
        api_param="2221_A",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="current_l2_socket_1",
        name="Current L2 Socket 1",
        icon="mdi:current-ac",
        api_param="2221_B",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="current_l3_socket_1",
        name="Current L3 Socket 1",
        icon="mdi:current-ac",
        api_param="2221_C",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    # AlfenSensorDescription(
    #    key="current_total_socket_1",
    #    name="Current total Socket 1",
    #    icon="mdi:current-ac",
    #    api_param="2221_D",
    #    unit=UnitOfElectricCurrent.AMPERE,
    #    round_digits=2,
    #    state_class=SensorStateClass.MEASUREMENT,
    #    device_class=SensorDeviceClass.CURRENT,
    AlfenSensorDescription(
        key="active_power_total_socket_1",
        name="Active Power Total Socket 1",
        icon="mdi:circle-slice-3",
        api_param="2221_16",
        unit=UnitOfPower.WATT,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER,
    ),
    AlfenSensorDescription(
        key="meter_reading_socket_1",
        name="Meter Reading Socket 1",
        icon="mdi:counter",
        api_param="2221_22",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        round_digits=None,
        state_class=SensorStateClass.TOTAL_INCREASING,
        device_class=SensorDeviceClass.ENERGY,
    ),
    AlfenSensorDescription(
        key="temperature",
        name="Temperature",
        icon="mdi:thermometer",
        api_param="2201_0",
        unit=UnitOfTemperature.CELSIUS,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.TEMPERATURE,
    ),
    AlfenSensorDescription(
        key="max_temperature",
        name="Max Temperature",
        icon="mdi:thermometer",
        api_param="2249_0",
        unit=UnitOfTemperature.CELSIUS,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.TEMPERATURE,
    ),
    AlfenSensorDescription(
        key="min_temperature",
        name="Minimum Temperature",
        icon="mdi:thermometer",
        api_param="2249_1",
        unit=UnitOfTemperature.CELSIUS,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.TEMPERATURE,
    ),
    AlfenSensorDescription(
        key="main_static_lb_max_current_socket_1",
        name="Main Static LB Max Current Socket 1",
        icon="mdi:current-ac",
        api_param="212B_0",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="main_active_lb_max_current_socket_1",
        name="Main Active LB Max Current Socket 1",
        icon="mdi:current-ac",
        api_param="212D_0",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="charging_box_identifier",
        name="Customer Ident. number",
        icon="mdi:ev-station",
        api_param="2053_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="boot_reason",
        name="Boot Reason",
        icon="mdi:reload",
        api_param="2057_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="p1_measurements_1",
        name="P1 Meter Phase 1 Current",
        icon="mdi:current-ac",
        api_param="212F_1",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="p1_measurements_2",
        name="P1 Meter Phase 2 Current",
        icon="mdi:current-ac",
        api_param="212F_2",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="p1_measurements_3",
        name="P1 Meter Phase 3 Current",
        icon="mdi:current-ac",
        api_param="212F_3",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="gprs_sim_imsi",
        name="GPRS SIM IMSI",
        icon="mdi:antenna",
        api_param="2104_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="gprs_sim_iccid",
        name="GPRS SIM Serial",
        icon="mdi:antenna",
        api_param="2105_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="gprs_provider",
        name="GPRS Provider",
        icon="mdi:antenna",
        api_param="2112_0",
        unit=None,
        round_digits=None,
    ),
    # AlfenSensorDescription(
    #     key="comm_dhcp_address_1",
    #     name="GPRS DHCP Address",
    #     icon="mdi:antenna",
    #     api_param="2072_1",
    #     unit=None,
    #     round_digits=None,
    # ),
    AlfenSensorDescription(
        key="comm_netmask_address_1",
        name="GPRS Netmask",
        icon="mdi:antenna",
        api_param="2073_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="comm_gateway_address_1",
        name="GPRS Gateway Address",
        icon="mdi:antenna",
        api_param="2074_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="comm_ip_address_1",
        name="GPRS IP Address",
        icon="mdi:antenna",
        api_param="2075_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="comm_bo_short_name",
        name="Backoffice Short Name",
        icon="mdi:antenna",
        api_param="2076_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="comm_gprs_dns_1",
        name="GPRS DNS 1",
        icon="mdi:antenna",
        api_param="2079_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="comm_gprs_dns_2",
        name="GPRS DNS 2",
        icon="mdi:antenna",
        api_param="2080_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="gprs_signal_strength",
        name="GPRS Signal",
        icon="mdi:antenna",
        api_param="2110_0",
        unit=SIGNAL_STRENGTH_DECIBELS,
        round_digits=None,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
    ),
    AlfenSensorDescription(
        key="mobile_weak_signal_threshold",
        name="Mobile Weak Signal Threshold",
        icon="mdi:information-outline",
        api_param="2111_0",
        unit=SIGNAL_STRENGTH_DECIBELS,
        round_digits=0,
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
    ),
    # AlfenSensorDescription(
    #     key="comm_dhcp_address_2",
    #     name="Wired DHCP",
    #     icon="mdi:cable-data",
    #     api_param="207A_1",
    #     unit=None,
    #     round_digits=None,
    # ),
    AlfenSensorDescription(
        key="comm_netmask_address_2",
        name="Wired Netmask",
        icon="mdi:cable-data",
        api_param="207B_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="comm_gateway_address_2",
        name="Wired Gateway Address",
        icon="mdi:cable-data",
        api_param="207C_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="comm_ip_address_2",
        name="Wired IP Address",
        icon="mdi:cable-data",
        api_param="207D_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="comm_wired_dns_1",
        name="Wired DNS 1",
        icon="mdi:cable-data",
        api_param="207E_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="comm_wired_dns_2",
        name="Wired DNS 2",
        icon="mdi:cable-data",
        api_param="207F_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="comm_wired_mac",
        name="Ethernet MAC address",
        icon="mdi:cable-data",
        api_param="2052_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="Protocol Version",
        name="Protocol Version",
        icon="mdi:information-outline",
        api_param="2005_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="model",
        name="Model",
        icon="mdi:information-outline",
        api_param="2050_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="object_id",
        name="Object Number",
        icon="mdi:information-outline",
        api_param="2051_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="comm_car_cp_voltage_high_socket_1",
        name="Car CP Voltage High Socket 1",
        icon="mdi:lightning-bolt",
        api_param="2511_0",
        unit=UnitOfElectricPotential.VOLT,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.VOLTAGE,
    ),
    AlfenSensorDescription(
        key="comm_car_cp_voltage_low_socket_1",
        name="Car CP Voltage Low Socket 1",
        icon="mdi:lightning-bolt",
        api_param="2511_1",
        unit=UnitOfElectricPotential.VOLT,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.VOLTAGE,
    ),
    AlfenSensorDescription(
        key="comm_car_pp_resistance_socket_1",
        name="Car PP resistance Socket 1",
        icon="mdi:resistor",
        api_param="2511_2",
        unit="Ω",
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    AlfenSensorDescription(
        key="comm_car_pwm_duty_cycle_socket_1",
        name="Car PWM Duty Cycle Socket 1",
        icon="mdi:percent",
        api_param="2511_3",
        unit=PERCENTAGE,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER_FACTOR,
    ),
    AlfenSensorDescription(
        key="ps_connector_1_max_allowed_phase",
        name="Connector 1 Max Allowed of Phases",
        icon="mdi:scale-balance",
        unit=None,
        api_param="312E_0",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="ui_state_1",
        name="Display State Socket 1",
        icon="mdi:information-outline",
        unit=None,
        api_param="3190_1",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="ui_error_number_1",
        name="Display Error Number Socket 1",
        icon="mdi:information-outline",
        unit=None,
        api_param="3190_2",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="mode_3_state_socket_1",
        name="Mode3 State Socket 1",
        icon="mdi:information-outline",
        unit=None,
        api_param="2501_4",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="cpo_name",
        name="CPO Name",
        icon="mdi:information-outline",
        unit=None,
        api_param="2722_0",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="power_state_socket_1",
        name="Power State Socket 1",
        icon="mdi:information-outline",
        unit=None,
        api_param="2501_3",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="main_state_socket_1",
        name="Main State Socket 1",
        icon="mdi:information-outline",
        unit=None,
        api_param="2501_1",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="ocpp_boot_notification_state",
        name="OCPP Boot notification State",
        icon="mdi:information-outline",
        unit=None,
        api_param="3600_1",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="modbus_tcp_ip_connection_state",
        name="Modbus TCP/IP Connection State",
        icon="mdi:information-outline",
        unit=None,
        api_param="2540_0",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="main_active_max_current_socket_1",
        name="Main Active Max Current Socket 1",
        icon="mdi:current-ac",
        api_param="212C_0",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="main_start_max_current",
        name="Main Start Max Current",
        icon="mdi:current-ac",
        api_param="2128_0",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
    ),
    AlfenSensorDescription(
        key="main_external_max_current_socket_1",
        name="Main External Max Current Socket 1",
        icon="mdi:current-ac",
        api_param="212A_0",
        unit=UnitOfElectricCurrent.AMPERE,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
        round_digits=2,
    ),
    AlfenSensorDescription(
        key="smart_meter_l1",
        name="Smart Meter Power L1",
        icon="mdi:transmission-tower",
        api_param=None,
        unit=UnitOfPower.WATT,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER,
    ),
    AlfenSensorDescription(
        key="smart_meter_l2",
        name="Smart Meter Power L2",
        icon="mdi:transmission-tower",
        api_param=None,
        unit=UnitOfPower.WATT,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER,
    ),
    AlfenSensorDescription(
        key="smart_meter_l3",
        name="Smart Meter Power L3",
        icon="mdi:transmission-tower",
        api_param=None,
        unit=UnitOfPower.WATT,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER,
    ),
    AlfenSensorDescription(
        key="smart_meter_total",
        name="Smart Meter Power Total",
        icon="mdi:transmission-tower",
        api_param=None,
        unit=UnitOfPower.WATT,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER,
    ),
    AlfenSensorDescription(
        key="smart_meter_voltage_l1",
        name="Smart Meter Voltage L1N",
        icon="mdi:flash",
        api_param="5221_3",
        unit=UnitOfElectricPotential.VOLT,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.VOLTAGE,
    ),
    AlfenSensorDescription(
        key="smart_meter_voltage_l2",
        name="Smart Meter Voltage L2N",
        icon="mdi:flash",
        api_param="5221_4",
        unit=UnitOfElectricPotential.VOLT,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.VOLTAGE,
    ),
    AlfenSensorDescription(
        key="smart_meter_voltage_l3",
        name="Smart Meter Voltage L3N",
        icon="mdi:flash",
        api_param="5221_5",
        unit=UnitOfElectricPotential.VOLT,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.VOLTAGE,
    ),
    AlfenSensorDescription(
        key="smart_meter_power_real_l1",
        name="Smart Meter Real Power L1",
        icon="mdi:counter",
        api_param="3221_13",
        unit=UnitOfPower.KILO_WATT,
        round_digits=None,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER,
    ),
    AlfenSensorDescription(
        key="smart_meter_power_real_l2",
        name="Smart Meter Real Power L2",
        icon="mdi:counter",
        api_param="3221_14",
        unit=UnitOfPower.KILO_WATT,
        round_digits=None,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER,
    ),
    AlfenSensorDescription(
        key="smart_meter_power_real_l3",
        name="Smart Meter Real Power L3",
        icon="mdi:counter",
        api_param="3221_15",
        unit=UnitOfPower.KILO_WATT,
        round_digits=None,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER,
    ),
    AlfenSensorDescription(
        key="smart_meter_power_real_sum",
        name="Smart Meter Real Power Sum",
        icon="mdi:counter",
        api_param="3221_16",
        unit=UnitOfPower.KILO_WATT,
        round_digits=None,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER,
    ),
    # AlfenSensorDescription(
    #     key="smart_meter_voltage_l1L2",
    #     name="Smart Meter Voltage L1L2",
    #     icon="mdi:flash",
    #     api_param="5221_6",
    #     unit=UnitOfElectricPotential.VOLT,
    #     round_digits=1,
    #     state_class=SensorStateClass.MEASUREMENT,
    #     device_class=SensorDeviceClass.VOLTAGE,
    # ),
    # AlfenSensorDescription(
    #     key="smart_meter_voltage_l2l3",
    #     name="Smart Meter Voltage L2L3 Socket 2",
    #     icon="mdi:flash",
    #     api_param="5221_7",
    #     unit=UnitOfElectricPotential.VOLT,
    #     round_digits=1,
    #     state_class=SensorStateClass.MEASUREMENT,
    #     device_class=SensorDeviceClass.VOLTAGE,
    # ),
    # AlfenSensorDescription(
    #     key="smart_meter_voltage_l3l1",
    #     name="Smart Meter Voltage L3L1 Socket 2",
    #     icon="mdi:flash",
    #     api_param="5221_8",
    #     unit=UnitOfElectricPotential.VOLT,
    #     round_digits=1,
    #     state_class=SensorStateClass.MEASUREMENT,
    #     device_class=SensorDeviceClass.VOLTAGE,
    # ),
    AlfenSensorDescription(
        key="smart_meter_active_power_total",
        name="Smart Meter Active Power Total",
        icon="mdi:flash",
        api_param="5221_16",
        unit=UnitOfPower.WATT,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER,
    ),
    AlfenSensorDescription(
        key="smart_meter_current_l1",
        name="Smart Meter Current L1",
        icon="mdi:current-ac",
        api_param="5221_A",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="smart_meter_current_l2",
        name="Smart Meter Current L2",
        icon="mdi:current-ac",
        api_param="5221_B",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="smart_meter_current_l3",
        name="Smart Meter Current L3",
        icon="mdi:current-ac",
        api_param="5221_C",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="smart_meter_current_total",
        name="Smart Meter Current total",
        icon="mdi:current-ac",
        api_param="5221_D",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="number_of_socket",
        name="Number of Sockets",
        icon="mdi:information-outline",
        unit=None,
        api_param="205E_0",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="main_external_min_current_socket_1",
        name="Main External Min Current Socket 1",
        icon="mdi:current-ac",
        api_param="2160_0",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="main_station_active_max_current_socket_1",
        name="Main Station Active Max Current Socket 1",
        icon="mdi:current-ac",
        api_param="2161_0",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="custom_tag_socket_1",
        name="Tag Socket 1",
        icon="mdi:badge-account-outline",
        api_param=None,
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="custom_transaction_socket_1_charging",
        name="Transaction Socket 1 Charging",
        icon="mdi:battery-charging",
        api_param=None,
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL,
        device_class=SensorDeviceClass.ENERGY,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="custom_transaction_socket_1_charging_time",
        name="Transaction Socket 1 Charging Time",
        icon="mdi:clock",
        api_param=None,
        unit=UnitOfTime.MINUTES,
        round_digits=0,
        device_class=SensorDeviceClass.DURATION,
    ),
    AlfenSensorDescription(
        key="custom_transaction_socket_1_charged",
        name="Transaction Socket 1 Last Charge",
        icon="mdi:battery-charging",
        api_param=None,
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        round_digits=None,
        state_class=SensorStateClass.TOTAL,
        device_class=SensorDeviceClass.ENERGY,
    ),
    AlfenSensorDescription(
        key="custom_transaction_socket_1_charged_time",
        name="Transaction Socket 1 Last Charge Time",
        icon="mdi:clock",
        api_param=None,
        unit=UnitOfTime.MINUTES,
        round_digits=0,
        device_class=SensorDeviceClass.DURATION,
    ),
    AlfenSensorDescription(
        key="platform_type",
        name="Platform Type",
        icon="mdi:information-outline",
        api_param="1008_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="manufacturer_hardware_version",
        name="Manufacturer Hardware Version",
        icon="mdi:information-outline",
        api_param="1009_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="manufacturer_software_version",
        name="Manufacturer Software Version",
        icon="mdi:information-outline",
        api_param="100A_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="firmware_version",
        name="Firmware Version",
        icon="mdi:information-outline",
        api_param="2054_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="charge_point_vendor",
        name="Charge Point Vendor",
        icon="mdi:information-outline",
        api_param="2055_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="bootloader_version",
        name="Bootloader Version",
        icon="mdi:information-outline",
        api_param="3182_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="ocpp_boot_last_time_send",
        name="OCPP Boot Last Time Send",
        icon="mdi:information-outline",
        api_param="3600_2",
        unit=None,
        round_digits=0,
    ),
    AlfenSensorDescription(
        key="ocpp_boot_accept_time",
        name="OCPP Boot Accept Time",
        icon="mdi:information-outline",
        api_param="3600_3",
        unit=None,
        round_digits=0,
    ),
    # AlfenSensorDescription(
    #     key="ocpp_Heartbeat_last_received",
    #     name="OCPP Heartbeat Last Received",
    #     icon="mdi:information-outline",
    #     state_class=None,
    #     api_param="3600_6",
    #     unit=None,
    #     round_digits=0,
    # ),
    AlfenSensorDescription(
        key="ocpp_Heartbeat_last_failed",
        name="OCPP Heartbeat Last Failed",
        icon="mdi:information-outline",
        api_param="3600_7",
        state_class=None,
        unit=None,
        round_digits=0,
    ),
    AlfenSensorDescription(
        key="ocpp_Heartbeat_last_sent",
        name="OCPP Heartbeat Last Sent",
        icon="mdi:information-outline",
        api_param="3600_8",
        state_class=None,
        unit=None,
        round_digits=0,
    ),
    AlfenSensorDescription(
        key="socket1.2_max_current",
        name="Socket 1.2 Max Current",
        icon="mdi:current-ac",
        api_param="2173_0",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
    ),
    AlfenSensorDescription(
        key="wifi_netmask",
        name="WiFi Netmask",
        icon="mdi:wifi",
        api_param="3286_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="wifi_gateway",
        name="WiFi Gateway Address",
        icon="mdi:wifi",
        api_param="3287_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="wifi_ip_address",
        name="WiFi IP Address",
        icon="mdi:wifi",
        api_param="3285_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="wifi_dns_1",
        name="WiFi DNS 1",
        icon="mdi:wifi",
        api_param="3288_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="wifi_dns_2",
        name="WiFi DNS 2",
        icon="mdi:wifi",
        api_param="3289_1",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="wifi_rssi",
        name="WiFi RSSI",
        icon="mdi:wifi",
        api_param="328D_0",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="wifi_status",
        name="WiFi Status",
        icon="mdi:wifi",
        api_param="3293_0",
        unit=None,
        round_digits=None,
    ),
)

ALFEN_SENSOR_DUAL_SOCKET_TYPES: Final[tuple[AlfenSensorDescription, ...]] = (
    AlfenSensorDescription(
        key="ps_connector_2_max_allowed_phase",
        name="Connector 2 Max Allowed of Phases",
        icon="mdi:scale-balance",
        unit=None,
        api_param="312F_0",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="main_state_socket_2",
        name="Main State Socket 2",
        icon="mdi:information-outline",
        unit=None,
        api_param="2502_1",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="status_socket_2",
        name="Status Code Socket 2",
        icon="mdi:ev-station",
        api_param="2502_2",
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="power_state_socket_2",
        name="Power State Socket 2",
        icon="mdi:information-outline",
        unit=None,
        api_param="2502_3",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="mode_3_state_socket_2",
        name="Mode3 State Socket 2",
        icon="mdi:information-outline",
        unit=None,
        api_param="2502_4",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="comm_car_cp_voltage_high_socket_2",
        name="Car CP Voltage High Socket 2",
        icon="mdi:lightning-bolt",
        api_param="2512_0",
        unit=UnitOfElectricPotential.VOLT,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.VOLTAGE,
    ),
    AlfenSensorDescription(
        key="comm_car_cp_voltage_low_socket_2",
        name="Car CP Voltage Low Socket 2",
        icon="mdi:lightning-bolt",
        api_param="2512_1",
        unit=UnitOfElectricPotential.VOLT,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.VOLTAGE,
    ),
    AlfenSensorDescription(
        key="comm_car_pp_resistance_socket_2",
        name="Car PP resistance Socket 2",
        icon="mdi:resistor",
        api_param="2512_2",
        unit="Ω",
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    AlfenSensorDescription(
        key="comm_car_pwm_duty_cycle_socket_2",
        name="Car PWM Duty Cycle Socket 2",
        icon="mdi:percent",
        api_param="2512_3",
        unit=PERCENTAGE,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER_FACTOR,
    ),
    AlfenSensorDescription(
        key="main_external_max_current_socket_2",
        name="Main External Max Current Socket 2",
        icon="mdi:current-ac",
        api_param="312A_0",
        unit=UnitOfElectricCurrent.AMPERE,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
        round_digits=2,
    ),
    AlfenSensorDescription(
        key="main_static_lb_max_current_socket_2",
        name="Main Static LB Max Current Socket 2",
        icon="mdi:current-ac",
        api_param="312B_0",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="main_active_lb_max_current_socket_2",
        name="Main Active LB Max Current Socket 2",
        icon="mdi:current-ac",
        api_param="312D_0",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="main_external_min_current_socket_2",
        name="Main External Min Current Socket 2",
        icon="mdi:current-ac",
        api_param="3160_0",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="main_active_max_current_socket_2",
        name="Main Active Max Current Socket 2",
        icon="mdi:current-ac",
        api_param="312C_0",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="ui_state_2",
        name="Display State Socket 2",
        icon="mdi:information-outline",
        unit=None,
        api_param="3191_1",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="ui_error_number_2",
        name="Display Error Number Socket 2",
        icon="mdi:information-outline",
        unit=None,
        api_param="3191_2",
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="frequency_socket_2",
        name="Frequency Socket 2",
        icon="mdi:information-outline",
        api_param="3221_12",
        unit=UnitOfFrequency.HERTZ,
        round_digits=0,
    ),
    AlfenSensorDescription(
        key="meter_reading_socket_2",
        name="Meter Reading Socket 2",
        icon="mdi:counter",
        api_param="3221_22",
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        round_digits=None,
        state_class=SensorStateClass.TOTAL_INCREASING,
        device_class=SensorDeviceClass.ENERGY,
    ),
    AlfenSensorDescription(
        key="active_power_total_socket_2",
        name="Active Power Total Socket 2",
        icon="mdi:circle-slice-3",
        api_param="3221_16",
        unit=UnitOfPower.WATT,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.POWER,
    ),
    AlfenSensorDescription(
        key="voltage_l1_socket_2",
        name="Voltage L1N Socket 2",
        icon="mdi:flash",
        api_param="3221_3",
        unit=UnitOfElectricPotential.VOLT,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.VOLTAGE,
    ),
    AlfenSensorDescription(
        key="voltage_l2_socket_2",
        name="Voltage L2N Socket 2",
        icon="mdi:flash",
        api_param="3221_4",
        unit=UnitOfElectricPotential.VOLT,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.VOLTAGE,
    ),
    AlfenSensorDescription(
        key="voltage_l3_socket_2",
        name="Voltage L3N Socket 2",
        icon="mdi:flash",
        api_param="3221_5",
        unit=UnitOfElectricPotential.VOLT,
        round_digits=1,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.VOLTAGE,
    ),
    # AlfenSensorDescription(
    #     key="voltage_l1l2_socket_2",
    #     name="Voltage L1L2 Socket 2",
    #     icon="mdi:flash",
    #     api_param="3221_6",
    #     unit=UnitOfElectricPotential.VOLT,
    #     round_digits=1,
    #     state_class=SensorStateClass.MEASUREMENT,
    #     device_class=SensorDeviceClass.VOLTAGE,
    # ),
    # AlfenSensorDescription(
    #     key="voltage_l2l3_socket_2",
    #     name="Voltage L2L3 Socket 2",
    #     icon="mdi:flash",
    #     api_param="3221_7",
    #     unit=UnitOfElectricPotential.VOLT,
    #     round_digits=1,
    #     state_class=SensorStateClass.MEASUREMENT,
    #     device_class=SensorDeviceClass.VOLTAGE,
    # ),
    # AlfenSensorDescription(
    #     key="voltage_l3l1_socket_2",
    #     name="Voltage L3L1 Socket 2",
    #     icon="mdi:flash",
    #     api_param="3221_8",
    #     unit=UnitOfElectricPotential.VOLT,
    #     round_digits=1,
    #     state_class=SensorStateClass.MEASUREMENT,
    #     device_class=SensorDeviceClass.VOLTAGE,
    # ),
    AlfenSensorDescription(
        key="current_n_socket_2",
        name="Current N Socket 2",
        icon="mdi:current-ac",
        api_param="3221_9",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="current_l1_socket_2",
        name="Current L1 Socket 2",
        icon="mdi:current-ac",
        api_param="3221_A",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="current_l2_socket_2",
        name="Current L2 Socket 2",
        icon="mdi:current-ac",
        api_param="3221_B",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="current_l3_socket_2",
        name="Current L3 Socket 2",
        icon="mdi:current-ac",
        api_param="3221_C",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="current_total_socket_2",
        name="Current total Socket 2",
        icon="mdi:current-ac",
        api_param="3221_D",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.CURRENT,
    ),
    AlfenSensorDescription(
        key="custom_tag_socket_2",
        name="Tag Socket 2",
        icon="mdi:badge-account-outline",
        api_param=None,
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="custom_transaction_socket_2_stop",
        name="Transaction Socket 2 Stop",
        icon="mdi:badge-account-outline",
        api_param=None,
        unit=None,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="custom_transaction_socket_2_charging",
        name="Transaction Socket 2 Charging",
        icon="mdi:battery-charging",
        api_param=None,
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL,
        device_class=SensorDeviceClass.ENERGY,
        round_digits=None,
    ),
    AlfenSensorDescription(
        key="custom_transaction_socket_2_charging_time",
        name="Transaction Socket 2 Charging Time",
        icon="mdi:clock",
        api_param=None,
        unit=UnitOfTime.MINUTES,
        round_digits=0,
        device_class=SensorDeviceClass.DURATION,
    ),
    AlfenSensorDescription(
        key="custom_transaction_socket_2_charged",
        name="Transaction Socket 2 Last Charge",
        icon="mdi:battery-charging",
        api_param=None,
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        round_digits=None,
        state_class=SensorStateClass.TOTAL,
        device_class=SensorDeviceClass.ENERGY,
    ),
    AlfenSensorDescription(
        key="custom_transaction_socket_2_charged_time",
        name="Transaction Socket 2 Last Charge Time",
        icon="mdi:clock",
        api_param=None,
        unit=UnitOfTime.MINUTES,
        round_digits=0,
        device_class=SensorDeviceClass.DURATION,
    ),
    AlfenSensorDescription(
        key="socket2.2_max_current",
        name="Socket 2.2 Max Current",
        icon="mdi:current-ac",
        api_param="3173_0",
        unit=UnitOfElectricCurrent.AMPERE,
        round_digits=2,
    ),
)


async def async_setup_platform(
    hass: HomeAssistant,
    config: AlfenConfigEntry,
    async_add_entities: AddEntitiesCallback,
    discovery_info=None,
):
    """Set up the Alfen sensor."""


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AlfenConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """Set up using config_entry."""
    sensors = [AlfenSensor(entry, description) for description in ALFEN_SENSOR_TYPES]

    async_add_entities(sensors)
    async_add_entities([AlfenMainSensor(entry, ALFEN_SENSOR_TYPES[0])])
    async_add_entities(
        AlfenScheduleDaySensor(entry, day, weekday) for weekday, day in enumerate(WEEKDAYS)
    )
    async_add_entities(
        [
            AlfenChargingStatusSensor(entry),
            AlfenChargingLimitSensor(entry),
            *(AlfenSessionSensor(entry, kind) for kind in SESSION_SENSOR_KINDS),
            *(AlfenSolarSplitSensor(entry, kind) for kind in SOLAR_SPLIT_SENSORS),
        ]
    )

    coordinator = entry.runtime_data
    if coordinator.device.get_number_of_sockets() == 2:
        sensors = [
            AlfenSensor(entry, description)
            for description in ALFEN_SENSOR_DUAL_SOCKET_TYPES
        ]
        async_add_entities(sensors)

    platform = entity_platform.current_platform.get()
    if platform is not None:
        platform.async_register_entity_service(
            SERVICE_REBOOT_WALLBOX,
            {},
            "async_reboot_wallbox",
        )


class AlfenMainSensor(AlfenEntity):
    """Representation of a Alfen Main Sensor."""

    entity_description: AlfenSensorDescription

    def __init__(
        self, entry: AlfenConfigEntry, description: AlfenSensorDescription
    ) -> None:
        """Initialize the sensor."""
        super().__init__(entry)

        self._sensor = "sensor"
        self.entity_description = description
        self._attr_name = f"{self.coordinator.device.name} {description.name}"

    @property
    def unique_id(self):
        """Return a unique ID."""
        return f"{self.coordinator.device.id}-{self._sensor}"

    @property
    def name(self) -> str | None:
        """Return the name of the sensor."""
        return self._attr_name

    @property
    def icon(self):
        """Return the icon."""
        return "mdi:car-electric"

    @property
    def state(self):
        """Return the state of the sensor."""
        if self.entity_description.api_param in self.coordinator.device.properties:
            prop = self.coordinator.device.properties[self.entity_description.api_param]
            if prop[ID] == self.entity_description.api_param:
                # exception
                # status only from socket 1
                if prop[ID] == "2501_2":
                    return STATUS_DICT.get(prop[VALUE], "Unknown")

                if self.entity_description.round_digits is not None:
                    return round(prop[VALUE], self.entity_description.round_digits)

                return prop[VALUE]

        return "Unknown"

    @property
    def extra_state_attributes(self):
        """Return the default attributes of the element."""
        if self.entity_description.api_param in self.coordinator.device.properties:
            prop = self.coordinator.device.properties[self.entity_description.api_param]
            if prop[ID] == self.entity_description.api_param:
                return {"category": prop[CAT]}
        return None

    async def async_reboot_wallbox(self):
        """Reboot the wallbox."""
        await self.coordinator.device.reboot_wallbox()

    async def async_update(self):
        """Update the sensor."""
        await self.coordinator.device.async_update()

    @property
    def device_info(self):
        """Return a device description for device registry."""
        return self.coordinator.device.device_info


class AlfenSensor(AlfenEntity, SensorEntity):
    """Representation of a Alfen Sensor."""

    entity_description: AlfenSensorDescription

    def __init__(
        self, entry: AlfenConfigEntry, description: AlfenSensorDescription
    ) -> None:
        """Initialize the sensor."""
        super().__init__(entry)

        self._attr_name = f"{self.coordinator.device.name} {description.name}"
        self._attr_unique_id = f"{self._attr_unique_id}-{description.key}"
        self.entity_description = description
        if description.state_class is not None:
            self._attr_state_class = description.state_class
        if description.device_class is not None:
            self._attr_device_class = description.device_class
        if description.unit is not None:
            self._attr_native_unit_of_measurement = description.unit

        self._async_update_attrs()

    def _get_current_value(self) -> StateType | None:
        """Get the current value."""
        if self.entity_description.api_param in self.coordinator.device.properties:
            return self.coordinator.device.properties[
                self.entity_description.api_param
            ][VALUE]
        return None

    @callback
    def _async_update_attrs(self) -> None:
        """Update the state and attributes."""
        self._attr_native_value = self._get_current_value()

    @property
    def unique_id(self) -> str:
        """Return a unique ID."""
        return f"{self.coordinator.device.id}-{self.entity_description.key}"

    @property
    def name(self) -> str | None:
        """Return the name of the sensor."""
        return self._attr_name

    @property
    def icon(self) -> str | None:
        """Return the icon of the sensor."""
        return self.entity_description.icon

    def _processTransactionKWh(
        self, socket: str, entity_description: AlfenSensorDescription
    ):
        if self.coordinator.device.latest_tag is None:
            return None
        ## calculate the usage
        startkWh = None
        mvkWh = None
        stopkWh = None
        lastkWh = None

        for key, value in self.coordinator.device.latest_tag.items():
            if key[0] == socket and key[1] == "start" and key[2] == "kWh":
                startkWh = value
                continue
            if key[0] == socket and key[1] == "mv" and key[2] == "kWh":
                mvkWh = value
                continue
            if key[0] == socket and key[1] == "stop" and key[2] == "kWh":
                stopkWh = value
                continue
            if key[0] == socket and key[1] == "last_start" and key[2] == "kWh":
                lastkWh = value
                continue

        # if the entity_key end with _charging, then we are calculating the charging
        if (
            startkWh is not None
            and mvkWh is not None
            and entity_description.key.endswith("_charging")
        ):
            # if we have stopkWh and it is higher then mvkWh, then we are not charging anymore and we should return 0
            if stopkWh is not None and float(stopkWh) >= float(mvkWh):
                return 0
            value = round(float(mvkWh) - float(startkWh), 2)
            if entity_description.round_digits is not None:
                return round(
                    value,
                    (
                        entity_description.round_digits
                        if entity_description.round_digits > 0
                        else None
                    ),
                )
            return value

        # if the entity_key end with _charged, then we are calculating the charged
        if (
            lastkWh is not None
            and stopkWh is not None
            and entity_description.key.endswith("_charged")
            and float(stopkWh) >= float(lastkWh)
        ):
            value = round(float(stopkWh) - float(lastkWh), 2)
            if entity_description.round_digits is not None:
                return round(
                    value,
                    (
                        entity_description.round_digits
                        if entity_description.round_digits > 0
                        else None
                    ),
                )
            return value
        return None

    def _processTransactionTime(
        self, socket: str, entity_description: AlfenSensorDescription
    ):
        if self.coordinator.device.latest_tag is None:
            return None

        startDate = None
        mvDate = None
        stopDate = None
        lastDate = None

        startDate2 = None
        mvDate2 = None
        stopDate2 = None
        lastDate2 = None

        for key, value in self.coordinator.device.latest_tag.items():
            if key[0] == "socket 1" and key[1] == "start" and key[2] == "date":
                startDate = value
                continue
            if key[0] == "socket 1" and key[1] == "mv" and key[2] == "date":
                mvDate = value
                continue
            if key[0] == "socket 1" and key[1] == "stop" and key[2] == "date":
                stopDate = value
                continue
            if key[0] == "socket 1" and key[1] == "last_start" and key[2] == "date":
                lastDate = value
                continue

            # socket 2
            if key[0] == "socket 2" and key[1] == "start" and key[2] == "date":
                startDate2 = value
                continue
            if key[0] == "socket 2" and key[1] == "mv" and key[2] == "date":
                mvDate2 = value
                continue
            if key[0] == "socket 2" and key[1] == "stop" and key[2] == "date":
                stopDate2 = value
                continue
            if key[0] == "socket 2" and key[1] == "last_start" and key[2] == "date":
                lastDate2 = value
                continue

        if (
            startDate is not None
            and mvDate is not None
            and entity_description.key == "custom_transaction_socket_1_charging_time"
        ):
            return self._getChargingTime(
                startDate, mvDate, stopDate, entity_description
            )

        if (
            startDate2 is not None
            and mvDate2 is not None
            and entity_description.key == "custom_transaction_socket_2_charging_time"
        ):
            return self._getChargingTime(
                startDate2, mvDate2, stopDate2, entity_description
            )

        if (
            lastDate is not None
            and stopDate is not None
            and entity_description.key == "custom_transaction_socket_1_charged_time"
        ):
            return self._getChargedTime(lastDate, stopDate, entity_description)

        if (
            lastDate2 is not None
            and stopDate2 is not None
            and entity_description.key == "custom_transaction_socket_2_charged_time"
        ):
            return self._getChargedTime(lastDate2, stopDate2, entity_description)
        return None

    def _customTransactionCode(self, socker_number: int):
        if self.entity_description.key == f"custom_tag_socket_{socker_number}":
            if self.coordinator.device.latest_tag is None:
                return "No Tag"
            for key, value in self.coordinator.device.latest_tag.items():
                if (
                    key[0] == f"socket {socker_number}"
                    and key[1] == "start"
                    and key[2] == "tag"
                ):
                    return value
            return "No Tag"

        if self.entity_description.key in (
            f"custom_transaction_socket_{socker_number}_charging",
            f"custom_transaction_socket_{socker_number}_charged",
        ):
            value = self._processTransactionKWh(
                f"socket {socker_number}", self.entity_description
            )
            if value is not None:
                return value

        if self.entity_description.key in [
            f"custom_transaction_socket_{socker_number}_charging_time",
            f"custom_transaction_socket_{socker_number}_charged_time",
        ]:
            value = self._processTransactionTime(
                "socket " + str(socker_number), self.entity_description
            )
            if value is not None:
                return value
        return None

    def _getChargedTime(self, lastDate, stopDate, entity_description):
        lastDate = datetime.datetime.strptime(lastDate, "%Y-%m-%d %H:%M:%S")
        stopDate = datetime.datetime.strptime(stopDate, "%Y-%m-%d %H:%M:%S")

        if stopDate < lastDate:
            return None
        # return the value in minutes
        value = round((stopDate - lastDate).total_seconds() / 60, 2)
        if entity_description.round_digits is not None:
            return round(
                value,
                (
                    entity_description.round_digits
                    if entity_description.round_digits > 0
                    else None
                ),
            )
        return value

    def _getChargingTime(self, startDate, mvDate, stopDate, entity_description):
        startDate = datetime.datetime.strptime(startDate, "%Y-%m-%d %H:%M:%S")
        mvDate = datetime.datetime.strptime(mvDate, "%Y-%m-%d %H:%M:%S")
        if stopDate is not None:
            stopDate = datetime.datetime.strptime(stopDate, "%Y-%m-%d %H:%M:%S")

        # if there is a stopdate greater then startDate, then we are not charging anymore
        if stopDate is not None and stopDate > startDate:
            return 0

        # return the value in minutes
        value = round((mvDate - startDate).total_seconds() / 60, 2)
        if entity_description.round_digits is not None:
            return round(
                value,
                (
                    entity_description.round_digits
                    if entity_description.round_digits > 0
                    else None
                ),
            )
        return value

    def _display_error_state(self, error_param: str) -> str:
        """Return the display state text for a display that refers to an error number.

        The wallbox reports the generic error states 27 and 28 on its display
        while it switches between states, for example during solar charging, and
        only the error number tells whether something is actually wrong.
        """
        error_prop = self.coordinator.device.properties.get(error_param)
        error_number = int(error_prop[VALUE]) if error_prop else 0

        if error_number == 0:
            return "No Error"

        error_text = DISPLAY_ERROR_DICT.get(error_number, f"Unknown error {error_number}")
        return f"See error Number: {error_text}"

    @property
    def native_value(self) -> StateType:
        """Return the state of the sensor."""
        # state of none Api param
        if self.entity_description.api_param is None:
            voltage_l1 = None
            voltage_l2 = None
            voltage_l3 = None
            current_l1 = None
            current_l2 = None
            current_l3 = None

            for prop in self.coordinator.device.properties:
                value = self.coordinator.device.properties[prop][VALUE]
                if prop == "5221_3":
                    voltage_l1 = value
                elif prop == "5221_4":
                    voltage_l2 = value
                elif prop == "5221_5":
                    voltage_l3 = value
                elif prop == "212F_1":
                    current_l1 = value
                elif prop == "212F_2":
                    current_l2 = value
                elif prop == "212F_3":
                    current_l3 = value

            if (
                self.entity_description.key == "smart_meter_l1"
                and voltage_l1 is not None
                and current_l1 is not None
            ):
                return round(float(voltage_l1) * float(current_l1), 2)
            if (
                self.entity_description.key == "smart_meter_l2"
                and voltage_l2 is not None
                and current_l2 is not None
            ):
                return round(float(voltage_l2) * float(current_l2), 2)
            if (
                self.entity_description.key == "smart_meter_l3"
                and voltage_l3 is not None
                and current_l3 is not None
            ):
                return round(float(voltage_l3) * float(current_l3), 2)
            if (
                self.entity_description.key == "smart_meter_total"
                and voltage_l1 is not None
                and current_l1 is not None
                and voltage_l2 is not None
                and current_l2 is not None
                and voltage_l3 is not None
                and current_l3 is not None
            ):
                return round(
                    (
                        float(voltage_l1) * float(current_l1)
                        + float(voltage_l2) * float(current_l2)
                        + float(voltage_l3) * float(current_l3)
                    ),
                    2,
                )

        # Custom code for transaction and tag
        for socketNr in (1, 2):
            value = self._customTransactionCode(socketNr)
            if value is not None:
                return value

        if self.entity_description.api_param in self.coordinator.device.properties:
            prop = self.coordinator.device.properties[self.entity_description.api_param]
            # some exception of return value

            # Display state status
            if error_param := DISPLAY_ERROR_NUMBER_API_PARAMS.get(
                self.entity_description.api_param
            ):
                if prop[VALUE] in DISPLAY_ERROR_STATES:
                    return self._display_error_state(error_param)

                return STATUS_DICT.get(prop[VALUE], "Unknown")

            # meter_reading from w to kWh
            if self.entity_description.api_param in ("2221_22", "3221_22"):
                return round((prop[VALUE] / 1000), 2)

            # Car PWM Duty cycle %
            if self.entity_description.api_param == "2511_3":
                return round((prop[VALUE] / 100), self.entity_description.round_digits)

            # if self.entity_description.key == "uptime":
            #    return prop[VALUE]

            if self.entity_description.key == "system_date_time":
                # 1. Convert wallbox timestamp (ms) to a UTC datetime object
                wallbox_time = datetime.datetime.fromtimestamp(
                    prop[VALUE] / 1000, tz=datetime.UTC
                )

                # 2. Calculate the difference from the current time
                diff = datetime.datetime.now(datetime.UTC) - wallbox_time

                # 3. Convert the difference into total minutes
                # Using round(..., 1) gives one decimal place (e.g., 5.5 min)
                return round(diff.total_seconds() / 60, 1)

            # change milliseconds to d/m/y HH:MM:SS
            if self.entity_description.api_param in ("2187_0", "2059_0"):
                return datetime.datetime.fromtimestamp(prop[VALUE] / 1000).strftime(
                    "%d/%m/%Y %H:%M:%S"
                )
            # change milliseconds to HH:MM:SS
            if self.entity_description.api_param in (
                "3600_2",
                "3600_3",
                "3600_6",
                "3600_7",
                "3600_8",
            ):
                return datetime.datetime.fromtimestamp(prop[VALUE] / 1000).strftime(
                    "%H:%M:%S"
                )

            # Allowed phase 1 or Allowed Phase 2
            if self.entity_description.api_param in ("312E_0", "312F_0"):
                return ALLOWED_PHASE_DICT.get(prop[VALUE], "Unknown")

            if self.entity_description.round_digits is not None:
                # Wallbox can report a property with a null value (e.g. no car
                # connected) - guard against that before rounding.
                if prop[VALUE] is None:
                    return None
                return round(prop[VALUE], self.entity_description.round_digits)

            # mode3_state
            if self.entity_description.api_param in ("2501_4", "2502_4"):
                return MODE_3_STAT_DICT.get(prop[VALUE], "Unknown")

            # Socket CPRO State
            if self.entity_description.api_param in ("2501_3", "2502_3"):
                return POWER_STATES_DICT.get(prop[VALUE], "Unknown")

            # Main CSM State
            if self.entity_description.api_param in ("2501_1", "2502_1"):
                return MAIN_STATE_DICT.get(prop[VALUE], "Unknown")

            # OCPP Boot notification
            if self.entity_description.api_param == "3600_1":
                return OCPP_BOOT_NOTIFICATION_STATUS_DICT.get(prop[VALUE], "Unknown")

            # OCPP Boot notification
            if self.entity_description.api_param == "2540_0":
                return MODBUS_CONNECTION_STATES_DICT.get(prop[VALUE], "Unknown")

            # wallbox display message
            if self.entity_description.api_param in ("3190_2", "3191_2"):
                return (
                    str(prop[VALUE])
                    + ": "
                    + DISPLAY_ERROR_DICT.get(prop[VALUE], "Unknown")
                )

            if self.entity_description.api_param == "3293_0":
                return WIFI_STATUS_DICT.get(prop[VALUE], "Unknown")

            # Status code
            if self.entity_description.api_param in ("2501_2", "2502_2"):
                return STATUS_DICT.get(prop[VALUE], "Unknown")

            return prop[VALUE]
        return None

    @property
    def extra_state_attributes(self):
        """Return the default attributes of the element."""
        if self.entity_description.api_param in self.coordinator.device.properties:
            return {
                "category": self.coordinator.device.properties[
                    self.entity_description.api_param
                ][CAT]
            }
        return None

    async def async_update(self):
        """Get the latest data and updates the states."""
        self._async_update_attrs()


def _day_summary(slots: list[charging.TimeSlot]) -> dict[str, Any] | None:
    """Summarise a day's slots; top-level keys describe the first slot."""
    if not slots:
        return None
    first = slots[0].as_dict()
    return {
        "start": first["start"],
        "end": first["end"],
        "power_kw": first["power_kw"],
        "current_a": first["current_a"],
        "phases": first["phases"],
        "slots": [slot.as_dict() for slot in slots],
    }


class AlfenScheduleDaySensor(AlfenEntity, SensorEntity):
    """Sensor showing the charging time slots of a specific day of the week."""

    _attr_icon = "mdi:calendar-today"

    def __init__(self, entry: AlfenConfigEntry, day_name: str, weekday: int) -> None:
        """Initialize."""
        super().__init__(entry)
        device = self.coordinator.device
        self._weekday = weekday
        self._attr_name = f"{device.name} Schedule {day_name}"
        self._attr_unique_id = f"{device.id}-schedule_{day_name.lower()}"

    def _slots(self) -> list[charging.TimeSlot]:
        schedule = charging.schedule_from_profiles(self.coordinator.device.charging_profiles)
        return schedule[self._weekday]

    @property
    def native_value(self) -> str:
        """Return e.g. '00:00-06:00 (11.0 kW), 22:00-24:00 (7.4 kW)' or 'No schedule'."""
        slots = self._slots()
        if not slots:
            return "No schedule"
        return ", ".join(
            f"{charging.seconds_to_hhmm(s.start)}-{charging.seconds_to_hhmm(s.end)} ({s.power_kw} kW)"
            for s in slots
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the slots of the day."""
        summary = _day_summary(self._slots())
        if summary is None:
            return {"scheduled": False, "slots": []}
        return {"scheduled": True, **summary}
# ---------------------------------------------------------------------------
# Charging insights: status, limiting factor, session, solar / grid split
# ---------------------------------------------------------------------------


class AlfenChargingStatusSensor(AlfenEntity, SensorEntity):
    """Human-readable charging status of socket 1."""

    _attr_icon = "mdi:ev-station"
    _attr_translation_key = "charging_status"

    def __init__(self, entry: AlfenConfigEntry) -> None:
        """Initialize."""
        super().__init__(entry)
        device = self.coordinator.device
        self._attr_name = f"{device.name} Charging Status"
        self._attr_unique_id = f"{device.id}-charging_status"

    def _state(self) -> int | None:
        value = charging_insights.prop_value(
            self.coordinator.device.properties, charging_insights.PROP_MAIN_STATE_SOCKET_1
        )
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @property
    def available(self) -> bool:
        """Return True when the main socket state is known."""
        return self._state() is not None

    @property
    def native_value(self) -> str | None:
        """Return the status message."""
        return charging_insights.charging_status(self.coordinator.device.properties)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the raw state for automations and conditional cards."""
        state = self._state()
        return {
            "state_code": state,
            "state": (
                charging_insights.SOCKET_MAIN_STATE.get(state, ("unknown", ""))[0]
                if state is not None
                else None
            ),
            "vehicle_connected": state is not None
            and state not in charging_insights.IDLE_MAIN_STATES,
            "charging": state in charging_insights.CHARGING_MAIN_STATES,
        }


class AlfenChargingLimitSensor(AlfenEntity, SensorEntity):
    """What currently limits the charging current (218F_1)."""

    _attr_icon = "mdi:speedometer-slow"
    _attr_translation_key = "charging_limited_by"

    def __init__(self, entry: AlfenConfigEntry) -> None:
        """Initialize."""
        super().__init__(entry)
        device = self.coordinator.device
        self._attr_name = f"{device.name} Charging Limited By"
        self._attr_unique_id = f"{device.id}-charging_limited_by"

    def _flags(self) -> list[int] | None:
        properties = self.coordinator.device.properties
        if charging_insights.PROP_LIMITING_FACTOR not in properties:
            return None
        return charging_insights.decode_limiting_factor(
            charging_insights.prop_value(properties, charging_insights.PROP_LIMITING_FACTOR)
        )

    @property
    def available(self) -> bool:
        """Return True when the wallbox reports a limiting factor."""
        return self._flags() is not None

    @property
    def native_value(self) -> str | None:
        """Return the limiting factor(s), e.g. 'cable' or 'alb_active'."""
        flags = self._flags()
        if flags is None:
            return None
        if not flags:
            return "none"
        return ", ".join(charging_insights.LIMITING_FACTOR_FLAGS[flag] for flag in flags)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the group (load_balancing / vehicle / installation) and raw flags."""
        flags = self._flags() or []
        return {"group": charging_insights.limiting_group(flags), "flags": flags}


SESSION_SENSOR_KINDS: Final = ("energy", "duration", "max_power")


class AlfenSessionSensor(AlfenEntity, SensorEntity):
    """Energy, duration or peak power of the current (or last) charging session."""

    def __init__(self, entry: AlfenConfigEntry, kind: str) -> None:
        """Initialize."""
        super().__init__(entry)
        device = self.coordinator.device
        self._kind = kind
        self._attr_translation_key = f"session_{kind}"
        self._attr_unique_id = f"{device.id}-session_{kind}"
        if kind == "energy":
            self._attr_name = f"{device.name} Session Energy"
            self._attr_icon = "mdi:battery-charging"
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_state_class = SensorStateClass.TOTAL_INCREASING
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_suggested_display_precision = 2
        elif kind == "duration":
            self._attr_name = f"{device.name} Session Duration"
            self._attr_icon = "mdi:timer-outline"
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_native_unit_of_measurement = UnitOfTime.SECONDS
            self._attr_suggested_unit_of_measurement = UnitOfTime.MINUTES
        else:
            self._attr_name = f"{device.name} Session Max Power"
            self._attr_icon = "mdi:flash"
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
            self._attr_suggested_display_precision = 1

    @property
    def native_value(self) -> float | int | None:
        """Return the session value."""
        session = self.coordinator.device.session
        if self._kind == "energy":
            return session.energy_kwh
        if self._kind == "duration":
            return session.duration_seconds
        return None if session.max_power_w is None else round(session.max_power_w / 1000, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return whether the session is still running and when it started / ended."""
        session = self.coordinator.device.session
        return {
            "active": session.active,
            "start": session.start.isoformat() if session.start else None,
            "end": session.end.isoformat() if session.end else None,
        }


SOLAR_SPLIT_SENSORS: Final = {
    # kind: (name, icon, unique id suffix)
    "solar_power": ("Solar Charging Power", "mdi:solar-power", "solar_charging_power"),
    "grid_power": ("Grid Charging Power", "mdi:transmission-tower", "grid_power"),
    "green_share": ("Green Share", "mdi:leaf", "green_share"),
    "session_green_share": ("Session Green Share", "mdi:leaf-circle", "session_green_share"),
}


class AlfenSolarSplitSensor(AlfenEntity, SensorEntity):
    """How much of the charging power comes from solar vs the grid.

    Uses the smart meter's net power at the grid connection (5221_16): while
    exporting, all charging power is solar; while importing, the imported part is
    grid power. Only available with a smart meter connected to the wallbox.
    """

    def __init__(self, entry: AlfenConfigEntry, kind: str) -> None:
        """Initialize."""
        super().__init__(entry)
        device = self.coordinator.device
        name, icon, unique = SOLAR_SPLIT_SENSORS[kind]
        self._kind = kind
        self._attr_name = f"{device.name} {name}"
        self._attr_icon = icon
        self._attr_translation_key = unique
        self._attr_unique_id = f"{device.id}-{unique}"
        if kind.endswith("_power"):
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_native_unit_of_measurement = UnitOfPower.WATT
            self._attr_suggested_display_precision = 0
        else:
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_suggested_display_precision = 0
            if kind == "green_share":
                self._attr_state_class = SensorStateClass.MEASUREMENT

    def _split(self) -> tuple[float, float]:
        properties = self.coordinator.device.properties
        return charging_insights.solar_grid_split(
            _float_or_none(
                charging_insights.prop_value(
                    properties, charging_insights.PROP_METER_POWER_SOCKET_1
                )
            ),
            _float_or_none(
                charging_insights.prop_value(properties, charging_insights.PROP_SMART_METER_POWER)
            ),
        )

    @property
    def available(self) -> bool:
        """Only with a smart meter connected to the wallbox."""
        return (
            _float_or_none(
                charging_insights.prop_value(
                    self.coordinator.device.properties, charging_insights.PROP_SMART_METER_POWER
                )
            )
            is not None
        )

    @property
    def native_value(self) -> float | None:
        """Return the solar / grid power or the green share."""
        if self._kind == "session_green_share":
            return self.coordinator.device.session.green_share
        solar, grid = self._split()
        if self._kind == "solar_power":
            return round(solar)
        if self._kind == "grid_power":
            return round(grid)
        total = solar + grid
        return round(solar / total * 100, 1) if total > 0 else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the session's solar / grid energy for the session share."""
        if self._kind != "session_green_share":
            return None
        session = self.coordinator.device.session
        return {
            "solar_kwh": round(session.solar_wh / 1000, 2),
            "grid_kwh": round(session.grid_wh / 1000, 2),
        }


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
