#!/usr/bin/env python3
"""
CloudPriceFinder Data Orchestrator
Coordinates all cloud provider data fetching and processing.
"""

import os
import sys
import json
import time
import logging
import asyncio
import concurrent.futures
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple

# Import individual fetchers
try:
    from fetch_hetzner_v3 import fetch_hetzner_cloud
    HETZNER_VERSION = "v3.0 (Official Libraries)"
except ImportError:
    try:
        from fetch_hetzner_v2 import fetch_hetzner_cloud
        HETZNER_VERSION = "v2.0 (Manual API)"
    except ImportError:
        try:
            from fetch_hetzner import fetch_hetzner_cloud
            HETZNER_VERSION = "v1.0 (Legacy)"
        except ImportError:
            fetch_hetzner_cloud = None  # archived in _archive/ — disabled for v1
            HETZNER_VERSION = "unavailable"
from utils.currency_converter import convert_currency
from utils.data_validator import validate_instance_data

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Configuration
DATA_DIR = Path("data")
OUTPUT_FILE = DATA_DIR / "all_instances.json"  # Keep for backward compatibility
SUMMARY_FILE = DATA_DIR / "summary.json"
PROVIDERS_DIR = DATA_DIR / "providers"
# Every provider fetch is network-bound, so run them all at once (AWS
# parallelises its own regions in worker processes).
MAX_WORKERS = 8
# Soft limit: a provider still running after this is reported as timed out
# and falls back to published data, but its thread cannot be killed, so this
# is not a hard stop — the CI job's timeout-minutes is. A full AWS run takes
# ~45 min on a ~35 Mbit/s line and much less on a CI runner.
TIMEOUT_SECONDS = 2 * 60 * 60

# Provider Configuration - CENTRAL CONTROL FOR DATA FETCHING
# Set 'enabled': False to skip fetching and use existing data files
# Set 'enabled': True to fetch fresh data from the provider's API
# This allows you to selectively update only specific providers
#
# v3 launch providers (Big-4 only):
PROVIDER_CONFIG = {
    'kamatera': {
        'enabled': True,
        'description': 'Kamatera'
    },
    'ibm': {
        'enabled': True,
        'description': 'IBM Cloud VPC'
    },
    'apidly': {
        'enabled': True,
        'description': 'Apidly Cloud GPU servers'
    },
    'verda': {
        'enabled': True,
        'description': 'Verda (DataCrunch) GPU cloud'
    },
    'cherry': {
        'enabled': True,
        'description': 'Cherry Servers'
    },
    'aws': {
        'enabled': True,
        'description': 'Amazon Web Services'
    },
    'azure': {
        'enabled': True,
        'description': 'Microsoft Azure'
    },
    'gcp': {
        'enabled': True,
        'description': 'Google Cloud Platform'
    },
    'oci': {
        'enabled': True,
        'description': 'Oracle Cloud Infrastructure'
    },
    'oci_baremetal': {
        'enabled': False,  # extras — enable manually
        'description': 'Oracle Cloud Infrastructure Bare Metal'
    },
    # v3.1 — disabled for v1 launch
    'hetzner': {
        'enabled': True,
        'description': 'Hetzner Cloud'
    },
    'ovh': {
        'enabled': True,  # v3.1 — disabled for v1 launch
        'description': 'OVH Cloud'
    },
    'linode': {
        'enabled': True,
        'description': 'Akamai (Linode)'
    },
    'noderings': {
        'enabled': True,
        'description': 'NodeRings marketplace (public VPS price index CSV)'
    },
    'scaleway': {
        'enabled': True,  # v3.1 — disabled for v1 launch
        'description': 'Scaleway'
    },
    'vultr': {
        'enabled': True,  # v3.1 — disabled for v1 launch
        'description': 'Vultr'
    },
    'contabo': {
        'enabled': True,
        'description': 'Contabo'
    },
    'vast': {
        'enabled': True,  # v3.1 — marketplace snapshot, disabled for v1 launch
        'description': 'Vast.ai GPU Marketplace'
    },
}

