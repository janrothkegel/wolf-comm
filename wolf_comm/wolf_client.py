import asyncio
import datetime
import json
import logging
import re
from time import monotonic
from typing import Union, Optional

import httpx
from httpx import Headers

from wolf_comm.constants import BASE_URL, BASE_URL_PORTAL, ID, GATEWAY_ID, NAME, SYSTEM_ID, MENU_ITEMS, TAB_VIEWS, BUNDLE_ID, \
    BUNDLE, VALUE_ID_LIST, GUI_ID_CHANGED, SESSION_ID, VALUE_ID, GROUP, VALUE, STATE, VALUES, PARAMETER_ID, UNIT, \
    CELSIUS_TEMPERATURE, BAR, RPM, FLOW, FREQUENCY, PERCENTAGE, LIST_ITEMS, DISPLAY_TEXT, PARAMETER_DESCRIPTORS, TAB_NAME, HOUR, KILOWATT, KILOWATTHOURS, \
    WATTHOURS_KILOWATTHOURS, WATTHOURS_KILOWATTHOURS_MEGAWATTHOURS, \
    LAST_ACCESS, ERROR_CODE, ERROR_TYPE, ERROR_MESSAGE, ERROR_READ_PARAMETER, SYSTEM_LIST, SYSTEM_SHARE_ID, GATEWAY_STATE, IS_ONLINE, WRITE_PARAMETER_VALUES, ISREADONLY, \
    CHILD_PARAMETER_DESCRIPTORS, CHILD_OF, CONTROL_TYPE, CONTROL_TYPE_DATE, CONTROL_TYPE_TIME, CONTROL_TYPE_TIME_PROGRAM
from wolf_comm.create_session import create_session, update_session
from wolf_comm.helpers import bearer_header
from wolf_comm.models import Temperature, Parameter, SimpleParameter, Device, Pressure, ListItemParameter, \
    PercentageParameter, Value, ListItem, HoursParameter, PowerParameter, EnergyParameter, EnergyWhParameter, \
    RPMParameter, FlowParameter, FrequencyParameter, DateParameter, TimeParameter, TimeProgramParameter
from wolf_comm.token_auth import InvalidAuth, Tokens, TokenAuth

_LOGGER = logging.getLogger(__name__)
SPLIT = "---"
RETRY_STATUS_CODES = {401, 500}
INITIAL_LOGIN_DELAY = 5 * 60
MAX_LOGIN_DELAY = 60 * 60


