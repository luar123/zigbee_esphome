from __future__ import annotations

import asyncio
import datetime
import logging
from pathlib import Path
import re

from esphome import automation
import esphome.codegen as cg
from esphome.components import text_sensor
from esphome.components.esp32 import (
    CONF_PARTITIONS,
    add_extra_script,
    add_idf_component,
    add_idf_sdkconfig_option,
    add_partition,
    only_on_variant,
    require_vfs_select,
)
from esphome.components.esp32.const import (
    VARIANT_ESP32C5,
    VARIANT_ESP32C6,
    VARIANT_ESP32H2,
)
import esphome.config_validation as cv
from esphome.const import (
    CONF_AP,
    CONF_AREA,
    CONF_COMPONENTS,
    CONF_DATE,
    CONF_DEBUG,
    CONF_DEVICE,
    CONF_ID,
    CONF_LAMBDA,
    CONF_MAX_LENGTH,
    CONF_NAME,
    CONF_ON_VALUE,
    CONF_POWER_SUPPLY,
    CONF_TRIGGER_ID,
    CONF_TYPE,
    CONF_VALUE,
    CONF_VERSION,
    CONF_WIFI,
    Toolchain,
    __version__ as ESPHOME_VERSION,
)
from esphome.core import CORE, EsphomeError
from esphome.coroutine import CoroPriority, coroutine_with_priority
import esphome.final_validate as fv

from .const import (
    CONF_ACCESS,
    CONF_AS_GENERIC,
    CONF_ATTRIBUTE_ID,
    CONF_ATTRIBUTES,
    CONF_CLUSTERS,
    CONF_DEVICE_TYPE,
    CONF_DEVICE_VERSION,
    CONF_ENDPOINTS,
    CONF_KEEP_ALIVE,
    CONF_MANUFACTURER,
    CONF_NUM,
    CONF_ON_JOIN,
    CONF_ON_REPORT,
    CONF_REPORT,
    CONF_ROLE,
    CONF_ROUTER,
    CONF_SCALE,
    CONF_SLEEPY,
    CONF_TRUST_CENTER_KEY,
    BinarySensor,
    Sensor,
    Switch,
)
from .types import (
    ReportAction,
    ReportAttrAction,
    ResetZigbeeAction,
    SetAttrAction,
    ZigBeeAttribute,
    ZigBeeComponent,
    ZigBeeOnReportTrigger,
    ZigBeeOnValueTrigger,
)
from .zigbee_const import ATTR_ACCESS, ATTR_TYPE, CLUSTER_ID, CLUSTER_ROLE, DEVICE_ID
from .zigbee_ep import create_ep

try:
    from esphome.components.esp32 import require_mbedtls_tls_extras
except ImportError:

    def require_mbedtls_tls_extras(var):
        pass


DOMAIN = "zigbee"

_LOGGER = logging.getLogger(__name__)

DEPENDENCIES = ["esp32"]

_CALLBACK_AUTOMATIONS = (
    automation.CallbackAutomation(CONF_ON_JOIN, "add_on_join_callback", [(bool, "x")]),
)

comp_ids = 0
ep_list = []
_ep_done_event: asyncio.Event | None = None


def _get_ep_done_event() -> asyncio.Event:
    """Get or create the ep_done_event, ensuring it has a running event loop."""
    global _ep_done_event  # noqa: PLW0603
    if _ep_done_event is None:
        _ep_done_event = asyncio.Event()
    return _ep_done_event


# dummies for upstream compatibility
BINARY_SENSOR_SCHEMA = cv.Schema({})
SENSOR_SCHEMA = cv.Schema({})
SWITCH_SCHEMA = cv.Schema({})
NUMBER_SCHEMA = cv.Schema({})


def validate_binary_sensor(x):
    return x


def validate_sensor(x):
    return x


def validate_switch(x):
    return x


def validate_number(x):
    return x


def validate_light(x):
    return x


async def setup_binary_sensor(sensor, config):
    pass


async def setup_sensor(sensor, config):
    pass


async def setup_switch(switch, config):
    pass


async def setup_light(light, config):
    pass