# Providers whose fetcher is a standalone scripts/fetch_<x>.py module exposing
# a fetch function (registered automatically in CloudDataOrchestrator).
MODULE_FETCHERS: Dict[str, Tuple[str, str]] = {
    'hetzner': ('fetch_hetzner_cloud', 'fetch_hetzner_cloud_data'),
    'contabo': ('fetch_contabo', 'fetch_contabo_data'),
    'kamatera': ('fetch_kamatera', 'fetch_kamatera_data'),
    'ibm': ('fetch_ibm', 'fetch_ibm_data'),
    'verda': ('fetch_verda', 'fetch_verda_data'),
    'apidly': ('fetch_apidly', 'fetch_apidly_data'),
    'cherry': ('fetch_cherry', 'fetch_cherry_data'),
    'linode': ('fetch_linode', 'fetch_linode_data'),
    'noderings': ('fetch_noderings', 'fetch_noderings_data'),  # marketplace (public CSV index)
}

# Side fetchers that enrich a provider's records instead of producing their
# own: run whenever that provider is fetched, never fatal (aggregate.py keeps
# the previously published data when one fails). provider -> (module, func).
SIDE_FETCHERS: Dict[str, Tuple[str, str]] = {
    'aws': ('fetch_aws_spot', 'fetch_aws_spot'),  # Spot prices -> aws.spot.raw.json
}