class WolfClient:
    session_id: Optional[int]
    tokens: Optional[Tokens]
    last_access: Optional[datetime.datetime]
    last_failed: bool
    last_session_refesh: Optional[datetime.datetime]
    regional: Optional[dict]
    region_set: str
    expert_mode: bool

    @property
    def client(self):
        if getattr(self, "_client", None) is not None:
            return self._client
        elif getattr(self, "_client_lambda", None) is not None:
            return self._client_lambda()
        elif hasattr(self, "_client"):
            # default mode, accessed synchronously (no running event loop to
            # block); the async paths create the client off-loop first via
            # __ensure_client
            self._client = httpx.AsyncClient()
            return self._client
        else:
            raise RuntimeError("No valid client configuration")

    async def __ensure_client(self) -> None:
        # Default-mode lazy creation: httpx.AsyncClient() builds its SSL
        # context synchronously (blocking disk I/O — load_verify_locations),
        # which must not run inside the event loop (see
        # developers.home-assistant.io/docs/asyncio_blocking_operations).
        if hasattr(self, "_client") and self._client is None:
            loop = asyncio.get_running_loop()
            self._client = await loop.run_in_executor(None, httpx.AsyncClient)

    def __init__(self, username: str, password: str, expert_p=None, region=None, client=None, client_lambda=None):
        if client is not None and client_lambda is not None:
            raise RuntimeError("Only one of client and client_lambda is allowed!")
        elif client is not None:
            self._client = client
        elif client_lambda is not None:
            self._client_lambda = client_lambda
        else:
            # created lazily on first use — building it here would do
            # blocking SSL-context I/O inside the caller's event loop
            self._client = None

        self.tokens = None
        self.token_auth = TokenAuth(username, password)
        self._login_lock = asyncio.Lock()
        self._login_retry_at = 0.0
        self._login_delay = INITIAL_LOGIN_DELAY
        self.session_id = None
        self.last_access = None
        self.last_failed = False
        self.last_session_refesh = None
        self.regional = None
        self.expert_mode = expert_p if expert_p is not None else False
        self.region_set = region if region is not None else "en"

    def __prepare_attempt(self, kwargs) -> dict:
        # Build headers from the ORIGINAL caller headers plus the CURRENT
        # bearer token, and inject the current SessionId into a dict JSON
        # body. Called before every attempt so a retry after re-auth carries
        # the fresh token and session instead of the stale ones.
        headers = {**bearer_header(self.tokens.access_token), **kwargs.get("headers", {})}
        if "json" in kwargs and self.session_id is not None:
            if isinstance(kwargs["json"], dict):
                kwargs["json"][SESSION_ID] = self.session_id
        return headers

    @staticmethod
    def __response_body(resp) -> Optional[dict]:
        try:
            return resp.json()
        except ValueError:
            return None

    async def __request(self, method: str, path: str, **kwargs) -> Union[dict, list]:
        await self.__ensure_client()
        if self.tokens is None or self.tokens.is_expired():
            await self.__authorize_and_session()

        if (
            self.last_session_refesh is None
            or self.last_session_refesh <= datetime.datetime.now()
        ):
            await update_session(self.client, self.tokens.access_token, self.session_id)
            self.last_session_refesh = datetime.datetime.now() + datetime.timedelta(
                seconds=60
            )
            _LOGGER.debug("Session ID: %s extended", self.session_id)

        attempt_tokens = self.tokens
        resp = await self.__execute(self.__prepare_attempt(kwargs), kwargs, method, path)
        if resp.status_code in RETRY_STATUS_CODES:
            _LOGGER.info("Retrying failed request (status code %d)", resp.status_code)
            await self.__authorize_and_session(attempt_tokens)
            resp = await self.__execute(self.__prepare_attempt(kwargs), kwargs, method, path)
            if resp.status_code in RETRY_STATUS_CODES:
                self.last_failed = True
                raise FetchFailed(
                    f"retry returned status code {resp.status_code}",
                    self.__response_body(resp),
                )
        self.last_failed = False
        return resp.json()

    async def __execute(self, headers, kwargs, method, path):
        return await self.client.request(
            method,
            f"{BASE_URL_PORTAL}/{path}",
            **dict(kwargs, headers=Headers(headers)),
        )

    async def __authorize_and_session(self, rejected_tokens: Optional[Tokens] = None) -> None:
        async with self._login_lock:
            # Another request may have replaced the expired or rejected token.
            if (
                self.tokens is not None
                and self.tokens is not rejected_tokens
                and not self.tokens.is_expired()
            ):
                return

            if monotonic() < self._login_retry_at:
                raise FetchFailed("Login deferred after a failed authentication attempt")

            try:
                tokens = await self.token_auth.token(self.client)
            except InvalidAuth:
                # The identity service can block an IP after repeated logins.
                # Leave scheduling to the caller rather than sleeping here.
                self._login_retry_at = monotonic() + self._login_delay
                self._login_delay = min(self._login_delay * 2, MAX_LOGIN_DELAY)
                raise

            session_id = await create_session(self.client, tokens.access_token)
            self.tokens = tokens
            self.session_id = session_id
            self.last_session_refesh = datetime.datetime.now() + datetime.timedelta(seconds=60)
            self._login_retry_at = 0.0
            self._login_delay = INITIAL_LOGIN_DELAY

    # api/portal/GetSystemList
    async def fetch_system_list(self) -> list[Device]:
        system_list = await self.__request("get", "api/portal/GetSystemList")
        _LOGGER.debug("Fetched systems: %s", system_list)
        return [
            Device(system[ID], system[GATEWAY_ID], system[NAME], system.get(SYSTEM_SHARE_ID))
            for system in system_list
        ]

    # api/portal/GetSystemStateList
    async def fetch_system_state_list(self, system_id, gateway_id, system_share_id=None) -> bool:
        system_entry = {SYSTEM_ID: system_id, GATEWAY_ID: gateway_id}
        # shared/foreign systems only resolve when their SystemShareId is sent
        if system_share_id is not None:
            system_entry[SYSTEM_SHARE_ID] = system_share_id
        payload = {
            SESSION_ID: self.session_id,
            SYSTEM_LIST: [system_entry],
        }
        system_state_response = await self.__request(
            "post", "api/portal/GetSystemStateList", json=payload
        )
        _LOGGER.debug("Fetched system state: %s", system_state_response)
        return system_state_response[0][GATEWAY_STATE][IS_ONLINE]

    # api/portal/GetGuiDescriptionForGateway?GatewayId={gateway_id}&SystemId={system_id}
    async def fetch_parameters(self, gateway_id, system_id) -> list[Parameter]:
        await self.load_localized_json(self.region_set)
        payload = {GATEWAY_ID: gateway_id, SYSTEM_ID: system_id}
        desc = await self.__request(
            "get", "api/portal/GetGuiDescriptionForGateway", params=payload
        )
        _LOGGER.debug("Fetched parameters: %s", desc)
        if self.expert_mode:
            descriptors = WolfClient._extract_parameter_descriptors(desc)
            _LOGGER.debug("Found parameter descriptors: %s", len(descriptors))
            descriptors.sort(key=lambda x: x['ValueId'])
            result = [[WolfClient._map_parameter(p, None) for p in descriptors]]
        else:
            tab_views = desc[MENU_ITEMS][0][TAB_VIEWS]
            result = [WolfClient._map_view(view) for view in tab_views]
        result.reverse()
        distinct_ids = []
        flattened = []
        for sublist in result:
            for val in sublist:
                if val is None:
                    _LOGGER.debug("Encountered None value in parameters")
                    continue
                spaceSplit = val.name.split(SPLIT, 2)
                if len(spaceSplit) == 2:
                    key = (
                        spaceSplit[0].split("_")[1]
                        if spaceSplit[0].count("_") > 0
                        else spaceSplit[0]
                    )
                    name = (
                        self.replace_with_localized_text(key)
                        + " "
                        + self.replace_with_localized_text(spaceSplit[1])
                    )
                    val.name = name
                else:
                    val.name = self.replace_with_localized_text(val.name)

                if val.value_id not in distinct_ids:
                    distinct_ids.append(val.value_id)
                    flattened.append(val)
                else:
                    _LOGGER.debug(
                        "Skipping parameter with id %s and name %s",
                        val.value_id,
                        val.name,
                    )
        flattened_fixed = self.fix_duplicated_parameters(flattened)
        return flattened_fixed

    def fix_duplicated_parameters(self, parameters):
        """Fix duplicated parameters."""
        seen = set()
        new_parameters = []
        for parameter in parameters:
            if parameter is None:
                _LOGGER.debug("Encountered None value in parameters")
                continue
            if parameter.value_id not in seen:
                new_parameters.append(parameter)
                seen.add(parameter.value_id)
                _LOGGER.debug("Adding parameter: %s", parameter.value_id)
            else:
                _LOGGER.debug(
                    "Duplicated parameter found: %s. Skipping this parameter",
                    parameter.value_id,
                )
        return new_parameters

    def replace_with_localized_text(self, text: str):
        if self.regional is not None and text in self.regional:
            return self.regional[text]
        return text

    # api/portal/CloseSystem
    async def close_system(self):
        data = {SESSION_ID: self.session_id}
        res = await self.__request("post", "api/portal/CloseSystem", json=data)
        _LOGGER.debug("Close system response: %s", res)

    @staticmethod
    def extract_messages_json(text):
        json_match = re.search(r"messages:\s*({.*?})\s*}", text, re.DOTALL)

        if json_match:
            json_string = json_match.group(1)
            return WolfClient.try_and_parse(json_string, 1000)
        else:
            return None

    @staticmethod
    def try_and_parse(text, times):
        # the line list is the loop state; split once instead of re-splitting
        # the whole payload on every failed attempt
        text_lines = text.split("\n")
        for _ in range(times):
            try:
                return json.loads("\n".join(text_lines))
            except json.JSONDecodeError as e:
                line = e.lineno - 1
                if line >= len(text_lines):
                    # cannot drop another line; retrying would never converge
                    return None
                text_lines.pop(line)
        return None

    async def fetch_localized_text(self, culture: str) -> str:
        # Reuses the shared httpx client instead of creating a throwaway
        # aiohttp session: building a session's default SSL context inside
        # the event loop is a blocking operation that Home Assistant flags
        # (see developers.home-assistant.io/docs/asyncio_blocking_operations).
        await self.__ensure_client()
        resp = await self.client.get(
            f"{BASE_URL}/js/localized-text/text.culture.{culture}.js"
        )
        if resp.status_code in (200, 304):
            return resp.text

        if culture != 'en':
            _LOGGER.debug("Culture %s not found, falling back to English", culture)
            resp = await self.client.get(
                f"{BASE_URL}/js/localized-text/text.culture.en.js"
            )
            if resp.status_code in (200, 304):
                return resp.text

        return ""

    async def load_localized_json(self, region_input: str):
        res = await self.fetch_localized_text(region_input)

        # regex + repair-parse over the whole localization JS is CPU-bound;
        # run it in the executor so the event loop is not stalled
        loop = asyncio.get_running_loop()
        parsed_json = await loop.run_in_executor(
            None, WolfClient.extract_messages_json, res
        )

        if parsed_json is not None:
            self.regional = parsed_json
        else:
            _LOGGER.error("No support for region: %s", region_input)

    # api/portal/GetParameterValues
    async def fetch_value(self, gateway_id, system_id, parameters: list[Parameter]):
        values_combined = []
        bundles = {}
        last_access_map = {}

        for param in parameters:
            bundles.setdefault(param.bundle_id, []).append(param)
            last_access_map.setdefault(param.bundle_id, None)

        for bundle_id, params in bundles.items():
            if not params:
                continue

            data = {
                BUNDLE_ID: bundle_id,
                BUNDLE: False,
                VALUE_ID_LIST: [param.value_id for param in params],
                GATEWAY_ID: gateway_id,
                SYSTEM_ID: system_id,
                GUI_ID_CHANGED: False,
                SESSION_ID: self.session_id,
                LAST_ACCESS: last_access_map[bundle_id],
            }

            _LOGGER.debug('Requesting %s values for BUNDLE_ID: %s', len(params), bundle_id)
            res = await self.__request("post", "api/portal/GetParameterValues", json=data, headers={"Content-Type": "application/json"})

            if ERROR_CODE in res or ERROR_TYPE in res:
                error_msg = f"Error {res.get(ERROR_CODE, '')}: {res.get(ERROR_MESSAGE, str(res))}"
                if ERROR_MESSAGE in res and res[ERROR_MESSAGE] == ERROR_READ_PARAMETER:
                    raise ParameterReadError(error_msg)
                raise FetchFailed(error_msg)

            params_by_value_id = {param.value_id: param for param in params}
            for v in res[VALUES]:
                if VALUE not in v:
                    continue
                param = params_by_value_id.get(v[VALUE_ID])
                value = param.convert_raw_value(v[VALUE]) if param is not None else v[VALUE]
                values_combined.append(Value(v[VALUE_ID], value, v[STATE]))
            last_access_map[bundle_id] = res[LAST_ACCESS]

        _LOGGER.debug('requested values for %s parameters, got values for %s ', len(parameters), len(values_combined))
        return values_combined

    # api/portal/WriteParameterValues
    async def write_value(self, gateway_id, system_id, bundle_id, value: dict):
        """Write a single parameter value.

        ``value`` is a dict with two keys: ``ValueId`` (the parameter's value
        id) and ``State`` (the new value to write) — note this is NOT a
        models.Value instance. Returns the raw API response dict; raises
        ParameterWriteError / WriteFailed on an error response, or FetchFailed
        when the request itself fails (repeated 401/500).
        """
        data = {
            WRITE_PARAMETER_VALUES: [
                {"ValueId": value[VALUE_ID], "Value": value[STATE]}
            ],
            SYSTEM_ID: system_id,
            GATEWAY_ID: gateway_id,
            BUNDLE_ID: bundle_id,
        }

        res = await self.__request(
            "post",
            "api/portal/WriteParameterValues",
            json=data,
            headers={"Content-Type": "application/json"},
        )

        _LOGGER.debug("Written values: %s", res)

        if ERROR_CODE in res or ERROR_TYPE in res:
            error_msg = f"Error {res.get(ERROR_CODE, '')}: {res.get(ERROR_MESSAGE, str(res))}"
            if ERROR_MESSAGE in res and res[ERROR_MESSAGE] == ERROR_READ_PARAMETER:
                raise ParameterWriteError(error_msg)
            raise WriteFailed(error_msg)

        return res

    @staticmethod
    def _map_parameter(parameter: dict, parent: str) -> Parameter:
        value_id = parameter[VALUE_ID]
        name = parameter[NAME]
        parameter_id = parameter[PARAMETER_ID]

        bundle_id = parameter.get(BUNDLE_ID, 1000)
        readonly = parameter.get(ISREADONLY, True)

        if CHILD_OF in parameter:
            # nested descriptor (time program days, party/holiday dates and
            # times): typed by ControlType, since its Unit is "Uhr" or absent
            parent = parameter[CHILD_OF]
            control_type = parameter.get(CONTROL_TYPE)
            if control_type == CONTROL_TYPE_TIME_PROGRAM:
                return TimeProgramParameter(value_id, name, parent, parameter_id, bundle_id, readonly)
            elif control_type == CONTROL_TYPE_DATE:
                return DateParameter(value_id, name, parent, parameter_id, bundle_id, readonly)
            elif control_type == CONTROL_TYPE_TIME:
                return TimeParameter(value_id, name, parent, parameter_id, bundle_id, readonly)

        if UNIT in parameter:
            unit = parameter[UNIT]
            if unit == CELSIUS_TEMPERATURE:
                return Temperature(value_id, name, parent, parameter_id, bundle_id, readonly)
            elif unit == BAR:
                return Pressure(value_id, name, parent, parameter_id, bundle_id, readonly)
            elif unit == PERCENTAGE:
                return PercentageParameter(value_id, name, parent, parameter_id, bundle_id, readonly)
            elif unit == HOUR:
                return HoursParameter(value_id, name, parent, parameter_id, bundle_id, readonly)
            elif unit == KILOWATT:
                return PowerParameter(value_id, name, parent, parameter_id, bundle_id, readonly)
            elif unit == KILOWATTHOURS:
                return EnergyParameter(value_id, name, parent, parameter_id, bundle_id, readonly)
            elif unit in (WATTHOURS_KILOWATTHOURS, WATTHOURS_KILOWATTHOURS_MEGAWATTHOURS):
                return EnergyWhParameter(value_id, name, parent, parameter_id, bundle_id, readonly)
            elif unit == RPM:
                return RPMParameter(value_id, name, parent, parameter_id, bundle_id, readonly)
            elif unit == FLOW:
                return FlowParameter(value_id, name, parent, parameter_id, bundle_id, readonly)
            elif unit == FREQUENCY:
                return FrequencyParameter(value_id, name, parent, parameter_id, bundle_id, readonly)
        elif LIST_ITEMS in parameter:
            items = [ListItem(list_item[VALUE], list_item[DISPLAY_TEXT]) for list_item in parameter[LIST_ITEMS]]
            return ListItemParameter(value_id, name, parent, items, parameter_id, bundle_id, readonly)
        else:
            return SimpleParameter(value_id, name, parent, parameter_id, bundle_id, readonly)

    @staticmethod
    def _map_view(view: dict):
        if "SVGHeatingSchemaConfigDevices" in view:
            units = dict(
                [
                    (unit["valueId"], unit["unit"])
                    for unit in view["SVGHeatingSchemaConfigDevices"][0]["parameters"]
                    if "unit" in unit
                ]
            )

            new_params = []
            for param in view[PARAMETER_DESCRIPTORS]:
                if param[VALUE_ID] in units:
                    param[UNIT] = units[param[VALUE_ID]]
                new_params.append(WolfClient._map_parameter(param, view[TAB_NAME]))
            return new_params
        else:
            return [
                WolfClient._map_parameter(p, view[TAB_NAME])
                for p in WolfClient._with_children(view[PARAMETER_DESCRIPTORS])
            ]

    @staticmethod
    def _with_children(descriptors, bundle_id=None):
        # yields each descriptor followed by its nested ChildParameterDescriptors
        # (time program days, party/holiday dates and times). Children are
        # stamped with CHILD_OF (the names of the enclosing descriptors) and,
        # when known, the enclosing BundleId. Container entries (ValueId 0)
        # only carry a name and more children; they are not yielded.
        def children(descriptor, label):
            for child in descriptor.get(CHILD_PARAMETER_DESCRIPTORS, []):
                if child[VALUE_ID]:
                    if bundle_id is not None:
                        child.setdefault(BUNDLE_ID, bundle_id)
                    child[CHILD_OF] = label
                    yield child
                    yield from children(child, label)
                else:
                    yield from children(child, label + " > " + child[NAME])

        for descriptor in descriptors:
            yield descriptor
            yield from children(descriptor, descriptor[NAME])

    @staticmethod
    def _extract_parameter_descriptors(desc):
        # recursively traverses datastructure returned by GetGuiDescriptionForGateway API and extracts all ParameterDescriptors arrays
        def traverse(item, path='', inherited_bundle=None):
            # Object is a dict, crawl keys
            if type(item) is dict:
                # nearest enclosing BundleId: this dict's own, else the
                # closest ancestor's, threaded down through the recursion
                bundleId = item.get("BundleId", inherited_bundle)

                for key in item:
                    if key == "ParameterDescriptors":
                        _LOGGER.debug("Found ParameterDescriptors at path: %s", path)
                        # Store BundleId from parent in each item for getting values.
                        # Only stamp when one is known — stamping None would bypass
                        # _map_parameter's 1000 default and end up as
                        # "BundleId": null in GetParameterValues requests.
                        if bundleId is not None:
                            for descriptor in item[key]:
                                descriptor["BundleId"] = bundleId
                        yield from WolfClient._with_children(item[key], bundleId)
                    yield from traverse(item[key], path + key + '>', bundleId)

            # Object is a list, crawl list items
            elif type(item) is list:
                i = 0
                for a in item:
                    _LOGGER.debug("Found listitem at path: %s", path)
                    yield from traverse(a, path + str(i) + '>', inherited_bundle)
                    i += 1

        return list(traverse(desc))


class WolfError(Exception):
    """Base exception class for Wolf client errors"""
    def __init__(self, message: str, response: dict = None):
        super().__init__(message)
        self.response = response


class FetchFailed(WolfError):
    """Exception raised when server returns an error while fetching data"""
    def __init__(self, message: str, response: dict = None):
        super().__init__(f"Failed to fetch data: {message}", response)


class ParameterError(WolfError):
    """Base class for parameter-related errors"""
    pass


class ParameterReadError(ParameterError):
    """Exception raised when reading parameters fails"""
    def __init__(self, message: str, response: dict = None):
        super().__init__(f"Failed to read parameters: {message}", response)


class ParameterWriteError(ParameterError):
    """Exception raised when writing parameters fails"""
    def __init__(self, message: str, response: dict = None):
        super().__init__(f"Failed to write parameters: {message}", response)


class WriteFailed(WolfError):
    """Exception raised when server returns an error while writing data"""
    def __init__(self, message: str, response: dict = None):
        super().__init__(f"Failed to write data: {message}", response)
