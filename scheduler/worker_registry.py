"""Worker registry and discovery for scheduler.

This module manages the pool of available workers and fetches their current
state for scheduling decisions.
"""

import os
import asyncio
import httpx
from typing import List, Dict, Optional
from datetime import datetime, timezone
from datetime import datetime, timedelta
from common.models import WorkerState, WorkerRegistration, Language
from common.constants import WORKER_HEALTH_TIMEOUT, WORKER_STATE_CACHE_TTL


class WorkerRegistry:
    """
    Registry of available workers with health checking and state caching.
    
    Responsibilities:
    - Maintain list of registered workers
    - Fetch worker states on demand
    - Cache worker states to reduce polling overhead
    - Track worker health status
    """
    
    def __init__(self, worker_urls: Optional[List[str]] = None):
        """
        Initialize worker registry.
        
        Args:
            worker_urls: List of worker URLs. If None, reads from environment
                        variable WORKER_URLS (comma-separated)
        """
        if worker_urls is None:
            worker_urls_str = os.getenv("WORKER_URLS", "http://localhost:8001,http://localhost:8002")
            worker_urls = [url.strip() for url in worker_urls_str.split(",")]
        
        self.worker_urls = worker_urls
        self._state_cache: Dict[str, tuple[WorkerState, datetime]] = {}
        self._worker_id_to_url: Dict[str, str] = {}  # Maps worker_id -> worker_url
        self._http_client: Optional[httpx.AsyncClient] = None
        # Online performance model per (worker_id, workload): effective capacity
        # C (ops/s, EWMA-refined after every chunk) and fixed round-trip latency
        # L (s, re-measured by /ping at the start of every parallel job).
        self.perf: Dict[tuple, Dict[str, float]] = {}

    EWMA_ALPHA = 0.3  # C <- 0.7 C + 0.3 measured

    def get_perf(self, worker_id: str, workload: str) -> Optional[Dict[str, float]]:
        return self.perf.get((worker_id, workload))

    def seed_perf(self, worker_id: str, workload: str, capacity: float, latency: float) -> None:
        """Initialise the model from calibration / ping if it has no history yet."""
        self.perf.setdefault((worker_id, workload), {"capacity": capacity, "latency": latency,
                                                     "bandwidth": 0.0, "samples": 0})

    def update_perf(self, worker_id: str, workload: str, capacity: Optional[float] = None,
                    latency: Optional[float] = None, bandwidth: Optional[float] = None,
                    count_sample: bool = True) -> Dict[str, float]:
        """EWMA update with new measurements (any field may be omitted).

        capacity: kernel ops/s (from worker-reported compute time), latency: s,
        bandwidth: bytes/s of payload actually moved (Patch 3). A field with no
        history yet takes the first measurement as is.
        """
        a = self.EWMA_ALPHA
        m = self.perf.setdefault((worker_id, workload), {"capacity": 0.0, "latency": 0.0, "bandwidth": 0.0, "samples": 0})
        m.setdefault("bandwidth", 0.0)
        for key, value in (("capacity", capacity), ("bandwidth", bandwidth)):
            if value is not None and value > 0:
                m[key] = value if m[key] <= 0 else (1 - a) * m[key] + a * value
        if latency is not None and latency >= 0:
            m["latency"] = (1 - a) * m["latency"] + a * latency
        if count_sample:
            m["samples"] = m.get("samples", 0) + 1
        return m

    def bind_worker_id(self, worker_id: str, url: str) -> bool:
        """Map worker_id -> url; refuse if another registered URL already owns that id.

        Two machines starting the same spec would both report e.g. ``gpu-0``;
        silently overwriting the mapping would send one machine's chunks to the
        other (Patch 7). The first URL keeps the id; the duplicate is ignored.
        """
        owner = self._worker_id_to_url.get(worker_id)
        if owner is not None and owner != url and owner in self.worker_urls:
            print(f"[ERROR] worker_id '{worker_id}' at {url} duplicates the one at {owner}; "
                  f"ignoring {url}. Give workers unique ids (local_cluster.py --id-prefix).")
            return False
        self._worker_id_to_url[worker_id] = url
        return True

    def reset_perf(self) -> None:
        self.perf.clear()
    
    async def _get_http_client(self) -> httpx.AsyncClient:
        """Get or create async HTTP client."""
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=WORKER_HEALTH_TIMEOUT)
        return self._http_client
    
    async def fetch_worker_state(self, worker_url: str) -> Optional[WorkerState]:
        """
        Fetch current state from a single worker.
        
        Args:
            worker_url: Base URL of worker service
        
        Returns:
            WorkerState or None if worker is unreachable
        """
        try:
            client = await self._get_http_client()
            response = await client.get(f"{worker_url}/status")
            response.raise_for_status()
            
            state_data = response.json()
            return WorkerState(**state_data)
        
        except Exception as e:
            print(f"[WARNING] Failed to fetch state from {worker_url}: {e}")
            return None
    
    async def fetch_all_worker_states(
        self,
        use_cache: bool = True
    ) -> List[WorkerState]:
        """
        Fetch current state from all registered workers.
        
        Args:
            use_cache: Whether to use cached states (if fresh)
        
        Returns:
            List of WorkerState objects for healthy workers
        """
        states = []
        now = datetime.now(timezone.utc)
        
        # Fetch states concurrently
        tasks = []
        for worker_url in self.worker_urls:
            # Check cache first
            if use_cache and worker_url in self._state_cache:
                cached_state, cached_at = self._state_cache[worker_url]
                age = (now - cached_at).total_seconds()
                
                if age < WORKER_STATE_CACHE_TTL:
                    states.append(cached_state)
                    continue
            
            # Cache miss or expired - fetch fresh state
            tasks.append(self.fetch_worker_state(worker_url))
        
        # Wait for all fetches to complete
        if tasks:
            fetched_states = await asyncio.gather(*tasks, return_exceptions=True)
            
            # Track which workers we attempted to fetch
            fetch_index = 0
            for worker_url in self.worker_urls:
                # Skip workers that were served from cache
                if use_cache and worker_url in self._state_cache:
                    cached_state, cached_at = self._state_cache[worker_url]
                    age = (now - cached_at).total_seconds()
                    if age < WORKER_STATE_CACHE_TTL:
                        continue
                
                # Process fetched result
                if fetch_index < len(fetched_states):
                    state = fetched_states[fetch_index]
                    fetch_index += 1
                    
                    if isinstance(state, WorkerState):
                        # Update worker_id to URL mapping (duplicates are rejected)
                        if not self.bind_worker_id(state.worker_id, worker_url):
                            continue
                        # Update cache with fresh state
                        self._state_cache[worker_url] = (state, now)
                        states.append(state)
                    else:
                        # Remove failed worker from cache
                        if worker_url in self._state_cache:
                            del self._state_cache[worker_url]
                            print(f"[CACHE] Invalidated cache for failed worker: {worker_url}")
        
        return states
    
    def get_worker_url_by_id(self, worker_id: str) -> Optional[str]:
        """
        Get worker URL from worker ID using the registry's discovered mapping.
        
        Args:
            worker_id: Worker identifier (e.g., "worker-1", "worker-2")
        
        Returns:
            Worker URL or None if worker_id not found in registry
        """
        return self._worker_id_to_url.get(worker_id)
    
    async def check_worker_health(self, worker_url: str) -> bool:
        """
        Check if a worker is healthy.
        
        Args:
            worker_url: Base URL of worker service
        
        Returns:
            True if worker responds to /health endpoint
        """
        try:
            client = await self._get_http_client()
            response = await client.get(f"{worker_url}/health", timeout=2.0)
            return response.status_code == 200
        except Exception:
            return False
    
    async def get_healthy_workers(self) -> List[str]:
        """
        Get list of healthy worker URLs.
        
        Returns:
            List of worker URLs that pass health check
        """
        health_checks = [
            self.check_worker_health(url) for url in self.worker_urls
        ]
        results = await asyncio.gather(*health_checks)
        
        return [
            url for url, is_healthy in zip(self.worker_urls, results)
            if is_healthy
        ]
    
    def register_worker(self, worker_url: str) -> None:
        """
        Register a new worker dynamically.
        
        Args:
            worker_url: Base URL of worker service
        """
        if worker_url not in self.worker_urls:
            self.worker_urls.append(worker_url)
            print(f"[OK] Registered worker: {worker_url}")
    
    def unregister_worker(self, worker_url: str) -> None:
        """
        Remove a worker from the registry.
        
        Args:
            worker_url: Base URL of worker service
        """
        if worker_url in self.worker_urls:
            self.worker_urls.remove(worker_url)
            if worker_url in self._state_cache:
                del self._state_cache[worker_url]
            print(f"[INFO] Unregistered worker: {worker_url}")
    
    def clear_cache(self) -> None:
        """Clear all cached worker states."""
        self._state_cache.clear()
    
    async def close(self) -> None:
        """Close HTTP client resources."""
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None
    
    def __len__(self) -> int:
        """Get number of registered workers."""
        return len(self.worker_urls)
    
    def __repr__(self) -> str:
        """String representation for debugging."""
        return f"WorkerRegistry(workers={len(self.worker_urls)}, urls={self.worker_urls})"


