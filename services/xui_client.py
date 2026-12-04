"""Compatibility import for the canonical 3x-ui transport.

Historical maintenance/read callers require an authenticated, fresh snapshot
with a 12-second timeout. Mutating a client is a business operation, not a
generic transport convenience method; use the verified application services.
"""
from xui_client import XUIClient as CanonicalClient


class XUIClient(CanonicalClient):
    """Preserve the read-only compatibility profile without another API client."""

    def __init__(self, url: str, api_token: str, verify_ssl: bool = True):
        if api_token is None or api_token == "":
            raise ValueError("Empty 3x-ui API token")
        super().__init__(url, api_token, timeout=12, max_retries=1,
                         retry_delay=0, verify_ssl=verify_ssl)

    def get_inbounds(self, use_cache: bool = True):
        # The old service client was always uncached, including guarded sync.
        return super().get_inbounds(use_cache=False)