class CloudDataOrchestrator:
    """Orchestrates data collection from all cloud providers."""
    
    def __init__(self):
        self.providers = {
            'hetzner': self._fetch_hetzner,
            'aws': self._fetch_aws,
            'azure': self._fetch_azure,
            'gcp': self._fetch_gcp,
            'oci': self._fetch_oci,
            'oci_baremetal': self._fetch_oci_baremetal,
            'ovh': self._fetch_ovh,
            'vultr': self._fetch_vultr,
            'vast': self._fetch_vast,
            'scaleway': self._fetch_scaleway,
        }
        for pid, (module_name, func_name) in MODULE_FETCHERS.items():
            self.providers[pid] = self._module_fetcher(module_name, func_name)
        self.results = {}
        self.fetched: set = set()  # providers fetched fresh this run (only these are written back)
        self.errors = {}
        
    def _load_existing_data(self, provider: str) -> List[Dict[str, Any]]:
        """Load existing data for a provider from JSON file."""
        # Same rule as aggregate.load_raw: a fetcher run from the CLI writes
        # {provider}.raw.json, so use whichever file is newer.
        candidates = [p for p in (PROVIDERS_DIR / f"{provider}.raw.json", PROVIDERS_DIR / f"{provider}.json") if p.exists()]
        provider_file = max(candidates, key=lambda p: p.stat().st_mtime) if candidates else PROVIDERS_DIR / f"{provider}.json"

        if provider_file.exists():
            try:
                with open(provider_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                logger.info(f"✅ Loaded {len(data)} existing instances from {provider}")
                return data
            except Exception as e:
                logger.error(f"Failed to load existing data for {provider}: {e}")
                return []
        else:
            logger.warning(f"No existing data file found for {provider} at {provider_file}")
            return []
        
    def _fetch_hetzner(self) -> List[Dict[str, Any]]:
        """Fetch Hetzner data using available implementation."""
        try:
            logger.info(f"Fetching Hetzner data using {HETZNER_VERSION}...")
            data = fetch_hetzner_cloud()
            return self._normalize_hetzner_data(data)
        except Exception as e:
            logger.error(f"Hetzner fetch failed: {e}")
            raise
    
    def _fetch_aws(self) -> List[Dict[str, Any]]:
        """Fetch AWS EC2 on-demand + reserved + savings-plan pricing."""
        try:
            import sys
            _scripts_dir = os.path.dirname(os.path.abspath(__file__))
            _repo_root = os.path.dirname(_scripts_dir)
            if _repo_root not in sys.path:
                sys.path.insert(0, _repo_root)
            from scripts.fetch_aws import fetch_aws_data
            logger.info("Fetching AWS EC2 pricing data (all standard regions)…")
            return fetch_aws_data()
        except Exception as e:
            logger.error(f"AWS fetch failed: {e}")
            raise
    
    def _fetch_azure(self) -> List[Dict[str, Any]]:
        """Fetch Azure VM pricing (Consumption + Reservation) from the Retail Prices API."""
        import sys
        _scripts_dir = os.path.dirname(os.path.abspath(__file__))
        _repo_root = os.path.dirname(_scripts_dir)
        if _repo_root not in sys.path:
            sys.path.insert(0, _repo_root)
        from scripts.fetch_azure import fetch_azure_data
        logger.info("Fetching Azure VM pricing data…")
        data = fetch_azure_data()
        if not data:
            # Raise so the orchestrator falls back to the last good data
            # instead of publishing an empty provider.
            raise RuntimeError("Azure fetch returned no instances")
        return data
    
    def _fetch_gcp(self) -> List[Dict[str, Any]]:
        """Fetch GCP Compute Engine pricing via Cloud Billing Catalog API.

        Authentication (in priority order):
          1. GCP_API_KEY env var — used when set (local dev convenience).
          2. Application Default Credentials (ADC) — used in CI after
             google-github-actions/auth@v2 sets up Workload Identity Federation.
        """
        try:
            import os
            _scripts_dir = os.path.dirname(os.path.abspath(__file__))
            _repo_root = os.path.dirname(_scripts_dir)
            if _repo_root not in sys.path:
                sys.path.insert(0, _repo_root)
            from scripts.fetch_gcp import fetch_gcp_data
            api_key = os.environ.get("GCP_API_KEY", "").strip() or None
            if not api_key:
                env_path = Path(_repo_root) / ".env"
                if env_path.exists():
                    with open(env_path) as _fh:
                        for _line in _fh:
                            _line = _line.strip()
                            if _line.startswith("GCP_API_KEY="):
                                api_key = _line.split("=", 1)[1].strip().strip('"').strip("'") or None
                                break
            if api_key:
                logger.info("GCP_API_KEY found — using API key auth.")
            else:
                logger.info("GCP_API_KEY not set — will attempt ADC (Workload Identity / gcloud).")
            logger.info("Fetching GCP Compute Engine pricing data (all standard regions)…")
            return fetch_gcp_data(api_key=api_key)
        except Exception as e:
            logger.error(f"GCP fetch failed: {e}")
            raise
    
    def _fetch_oci(self) -> List[Dict[str, Any]]:
        """Fetch OCI data using OCI fetcher."""
        try:
            logger.info("Fetching Oracle Cloud Infrastructure data...")
            from fetch_oci import fetch_oci_data
            data = fetch_oci_data()
            return data
        except Exception as e:
            logger.error(f"OCI fetch failed: {e}")
            raise
    
    def _fetch_oci_baremetal(self) -> List[Dict[str, Any]]:
        """Fetch OCI bare metal compute shapes."""
        try:
            logger.info("Fetching Oracle Cloud Infrastructure bare metal data...")
            from fetch_oci import fetch_oci_baremetal_data
            return fetch_oci_baremetal_data()
        except Exception as e:
            logger.error(f"OCI bare metal fetch failed: {e}")
            raise

    def _fetch_ovh(self) -> List[Dict[str, Any]]:
        """Fetch OVHcloud compute and bare-metal pricing data."""
        try:
            logger.info("Fetching OVHcloud pricing data...")
            from fetch_ovh import fetch_ovh_data
            return fetch_ovh_data()
        except Exception as e:
            logger.error(f"OVH fetch failed: {e}")
            raise

    @staticmethod
    def _module_fetcher(module_name: str, func_name: str):
        """Lazy wrapper calling scripts/<module_name>.py:<func_name>()."""
        def run() -> List[Dict[str, Any]]:
            import importlib
            return getattr(importlib.import_module(module_name), func_name)()
        return run

    def _fetch_vultr(self) -> List[Dict[str, Any]]:
        """Fetch Vultr data using Vultr fetcher."""
        try:
            logger.info("Fetching Vultr cloud pricing data...")
            from fetch_vultr import fetch_vultr_data
            return fetch_vultr_data()
        except Exception as e:
            logger.error(f"Vultr fetch failed: {e}")
            raise

    def _fetch_vast(self) -> List[Dict[str, Any]]:
        """Fetch Vast.ai GPU marketplace snapshot."""
        try:
            logger.info("Fetching Vast.ai GPU marketplace data...")
            from fetch_vast import fetch_vast_data
            return fetch_vast_data()
        except Exception as e:
            logger.error(f"Vast.ai fetch failed: {e}")
            raise

    def _fetch_scaleway(self) -> List[Dict[str, Any]]:
        """Fetch Scaleway cloud pricing data."""
        try:
            logger.info("Fetching Scaleway cloud pricing data...")
            from fetch_scaleway import fetch_scaleway_data
            return fetch_scaleway_data()
        except Exception as e:
            logger.error(f"Scaleway fetch failed: {e}")
            raise

    def _normalize_hetzner_data(self, data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Normalize Hetzner data to standard format."""
        normalized = []
        for item in data:
            try:
                # Check if item is already in new format (v2.0)
                if 'platform' in item and 'hetzner_metadata' in item:
                    # New format - just add provider and convert currency
                    eur_hourly = item.get('priceEUR_hourly_net', 0)
                    eur_monthly = item.get('priceEUR_monthly_net', 0)
                    
                    # Simple conversion rate - in production, use real-time rates
                    usd_hourly = eur_hourly * 1.1 if eur_hourly else 0
                    usd_monthly = eur_monthly * 1.1 if eur_monthly else 0
                    
                    normalized_item = {
                        **item,  # Keep all existing fields
                        'provider': 'hetzner',
                        'priceUSD_hourly': round(usd_hourly, 6),
                        'priceUSD_monthly': round(usd_monthly, 2),
                        'originalPrice': {
                            'hourly': eur_hourly,
                            'monthly': eur_monthly,
                            'currency': 'EUR'
                        },
                        'regions': item.get('regions', item.get('locations', [])),
                    }
                else:
                    # Legacy format (v1.0) - full normalization
                    eur_hourly = item.get('priceEUR_hourly_net', 0)
                    eur_monthly = item.get('priceEUR_monthly_net', 0)
                    
                    usd_hourly = eur_hourly * 1.1 if eur_hourly else 0
                    usd_monthly = eur_monthly * 1.1 if eur_monthly else 0
                    
                    normalized_item = {
                        'provider': 'hetzner',
                        'platform': 'cloud',  # Legacy is cloud only
                        'type': item.get('type', 'cloud-server'),
                        'instanceType': item.get('instanceType', ''),
                        'vCPU': item.get('vCPU', 0),
                        'memoryGiB': item.get('memoryGiB', 0),
                        'diskType': item.get('diskType'),
                        'diskSizeGB': item.get('diskSizeGB'),
                        'priceUSD_hourly': round(usd_hourly, 6),
                        'priceUSD_monthly': round(usd_monthly, 2),
                        'originalPrice': {
                            'hourly': eur_hourly,
                            'monthly': eur_monthly,
                            'currency': 'EUR'
                        },
                        'regions': item.get('locations', []),
                        'deprecated': item.get('deprecated', False),
                        'source': item.get('source', 'hetzner_api'),
                        'description': item.get('description', ''),
                        'lastUpdated': datetime.now().isoformat(),
                        'raw': item
                    }
                
                if validate_instance_data(normalized_item):
                    normalized.append(normalized_item)
                else:
                    logger.warning(f"Invalid data for Hetzner instance: {item.get('instanceType')}")
                    
            except Exception as e:
                logger.error(f"Error normalizing Hetzner item: {e}")
                continue
        
        return normalized
    
    def _run_side_fetchers(self) -> None:
        """Run SIDE_FETCHERS for enabled providers. Failures are logged only."""
        import importlib
        for provider, (module_name, func_name) in SIDE_FETCHERS.items():
            if not PROVIDER_CONFIG.get(provider, {}).get('enabled'):
                continue
            try:
                logger.info(f"Running {module_name} for {provider}...")
                getattr(importlib.import_module(module_name), func_name)()
            except Exception as e:
                # Non-fatal: aggregate.py reuses the last published data.
                logger.warning(f"⚠️ {module_name} failed (keeping previous data): {e}")
                self.errors[f"{provider}:{module_name}"] = str(e)

    def _fetch_provider_data(self, provider: str) -> tuple[str, List[Dict[str, Any]], Optional[str]]:
        """Fetch data for a single provider with error handling."""
        try:
            logger.info(f"Starting {provider} data fetch...")
            start_time = time.time()
            
            data = self.providers[provider]()
            
            elapsed = time.time() - start_time
            logger.info(f"✅ {provider}: {len(data)} instances in {elapsed:.1f}s")
            
            return provider, data, None
            
        except Exception as e:
            error_msg = f"❌ {provider}: {str(e)}"
            logger.error(error_msg)
            return provider, [], str(e)
    
    async def fetch_all_providers(self) -> Dict[str, List[Dict[str, Any]]]:
        """Fetch data from enabled providers concurrently or load existing data for disabled ones."""
        enabled_providers = []
        disabled_providers = []
        
        # Separate enabled and disabled providers
        for provider in self.providers.keys():
            config = PROVIDER_CONFIG.get(provider, {'enabled': False})
            if config['enabled']:
                enabled_providers.append(provider)
                logger.info(f"🔄 {provider}: ENABLED - Will fetch new data")
            else:
                disabled_providers.append(provider)
                logger.info(f"⏭️  {provider}: DISABLED - Will use existing data")
        
        # Load existing data for disabled providers
        for provider in disabled_providers:
            existing_data = self._load_existing_data(provider)
            self.results[provider] = existing_data
        
        # Fetch new data for enabled providers
        if enabled_providers:
            logger.info(f"Starting concurrent data fetch from {len(enabled_providers)} enabled providers...")
            
            with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
                # Submit tasks only for enabled providers
                future_to_provider = {
                    executor.submit(self._fetch_provider_data, provider): provider
                    for provider in enabled_providers
                }
                
                # Collect results with timeout
                try:
                    for future in concurrent.futures.as_completed(future_to_provider, timeout=TIMEOUT_SECONDS):
                        provider, data, error = future.result()

                        if error:
                            self.errors[provider] = error
                            logger.warning(f"Failed to fetch {provider} data, attempting to load existing data...")
                            self.results[provider] = self._load_existing_data(provider)
                        else:
                            self.results[provider] = data
                            self.fetched.add(provider)
                except concurrent.futures.TimeoutError:
                    # Collect any futures that finished but weren't iterated yet, then fall back for the rest
                    for future, provider in future_to_provider.items():
                        if provider in self.results:
                            continue
                        if future.done():
                            try:
                                _, data, error = future.result(timeout=0)
                                if error:
                                    self.errors[provider] = error
                                    self.results[provider] = self._load_existing_data(provider)
                                else:
                                    self.results[provider] = data
                                    self.fetched.add(provider)
                            except Exception as e:
                                self.errors[provider] = str(e)
                                self.results[provider] = self._load_existing_data(provider)
                        else:
                            logger.error(f"⏱️ {provider}: timed out after {TIMEOUT_SECONDS}s, falling back to existing data")
                            self.errors[provider] = f"Timed out after {TIMEOUT_SECONDS}s"
                            self.results[provider] = self._load_existing_data(provider)
        else:
            logger.info("No providers enabled for fetching, using only existing data")
        
        return self.results
    
    def _generate_summary(self, all_data: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Generate summary statistics."""
        if not all_data:
            return {
                'totalInstances': 0,
                'providersCount': 0,
                'lastUpdated': datetime.now().isoformat(),
                'priceRange': {'min': 0, 'max': 0},
                'byProvider': {},
                'byType': {}
            }
        
        # Calculate statistics
        prices = [item['priceUSD_hourly'] for item in all_data if item['priceUSD_hourly'] > 0]
        
        # Group by provider
        by_provider = {}
        for item in all_data:
            provider = item['provider']
            if provider not in by_provider:
                by_provider[provider] = 0
            by_provider[provider] += 1
        
        # Group by type
        by_type = {}
        for item in all_data:
            item_type = item['type']
            if item_type not in by_type:
                by_type[item_type] = 0
            by_type[item_type] += 1
        
        return {
            'totalInstances': len(all_data),
            'providersCount': len(by_provider),
            'lastUpdated': datetime.now().isoformat(),
            'priceRange': {
                'min': min(prices) if prices else 0,
                'max': max(prices) if prices else 0
            },
            'byProvider': by_provider,
            'byType': by_type,
            'errors': self.errors
        }
    
    def _display_configuration(self):
        """Display the current provider configuration."""
        print("\\n🔧 Provider Configuration:")
        print("-" * 50)
        
        enabled_count = 0
        for provider, config in PROVIDER_CONFIG.items():
            status = "🔄 ENABLED " if config['enabled'] else "⏭️  DISABLED"
            print(f"  {provider.upper():<8} {status} - {config['description']}")
            if config['enabled']:
                enabled_count += 1
        
        print(f"\\n📊 Summary: {enabled_count}/{len(PROVIDER_CONFIG)} providers enabled for fetching")
        if enabled_count < len(PROVIDER_CONFIG):
            print("📝 Note: Disabled providers will use existing data files")
    
    async def run(self) -> bool:
        """Run the complete data orchestration process."""
        print("=== CloudPriceFinder Data Orchestrator ===")
        print(f"Timestamp: {datetime.now().isoformat()}")
        
        # Display configuration
        self._display_configuration()
        
        # Ensure data directories exist
        DATA_DIR.mkdir(exist_ok=True)
        PROVIDERS_DIR.mkdir(exist_ok=True)
        
        try:
            # Fetch all provider data
            print(f"\n📡 Fetching data from {len(self.providers)} providers...")
            await self.fetch_all_providers()
            self._run_side_fetchers()
            
            # Combine all data
            all_data = []
            for provider, data in self.results.items():
                all_data.extend(data)
            
            print(f"\n📊 Processing {len(all_data)} total instances...")
            
            # Generate summary
            summary = self._generate_summary(all_data)
            
            # Save provider-specific data files
            provider_files = {}
            for provider, data in self.results.items():
                # Only write providers fetched this run. Rewriting loaded data
                # would bump the file's mtime and let a stale {provider}.json
                # shadow a newer {provider}.raw.json in the aggregator.
                if data and provider in self.fetched:
                    provider_file = PROVIDERS_DIR / f"{provider}.json"
                    with open(provider_file, 'w', encoding='utf-8') as f:
                        json.dump(data, f, indent=2, ensure_ascii=False)
                    provider_files[provider] = {
                        'file': f"providers/{provider}.json",
                        'count': len(data),
                        'lastUpdated': datetime.now().isoformat()
                    }
                    print(f"💾 Saved {len(data)} {provider} instances to {provider_file}")
            
            # Save combined data (backward compatibility)
            with open(OUTPUT_FILE, 'w', encoding='utf-8') as f:
                json.dump(all_data, f, indent=2, ensure_ascii=False)
            
            # Enhanced summary with provider file info
            summary['providerFiles'] = provider_files
            summary['dataStructure'] = {
                'combined': 'data/all_instances.json',
                'providers': provider_files,
                'description': 'Data available in both combined format and individual provider files'
            }
            
            # Save summary
            with open(SUMMARY_FILE, 'w', encoding='utf-8') as f:
                json.dump(summary, f, indent=2, ensure_ascii=False)
            
            print(f"\n✅ SUCCESS: Saved {len(all_data)} instances to {OUTPUT_FILE}")
            print(f"✅ Summary saved to {SUMMARY_FILE}")

            # Print summary
            print(f"\n📈 Data Summary:")
            for provider, count in summary['byProvider'].items():
                print(f"  {provider}: {count} instances")

            if summary.get('errors') and isinstance(summary['errors'], dict):
                print(f"\n⚠️ Errors encountered:")
                for provider, error in summary['errors'].items():
                    print(f"  {provider}: {error}")

            # Run aggregator to produce three-tier output (index/families/instances)
            print("\n📦 Running build-time aggregator...")
            try:
                import importlib.util, sys as _sys
                _agg_path = Path(__file__).parent / "aggregate.py"
                _spec = importlib.util.spec_from_file_location("aggregate", _agg_path)
                _agg = importlib.util.module_from_spec(_spec)
                _spec.loader.exec_module(_agg)
                agg_ok = _agg.aggregate()
                if agg_ok:
                    print("✅ Aggregation complete: data/index.json + families/ + instances/")
                else:
                    print("⚠️ Aggregation finished with warnings (check output above)")
            except Exception as agg_err:
                logger.error(f"Aggregation failed: {agg_err}")
                print(f"❌ Aggregation error: {agg_err}")

            return len(all_data) > 0

        except Exception as e:
            logger.error(f"Orchestration failed: {e}")
            print(f"\n❌ FATAL ERROR: {e}")
            return False

async def main(enabled_providers: Optional[List[str]] = None):
    """Main function."""
    # Override PROVIDER_CONFIG if specific providers were requested via CLI
    if enabled_providers is not None:
        for provider in PROVIDER_CONFIG:
            PROVIDER_CONFIG[provider]['enabled'] = provider in enabled_providers
        unknown = [p for p in enabled_providers if p not in PROVIDER_CONFIG]
        if unknown:
            logger.warning(f"Unknown providers requested (will be ignored): {unknown}")

    orchestrator = CloudDataOrchestrator()
    success = await orchestrator.run()
    return 0 if success else 1

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="CloudPriceFinder Data Orchestrator"
    )
    parser.add_argument(
        "--providers",
        nargs="+",
        metavar="PROVIDER",
        help=(
            "Space-separated list of providers to fetch (e.g. --providers aws gcp oci). "
            "Overrides the PROVIDER_CONFIG enabled flags at runtime. "
            "All other providers are disabled for this run."
        ),
    )
    args = parser.parse_args()

    exit_code = asyncio.run(main(enabled_providers=args.providers))
    sys.exit(exit_code)