async def setup_number(number, config, min_value, max_value, step):
    pass


def get_c_size(bits, options):
    return str([n for n in options if n >= int(bits)][0])


def get_c_type(attr_type):
    if attr_type == "BOOL":
        return cg.bool_
    if attr_type == "SINGLE":
        return cg.float_
    if attr_type == "DOUBLE":
        return cg.double
    if "STRING" in attr_type:
        return cg.std_string
    test = re.match(r"^(DATA|UINT|MAP|ENUM)(\d{1,2})$", attr_type)
    if test and test.group(2):
        return getattr(cg, "uint" + get_c_size(test.group(2), [8, 16, 32, 64]))
    test = re.match(r"^INT(\d{1,2})$", attr_type)
    if test and test.group(1):
        return getattr(cg, "int" + get_c_size(test.group(1), [16, 32, 64]))
    if attr_type == "UTC":
        return cg.uint32
    raise EsphomeError(f"Zigbee: type {attr_type} not supported or implemented 1")


def get_cv_by_type(attr_type):
    if attr_type == "BOOL":
        return cv.boolean
    if attr_type in ["SEMI", "SINGLE", "DOUBLE"]:
        return cv.float_
    if "STRING" in attr_type:
        return cv.string
    test = re.match(r"^(DATA|UINT|MAP|ENUM)(\d{1,2})$", attr_type)
    if test and test.group(2):
        return cv.positive_int
    test = re.match(r"^INT(\d{1,2})$", attr_type)
    if test and test.group(1):
        return cv.int_
    if attr_type == "UTC":
        return cv.uint32_t
    raise cv.Invalid(f"Zigbee: type {attr_type} not supported or implemented 2")


def get_default_by_type(attr_type: str) -> str | bool | int | float:
    if attr_type == "STRING":
        return ""
    if attr_type == "BOOL":
        return False
    if attr_type in ["SINGLE", "DOUBLE"]:
        return float("nan")
    test = re.match(r"^(UINT|ENUM)(\d{1,2})$", attr_type)
    if test:
        # ZCL "invalid value" sentinel for unsigned ints is the maximum (0xFFFF for UINT16)
        return 2 ** (int(test.group(2))) - 1
    test = re.match(r"^INT(\d{1,2})$", attr_type)
    if test:
        # ZCL "invalid value" sentinel for signed ints is the minimum (0x8000 for INT16)
        return -(1 << (int(test.group(1)) - 1))
    return 0


def validate_clusters(config):
    for attr in config.get(CONF_ATTRIBUTES, []):
        if isinstance(config.get(CONF_ID), int) and config.get(CONF_ID) >= 0xFC00:
            if not {CONF_TYPE, CONF_ACCESS, CONF_VALUE} <= attr.keys():
                raise cv.Invalid(
                    f"Parameters {CONF_TYPE}, {CONF_VALUE} and {CONF_ACCESS} are need for custom cluster."
                )
    return config


def validate_string_attributes(config):
    if "STRING" == config[CONF_TYPE]:
        if CONF_MAX_LENGTH not in config.keys():
            raise cv.Invalid(
                f"The '{CONF_MAX_LENGTH}' parameter is mandatory for string attributes."
            )
        if config[CONF_MAX_LENGTH] == 0:
            config[CONF_MAX_LENGTH] = len(config.get(CONF_VALUE, ""))
        # Check that size of default value matches CONF_MAX_LENGTH
        if len(config[CONF_VALUE]) > config[CONF_MAX_LENGTH]:
            raise cv.Invalid(
                "The default value is larger than the maximum length of the string attribute."
            )
    return config


