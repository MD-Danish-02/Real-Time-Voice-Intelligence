from app.providers.telephony.base import TelephonyProvider
from app.providers.telephony.plivo import PlivoTelephonyProvider
from app.providers.provider_safety import require_mock_provider

_REGISTRY: dict[str, type[TelephonyProvider]] = {"plivo": PlivoTelephonyProvider}


def get_telephony_provider(provider_name: str) -> TelephonyProvider:
    require_mock_provider(provider_name, "Telephony")
    cls = _REGISTRY.get(provider_name)
    if not cls:
        raise ValueError("Only the Plivo Voice API is supported for telephony.")
    return cls()
