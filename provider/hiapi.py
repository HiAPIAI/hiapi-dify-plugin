from typing import Any

from dify_plugin import ToolProvider
from dify_plugin.errors.tool import ToolProviderCredentialValidationError

from utils.client import AuthError, HiAPIError, HiAPIClient


class HiAPIProvider(ToolProvider):
    def _validate_credentials(self, credentials: dict[str, Any]) -> None:
        api_key = (credentials.get("hiapi_api_key") or "").strip()
        if not api_key:
            raise ToolProviderCredentialValidationError("HiAPI API key is required.")
        base_url = (credentials.get("base_url") or "").strip() or None
        try:
            balance = HiAPIClient(api_key, base_url=base_url).check_credentials()
        except AuthError as exc:
            raise ToolProviderCredentialValidationError(str(exc)) from exc
        except HiAPIError as exc:
            raise ToolProviderCredentialValidationError(
                f"Could not validate the HiAPI API key: {exc}"
            ) from exc
        except Exception as exc:  # network, DNS, TLS
            raise ToolProviderCredentialValidationError(
                f"Could not reach HiAPI to validate the API key: {exc}"
            ) from exc
        if not balance:
            # A 200 without the balance object still means "key accepted".
            return