def validate_attributes(config):
    if CONF_VALUE in config:
        config[CONF_VALUE] = get_cv_by_type(config[CONF_TYPE])(config[CONF_VALUE])
    else:
        config[CONF_VALUE] = get_default_by_type(config[CONF_TYPE])
    config[CONF_ACCESS] = (
        ATTR_ACCESS[config[CONF_ACCESS]] + config[CONF_REPORT] * 4
        if CONF_ACCESS in config
        else 0
    )
    validate_string_attributes(config)
    if (CONF_ID not in config) and (
        CONF_DEVICE in config or CONF_ON_VALUE in config or CONF_ON_REPORT in config
    ):
        config[CONF_ID] = cv.declare_id(ZigBeeAttribute)(None)
    elif all(
        i not in config for i in [CONF_ID, CONF_DEVICE, CONF_ON_VALUE, CONF_ON_REPORT]
    ) and (config[CONF_SCALE] != 1.0 or CONF_LAMBDA in config or config[CONF_REPORT]):
        raise cv.Invalid(
            f"Parameters {CONF_SCALE}', '{CONF_LAMBDA}' or '{CONF_REPORT}' are not allowed without '{CONF_ID}', '{CONF_DEVICE}', '{CONF_ON_VALUE}' or '{CONF_ON_REPORT}'."
        )

    return config


def final_validate(config):
    if (
        config.get(CONF_COMPONENTS)
        and config[CONF_COMPONENTS] != "none"
        and CORE.toolchain != Toolchain.PLATFORMIO
        and cv.Version.parse(ESPHOME_VERSION) < cv.Version(2026, 12, 0)
    ):
        raise cv.Invalid(
            "Zigbee basic mode is only supported with PlatformIO toolchain on esphome < 2026.12. Please update or switch to PlatformIO."
        )
    esp_conf = fv.full_config.get()["esp32"]
    if CONF_PARTITIONS in esp_conf:
        with open(
            CORE.relative_config_path(esp_conf[CONF_PARTITIONS]), encoding="utf8"
        ) as f:
            partitions = f.read()
            if "zb_fct" not in partitions:
                raise cv.Invalid(
                    "Add \n'zb_fct, data, fat, , 1K,'\n to your custom partition table."
                )
    if CONF_WIFI in fv.full_config.get():
        if CONF_AP in fv.full_config.get()[CONF_WIFI] and not config.get(CONF_SLEEPY):
            raise cv.Invalid(
                "Wifi Access Point can only be used with Zigbee in sleepy end device mode: "
                "set 'sleepy: true' (and 'router: false'). An always listening Zigbee device "
                "leaves the shared radio no time to serve Access Point clients."
            )
        if config[CONF_ROUTER]:
            _LOGGER.warning(
                "The Zigbee Router might miss packets while Wifi is active and could destabilize "
                "your network. Use only if Wifi is off most of the time."
            )
    if config.get(CONF_SLEEPY):
        if config[CONF_ROUTER]:
            raise cv.Invalid("Zigbee Router cannot be sleepy.")
    global comp_ids  # noqa: PLW0603
    comp_ids = len(CORE.component_ids)
    return config


FINAL_VALIDATE_SCHEMA = cv.Schema(final_validate)


def _require_vfs_select(config):
    """Register VFS select requirement during config validation."""
    # ZigBee uses esp_vfs_eventfd which requires VFS select support
    require_vfs_select()
    return config


