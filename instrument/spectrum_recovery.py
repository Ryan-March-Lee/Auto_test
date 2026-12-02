"""Reopen the original analyzer endpoint without replacing the session's driver."""

from collections.abc import Callable

from pyvisa.errors import Error as VisaError

from application.errors import DeviceCapabilityError, DeviceConnectionError, ProtocolError
from domain.instruments.models import InstrumentIdentity
from infrastructure.logging.app_logging import get_logger

from .drivers import ScpiSpectrumAnalyzerDriver
from .spectrum_bandwidth import apply_spectrum_analyzer_bandwidth, require_supported_spectrum_analyzer
from .transport import VisaScpiTransport
from .transport.scpi_transport import ScpiTransportError
from .transport.visa_transport import is_visa_transfer_failure

logger = get_logger(__name__)
_OPEN_TIMEOUT_MS = 800
_IDN_TIMEOUT_S = 0.6
_BANDWIDTH_TIMEOUT_S = 3.0


def _identity(response: str) -> InstrumentIdentity:
    require_supported_spectrum_analyzer(response)
    try:
        return InstrumentIdentity.from_idn(response)
    except ValueError as error:
        raise ProtocolError("频谱仪 *IDN? 缺少有效的完整设备码") from error


def _release(resource) -> None:
    try:
        resource.close()
    except (VisaError, OSError, ScpiTransportError) as error:
        logger.warning("释放频谱仪 VISA 会话失败：%s", error)


class SpectrumAnalyzerRecovery:
    def __init__(self, manager, address: str, original_idn: str, driver: ScpiSpectrumAnalyzerDriver, *, recorder=None):
        self._manager = manager
        self._address = address
        self._original_idn = original_idn
        self._driver = driver
        self._recorder = recorder

    def __call__(self, check_cancelled: Callable[[], None]) -> None:
        check_cancelled()
        if self._driver.closed or not self._driver.connected:
            raise DeviceConnectionError("频谱仪驱动不在可恢复状态")
        expected = _identity(self._original_idn)
        for attempt in (1, 2):
            try:
                self._reopen(expected, check_cancelled)
            except (DeviceConnectionError, ScpiTransportError) as error:
                check_cancelled()
                if attempt == 2 or (isinstance(error, ScpiTransportError) and not is_visa_transfer_failure(error)):
                    raise
                logger.info("频谱仪原址重连首次失败：%s", error)
            else:
                return

    def _reopen(self, expected: InstrumentIdentity, check_cancelled: Callable[[], None]) -> None:
        check_cancelled()
        try:
            resource = self._manager.open_resource(self._address, open_timeout=_OPEN_TIMEOUT_MS)
        except (VisaError, OSError) as error:
            raise DeviceConnectionError(f"无法重新打开频谱仪 VISA 会话：{error}") from error
        accepted = False
        try:
            check_cancelled()
            transport = VisaScpiTransport(resource, timeout_s=_IDN_TIMEOUT_S, recorder=self._recorder)
            actual = _identity(transport.query("*IDN?"))
            if actual.device_key != expected.device_key:
                raise DeviceCapabilityError("频谱仪原地址返回不同设备身份，禁止自动续测")
            check_cancelled()
            # 用独立驱动验证候选会话；身份和带宽回读通过前不影响在用驱动。
            candidate = ScpiSpectrumAnalyzerDriver(transport)
            candidate.connect(timeout_s=_IDN_TIMEOUT_S)
            apply_spectrum_analyzer_bandwidth(candidate, timeout_s=_BANDWIDTH_TIMEOUT_S)
            check_cancelled()
            previous = self._driver.transport
            self._driver.transport = transport
            accepted = True
        finally:
            if not accepted:
                _release(resource)
        _release(previous)
        logger.info("频谱仪 VISA 原址重连成功，已核验设备身份和固定带宽")
