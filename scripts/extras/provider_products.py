"""
Per-provider product modules.

Smaller providers publish all their products (block/object storage, managed
databases, AI models) in one catalog, so each has a single module exposing
fetch_storage(), fetch_object_storage(), fetch_databases() and/or fetch_ai().
The category dispatchers (fetch_storage.py, fetch_object_storage.py, ...) call
fetch(provider, "<function>") first and fall back to their own fetchers.
"""
import importlib
from typing import Any, Dict, List, Optional

PROVIDER_MODULES: Dict[str, str] = {
    "linode": "linode_products",
    "scaleway": "scaleway_products",
    "ovh": "ovh_products",
    "oci": "oci_products",        # AI + object storage (block storage stays in fetch_storage.py)
    "verda": "verda_products",    # AI inference
    "hetzner": "hetzner_products",
}


def fetch(provider: str, function: str) -> Optional[List[Dict[str, Any]]]:
    """Records from the provider's own module, or None if it has none for this category."""
    module_name = PROVIDER_MODULES.get(provider)
    if module_name is None:
        return None
    module = importlib.import_module(module_name)
    fn = getattr(module, function, None)
    if fn is None:
        return None
    return fn()