CONFIG_SCHEMA = cv.All(
    cv.Schema(
        {
            cv.GenerateID(): cv.declare_id(ZigBeeComponent),
            cv.Optional(CONF_NAME): cv.string,
            cv.Optional(CONF_MANUFACTURER, default="esphome"): cv.string,
            cv.Optional(
                CONF_DATE, default=datetime.datetime.now().strftime("%Y%m%d")
            ): cv.string,
            cv.Optional(CONF_POWER_SUPPLY, default=0): cv.int_,  # make enum
            cv.Optional(CONF_VERSION, default=0): cv.int_,
            cv.Optional(CONF_AREA, default=0): cv.int_,  # make enum
            cv.Optional(CONF_ROUTER, default=False): cv.boolean,
            # cv.Optional(CONF_TRUST_CENTER_KEY): cv.bind_key,
            cv.Optional(CONF_DEVICE_VERSION): cv.int_,
            cv.Optional(CONF_DEBUG, default=False): cv.boolean,
            cv.Optional(CONF_SLEEPY): cv.boolean,
            cv.Optional(CONF_KEEP_ALIVE, default=3000): cv.int_range(100, 65535),
            cv.Optional(CONF_COMPONENTS): cv.Any(
                cv.one_of("all", "none", lower=True),
                cv.ensure_list(cv.use_id(cg.EntityBase)),
            ),
            cv.Optional(CONF_AS_GENERIC, default=False): cv.boolean,
            cv.Optional(CONF_ENDPOINTS): cv.ensure_list(
                cv.Schema(
                    {
                        cv.Required(CONF_DEVICE_TYPE): cv.Any(
                            cv.enum(DEVICE_ID, upper=True), cv.int_range(0xFFF0, 0xFFFF)
                        ),
                        cv.Optional(CONF_NUM): cv.int_range(1, 240),
                        cv.Optional(CONF_CLUSTERS): cv.ensure_list(
                            cv.Schema(
                                {
                                    cv.Required(CONF_ID): cv.Any(
                                        cv.enum(CLUSTER_ID, upper=True),
                                        cv.int_range(0xFC00, 0xFFFF),
                                    ),
                                    cv.Optional(CONF_ROLE, default="Server"): cv.enum(
                                        CLUSTER_ROLE, upper=True
                                    ),
                                    cv.Optional(CONF_ATTRIBUTES): cv.ensure_list(
                                        cv.Schema(
                                            {
                                                cv.Optional(CONF_ID): cv.declare_id(
                                                    ZigBeeAttribute
                                                ),
                                                cv.Required(CONF_ATTRIBUTE_ID): cv.int_,
                                                cv.Required(CONF_TYPE): cv.enum(
                                                    ATTR_TYPE, upper=True
                                                ),
                                                cv.Optional(CONF_ACCESS): cv.enum(
                                                    ATTR_ACCESS, upper=True
                                                ),
                                                cv.Optional(CONF_VALUE): cv.valid,
                                                cv.Optional(
                                                    CONF_REPORT, default=False
                                                ): cv.Any(
                                                    cv.boolean,
                                                    cv.one_of("force", lower=True),
                                                ),
                                                cv.Optional(
                                                    CONF_ON_VALUE
                                                ): automation.validate_automation(
                                                    {
                                                        cv.GenerateID(
                                                            CONF_TRIGGER_ID
                                                        ): cv.declare_id(
                                                            ZigBeeOnValueTrigger
                                                        ),
                                                    }
                                                ),
                                                cv.Optional(CONF_DEVICE): cv.use_id(
                                                    cg.EntityBase
                                                ),
                                                cv.Optional(
                                                    CONF_SCALE, default=1.0
                                                ): cv.float_,
                                                cv.Optional(
                                                    CONF_LAMBDA
                                                ): cv.returning_lambda,
                                                cv.Optional(
                                                    CONF_MAX_LENGTH
                                                ): cv.int_range(0, 254),
                                                cv.Optional(
                                                    CONF_ON_REPORT
                                                ): automation.validate_automation(
                                                    {
                                                        cv.GenerateID(
                                                            CONF_TRIGGER_ID
                                                        ): cv.declare_id(
                                                            ZigBeeOnReportTrigger
                                                        ),
                                                    }
                                                ),
                                            }
                                        ),
                                        validate_attributes,
                                    ),
                                },
                            ),
                            validate_clusters,
                        ),
                    }
                ),
            ),
            cv.Optional(CONF_ON_JOIN): automation.validate_automation({}),
        }
    ).extend(cv.COMPONENT_SCHEMA),
    cv.require_framework_version(esp_idf=cv.Version(5, 5, 4)),
    _require_vfs_select,
    only_on_variant(
        supported=[
            VARIANT_ESP32H2,
            VARIANT_ESP32C6,
            VARIANT_ESP32C5,
        ]
    ),
)


def find_attr(conf, id):
    for ep in conf[CONF_ENDPOINTS]:
        for cl in ep.get(CONF_CLUSTERS, []):
            for attr in cl.get(CONF_ATTRIBUTES, []):
                if attr.get(CONF_ID) == id:
                    return attr
    raise EsphomeError(f"Zigbee: Cannot find attribute {id}.")