# ============================================================================
# Global Registry Instance
# ============================================================================

# Singleton instance for use across scheduler modules
_global_registry: Optional[WorkerRegistry] = None


def get_worker_registry() -> WorkerRegistry:
    """
    Get global worker registry instance.
    
    Creates instance on first call using WORKER_URLS environment variable.
    
    Returns:
        WorkerRegistry singleton
    """
    global _global_registry
    if _global_registry is None:
        _global_registry = WorkerRegistry()
    return _global_registry


# ============================================================================
# Testing and Diagnostics
# ============================================================================

async def test_registry():
    """Test worker registry functionality."""
    print("Testing WorkerRegistry...")
    
    # Create registry with mock workers
    registry = WorkerRegistry([
        "http://localhost:8001",
        "http://localhost:8002",
    ])
    
    print(f"\n{registry}")
    
    print("\n🔍 Checking worker health...")
    healthy_workers = await registry.get_healthy_workers()
    print(f"Healthy workers: {healthy_workers}")
    
    print("\n[INFO] Fetching worker states...")
    states = await registry.fetch_all_worker_states(use_cache=False)
    
    if states:
        for state in states:
            print(f"  - {state.worker_id}: {state.active_jobs} jobs, {state.queue_cost_ms}ms queue")
    else:
        print("  No workers available (expected if workers not running)")
    
    print("\n[OK] Registry test complete!")
    await registry.close()


if __name__ == "__main__":
    asyncio.run(test_registry())