async def attributes_to_code(var, ep_num, cl):
    for attr in cl.get(CONF_ATTRIBUTES, []):
        if attr.get(CONF_ID) is None:
            cg.add(
                var.add_attr(
                    ep_num,
                    CLUSTER_ID.get(cl[CONF_ID], cl[CONF_ID]),
                    CLUSTER_ROLE[cl[CONF_ROLE]],
                    attr[CONF_ATTRIBUTE_ID],
                    ATTR_TYPE[attr[CONF_TYPE]],
                    attr[CONF_ACCESS],
                    attr.get(CONF_MAX_LENGTH, 0),
                    attr[CONF_VALUE],
                )
            )
            continue
        attr_var = cg.new_Pvariable(
            attr[CONF_ID],
            var,
            ep_num,
            CLUSTER_ID.get(cl[CONF_ID], cl[CONF_ID]),
            CLUSTER_ROLE[cl[CONF_ROLE]],
            attr[CONF_ATTRIBUTE_ID],
            ATTR_TYPE[attr[CONF_TYPE]],
            attr[CONF_SCALE],
        )
        await cg.register_component(attr_var, attr)

        cg.add(
            attr_var.add_attr(
                attr[CONF_ACCESS],
                attr.get(CONF_MAX_LENGTH, 0),
                attr[CONF_VALUE],
            )
        )
        if attr[CONF_REPORT]:
            cg.add(attr_var.set_report(attr[CONF_REPORT] == "force"))

        if CONF_LAMBDA in attr:
            lambda_ = await cg.process_lambda(
                attr[CONF_LAMBDA],
                [(cg.float_, "x")],
                return_type=get_c_type(attr[CONF_TYPE]),
            )

        if CONF_DEVICE in attr:
            device = await cg.get_variable(attr[CONF_DEVICE])
            template_arg = cg.TemplateArguments(get_c_type(attr[CONF_TYPE]))
            if CONF_LAMBDA in attr:
                if device.base.type.inherits_from(Sensor):
                    lambda_ = await cg.process_lambda(
                        attr[CONF_LAMBDA],
                        [(cg.float_, "x")],
                        return_type=get_c_type(attr[CONF_TYPE]),
                    )
                elif device.base.type.inherits_from(BinarySensor):
                    lambda_ = await cg.process_lambda(
                        attr[CONF_LAMBDA],
                        [(cg.bool_, "x")],
                        return_type=get_c_type(attr[CONF_TYPE]),
                    )
                elif device.base.type.inherits_from(text_sensor.TextSensor):
                    lambda_ = await cg.process_lambda(
                        attr[CONF_LAMBDA],
                        [(cg.std_string, "x")],
                        return_type=get_c_type(attr[CONF_TYPE]),
                    )
                elif device.base.type.inherits_from(Switch):
                    lambda_ = await cg.process_lambda(
                        attr[CONF_LAMBDA],
                        [(get_c_type(attr[CONF_TYPE]), "x")],
                        return_type=cg.bool_,
                    )
                cg.add(attr_var.connect(template_arg, device, lambda_))
            else:
                cg.add(attr_var.connect(template_arg, device))

        for conf in attr.get(CONF_ON_VALUE, []):
            trigger = cg.new_Pvariable(
                conf[CONF_TRIGGER_ID],
                cg.TemplateArguments(get_c_type(attr[CONF_TYPE])),
                attr_var,
            )
            await cg.register_component(trigger, conf)
            await automation.build_automation(
                trigger, [(get_c_type(attr[CONF_TYPE]), "x")], conf
            )

        for conf in attr.get(CONF_ON_REPORT, []):
            trigger = cg.new_Pvariable(
                conf[CONF_TRIGGER_ID],
                cg.TemplateArguments(get_c_type(attr[CONF_TYPE])),
                attr_var,
            )
            await cg.register_component(trigger, conf)
            value_type = get_c_type(attr[CONF_TYPE])
            automation_arg_type = "esphome::zigbee::ZigBeeReportData" + str(
                cg.TemplateArguments(value_type)
            )
            await automation.build_automation(
                trigger, [(cg.RawExpression(automation_arg_type), "x")], conf
            )


@coroutine_with_priority(CoroPriority.WORKAROUNDS)
async def add_sdkconfigs(config):
    add_idf_sdkconfig_option("CONFIG_LIBC_LOCKS_PLACE_IN_IRAM", True)


async def to_code(config):
    add_idf_component(
        name="espressif/esp-zigbee-lib",
        ref="2.0.5",
    )

    add_idf_sdkconfig_option("CONFIG_ZB_ENABLED", True)
    if config.get(CONF_ROUTER):
        add_idf_sdkconfig_option("CONFIG_ZB_ZCZR", True)
    else:
        add_idf_sdkconfig_option("CONFIG_ZB_ZED", True)

    # Zigbee's crypto platform uses AES-CCM.
    # Keep the esp32 component from trimming them out of mbedTLS.
    require_mbedtls_tls_extras({"CONFIG_MBEDTLS_CCM_C"})

    # add partitions for zigbee
    # add_partition("zb_storage", "data", "nvs", 0x4000)  # 16KB
    add_partition("zb_fct", "data", "fat", 0x1000)  # 4KB, minimum size

    if CONF_WIFI in CORE.config:
        add_idf_sdkconfig_option("CONFIG_ESP_SYSTEM_EVENT_TASK_STACK_SIZE", 4096)
        cg.add_define("CONFIG_WIFI_COEX")
    if config.get(CONF_DEBUG):
        add_idf_sdkconfig_option("CONFIG_ZB_DEBUG_MODE", True)

    # create endpoints
    global ep_list  # noqa: PLW0603
    ep_list, added_ids = create_ep(config, CORE.config)
    if added_ids and (cv.Version.parse(ESPHOME_VERSION) < cv.Version(2026, 12, 0)):
        # update ESPHOME_COMPONENT_COUNT via pre build script
        cg.add_define("ZB_ESPHOME_COMPONENT_COUNT", comp_ids + added_ids)
        add_extra_script(
            "pre",
            "zigbee_pre_build.py",
            Path(__file__).parent / "zigbee_pre_build.py.script",
        )

    # setup zigbee components
    var = cg.new_Pvariable(config[CONF_ID], config[CONF_KEEP_ALIVE])
    await cg.register_component(var, config)

    if CONF_SLEEPY in config:
        cg.add(var.set_sleepy(config[CONF_SLEEPY]))
    if CONF_TRUST_CENTER_KEY in config:
        cg.add(var.set_trust_center_key(config[CONF_TRUST_CENTER_KEY]))
    if CONF_DEVICE_VERSION in config:
        cg.add(var.set_device_version(config[CONF_DEVICE_VERSION]))

    if CONF_NAME not in config:
        config[CONF_NAME] = CORE.name or ""
    cg.add(
        var.set_basic_cluster(
            config[CONF_NAME],
            config[CONF_MANUFACTURER],
            config[CONF_DATE],
            config[CONF_POWER_SUPPLY],
            config[CONF_VERSION],
            0,
            0,
            CORE.area or "",
            config[CONF_AREA],
        )
    )
    for ep in ep_list:
        device_id = DEVICE_ID.get(ep[CONF_DEVICE_TYPE], ep[CONF_DEVICE_TYPE])
        cg.add(var.create_default_cluster(ep[CONF_NUM], device_id))
        for cl in ep.get(CONF_CLUSTERS, []):
            cg.add(
                var.add_cluster(
                    ep[CONF_NUM],
                    CLUSTER_ID.get(cl[CONF_ID], cl[CONF_ID]),
                    CLUSTER_ROLE[cl[CONF_ROLE]],
                )
            )
            await attributes_to_code(var, ep[CONF_NUM], cl)
    _get_ep_done_event().set()
    await automation.build_callback_automations(var, config, _CALLBACK_AUTOMATIONS)
    await add_sdkconfigs(config)


@coroutine_with_priority(CoroPriority.LATE)
async def add_time_clusters(var: ZigBeeComponent) -> int:
    # add time cluster and attributes if not already added by user
    # await _get_ep_done_event().wait()
    time_srv_ep = 240
    time_clnt_ep = 240
    min_ep = 240
    for ep in ep_list:
        has_clnt_time_cluster = False
        has_srvr_time_cluster = False
        for cl in ep.get(CONF_CLUSTERS, []):
            if cl[CONF_ID] == 0x000A or cl[CONF_ID] == "TIME":
                if cl[CONF_ROLE] == "CLIENT":
                    has_clnt_time_cluster = True
                    time_clnt_ep = min(time_clnt_ep, ep[CONF_NUM])
                else:
                    has_srvr_time_cluster = True
                    time_srv_ep = min(time_srv_ep, ep[CONF_NUM])
        if has_clnt_time_cluster and has_srvr_time_cluster:
            return ep[CONF_NUM]
        min_ep = min(min_ep, ep[CONF_NUM])
    if time_srv_ep < time_clnt_ep:
        cg.add(
            var.add_cluster(
                time_srv_ep,
                0x000A,
                CLUSTER_ROLE["CLIENT"],
            )
        )
        return time_srv_ep
    if time_clnt_ep < time_srv_ep:
        cg.add(
            var.add_cluster(
                time_clnt_ep,
                0x000A,
                CLUSTER_ROLE["SERVER"],
            )
        )
        return time_clnt_ep
    cg.add(
        var.add_cluster(
            min_ep,
            0x000A,
            CLUSTER_ROLE["SERVER"],
        )
    )
    cg.add(
        var.add_cluster(
            min_ep,
            0x000A,
            CLUSTER_ROLE["CLIENT"],
        )
    )
    return min_ep


ZIGBEE_ACTION_SCHEMA = cv.Schema(
    {
        cv.GenerateID(): cv.use_id(ZigBeeComponent),
    }
)


@automation.register_action(
    "zigbee.reset",
    ResetZigbeeAction,
    automation.maybe_simple_id(ZIGBEE_ACTION_SCHEMA),
    synchronous=True,
)
async def reset_zigbee_to_code(config, action_id, template_arg, args):
    var = cg.new_Pvariable(action_id, template_arg)
    await cg.register_parented(var, config[CONF_ID])
    return var


@automation.register_action(
    "zigbee.report",
    ReportAction,
    automation.maybe_simple_id(ZIGBEE_ACTION_SCHEMA),
    synchronous=True,
)
async def report_to_code(config, action_id, template_arg, args):
    var = cg.new_Pvariable(action_id, template_arg)
    await cg.register_parented(var, config[CONF_ID])
    return var


ZIGBEE_ATTRIBUTE_ACTION_SCHEMA = cv.Schema(
    {
        cv.GenerateID(): cv.use_id(ZigBeeAttribute),
    }
)

ZIGBEE_SET_ATTR_SCHEMA = cv.All(
    automation.maybe_simple_id(
        ZIGBEE_ATTRIBUTE_ACTION_SCHEMA.extend(
            cv.Schema(
                {
                    cv.Required(CONF_VALUE): cv.templatable(cv.valid),
                }
            )
        )
    ),
)


@automation.register_action(
    "zigbee.setAttr", SetAttrAction, ZIGBEE_SET_ATTR_SCHEMA, synchronous=True
)
async def zigbee_set_attr_to_code(config, action_id, template_arg, args):
    attr = find_attr(
        CORE.config["zigbee"],
        config[CONF_ID],
    )
    template_arg = cg.TemplateArguments(
        get_c_type(attr[CONF_TYPE]),
        template_arg.args if template_arg.args.args else None,
    )
    parent = await cg.get_variable(config[CONF_ID])
    var = cg.new_Pvariable(action_id, template_arg, parent)
    template_ = await cg.templatable(
        config[CONF_VALUE], args, get_c_type(attr[CONF_TYPE])
    )
    cg.add(var.set_value(template_))

    return var


@automation.register_action(
    "zigbee.reportAttr",
    ReportAttrAction,
    automation.maybe_simple_id(ZIGBEE_ATTRIBUTE_ACTION_SCHEMA),
    synchronous=True,
)
async def zigbee_report_attr_to_code(config, action_id, template_arg, args):
    var = cg.new_Pvariable(action_id, template_arg)
    await cg.register_parented(var, config[CONF_ID])
    return var
