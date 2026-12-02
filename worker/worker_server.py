"""Worker execution service for Docker-based code execution.

This service:
1. Receives execution requests from scheduler
2. Manages job queue and worker state
3. Executes code in isolated Docker containers
4. Reports results back to scheduler/database
"""

import os
import uuid
import tempfile
import time

# Pin cores / size BLAS pools before anything imports NumPy.
from worker.chunk_executor import apply_cpu_limits
KERNEL_THREADS, CPU_LIMIT_LABELS = apply_cpu_limits()

from fastapi import FastAPI, HTTPException, BackgroundTasks, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
import uvicorn
from datetime import datetime, timezone
from typing import Dict
from contextlib import asynccontextmanager
from dotenv import load_dotenv
import asyncio
import json

from common import wire

from typing import Optional
from worker.worker_state import WorkerState
from worker.chunk_executor import FaultState, SharedCache, calibrate, run_with_slowdown
from common.constants import MAX_CONCURRENT_JOBS
from common.models import (
    ExecutionRequest,
    ExecutionResult,
    WorkerState as WorkerStateModel,
    HealthResponse,
    Language,
    ChunkRequest,
    ChunkResult,
    FaultRequest,
)

load_dotenv()

# ============================================================================
# Worker State Management
# ============================================================================

WORKER_ID = os.getenv("WORKER_ID", f"worker-{uuid.uuid4().hex[:8]}")
ENABLE_RESOURCE_MONITORING = os.getenv("ENABLE_RESOURCE_MONITORING", "true").lower() == "true"

# Initialize worker state
worker_state = WorkerState(
    worker_id=WORKER_ID,
    enable_resource_monitoring=ENABLE_RESOURCE_MONITORING
)

# Arbitrary user-code execution (/execute). Must be disabled on any public host;
# chunk execution (/execute_chunk) never needs Docker.
ENABLE_CODE_EXEC = os.getenv("ENABLE_CODE_EXEC", "true").lower() == "true"
CAPS_TOKEN = os.getenv("CAPS_TOKEN", "")
python_runner = cpp_runner = None
if ENABLE_CODE_EXEC:
    try:
        from worker.container_runner import ContainerRunner, CppContainerRunner
        python_runner = ContainerRunner()
        cpp_runner = CppContainerRunner()
    except Exception as e:  # Docker not installed / daemon not running
        ENABLE_CODE_EXEC = False
        print(f"[WARN] Code execution disabled (Docker unavailable): {e}")

# Heterogeneous parallel chunk execution state
fault_state = FaultState()
shared_cache = SharedCache()
chunk_lock = asyncio.Lock()  # one kernel at a time: the worker is one device
DEVICE_INFO = {"device": "cpu", "device_name": None}

# Bounded concurrency: allow up to MAX_CONCURRENT_JOBS jobs to execute at once
# (replaces the previous single global lock that serialized all execution).
execution_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)

# Job results storage (in-memory, should be replaced with DB/Redis in production)
job_results: Dict[str, ExecutionResult] = {}

print(f"[WORKER] Worker initialized: {WORKER_ID}")
print(f"[MONITOR] Resource monitoring: {'enabled' if ENABLE_RESOURCE_MONITORING else 'disabled'}")


# ============================================================================
# Lifespan Management
# ============================================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifespan with async context manager."""
    # Startup
    print(f"[STARTUP] Worker {WORKER_ID} starting up...")
    worker_state.mark_healthy()
    worker_state.update_heartbeat()
    await asyncio.to_thread(init_parallel)
    
    yield
    
    # Shutdown
    print(f"[SHUTDOWN] Worker {WORKER_ID} shutting down...")
    worker_state.mark_unhealthy()


app = FastAPI(
    title="CAPS Worker Service",
    description="Isolated code execution worker with Docker containers",
    version="1.0.0",
    lifespan=lifespan
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================================================================
# Execution Logic
# ============================================================================

async def execute_job(request: ExecutionRequest):
    """
    Execute a job with locking to prevent concurrent executions.
    
    This function runs asynchronously and ensures only one job executes at a time.
    """
    job_id = request.job_id
    estimated_cost_ms = request.estimated_cost_ms
    
    # Bounded concurrency (up to MAX_CONCURRENT_JOBS run in parallel)
    async with execution_semaphore:
        try:
            print(f"[EXEC] Executing job {job_id} ({request.language.value})")

            # Start execution
            start_time = time.time()

            # Select appropriate runner. run_code() is a blocking Docker SDK call,
            # so offload it to a worker thread to avoid blocking the event loop and
            # to let concurrent jobs actually run in parallel.
            if request.language == Language.PYTHON:
                output, runtime = await asyncio.to_thread(python_runner.run_code, request.code)
            elif request.language == Language.CPP:
                output, runtime = await asyncio.to_thread(cpp_runner.run_code, request.code)
            else:
                raise ValueError(f"Unsupported language: {request.language}")
            
            actual_runtime_ms = runtime * 1000  # Convert to ms
            
            # Check if execution succeeded
            success = not output.startswith("Error:")
            error = output if not success else None
            
            # Create result
            result = ExecutionResult(
                job_id=job_id,
                success=success,
                output=output if success else "",
                error=error,
                actual_runtime_ms=actual_runtime_ms,
                exit_code=0 if success else 1,
                worker_id=WORKER_ID,
                completed_at=datetime.now(timezone.utc)
            )
            
            # Store result
            job_results[job_id] = result
            
            print(f"[SUCCESS] Job {job_id} completed in {actual_runtime_ms:.2f}ms")
            
        except Exception as e:
            print(f"[ERROR] Job {job_id} failed: {e}")
            
            # Store error result
            result = ExecutionResult(
                job_id=job_id,
                success=False,
                output="",
                error=str(e),
                actual_runtime_ms=0.0,
                exit_code=1,
                worker_id=WORKER_ID,
                completed_at=datetime.now(timezone.utc)
            )
            job_results[job_id] = result
        
        finally:
            # Decrement queue cost (this also decrements active jobs)
            worker_state.decrement_queue_cost(estimated_cost_ms)
            worker_state.update_heartbeat()


# ============================================================================
# API Endpoints
# ============================================================================

NETEM_SPEC = os.getenv("NETEM", "").strip()  # set by docker/worker-entrypoint.sh (Patch 6)


def _code_version() -> str:
    """CAPS commit this worker runs: CAPS_VERSION env, else `git rev-parse`, else 'unknown'."""
    if os.getenv("CAPS_VERSION"):
        return os.environ["CAPS_VERSION"]
    try:
        import subprocess
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root, capture_output=True,
                             text=True, timeout=5)
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


CAPS_VERSION = _code_version()


def _throttle_label() -> Optional[str]:
    labels = CPU_LIMIT_LABELS + ([f"emulated WAN: {NETEM_SPEC}"] if NETEM_SPEC else []) + fault_state.label()
    return "; ".join(labels) if labels else None


def _refresh_parallel_info() -> None:
    worker_state.set_parallel_info(throttle=_throttle_label())


def init_parallel() -> None:
    """Detect the device (never configured) and calibrate capacity."""
    from workloads import detect_device

    DEVICE_INFO.update(detect_device())
    capacities = {}
    if os.getenv("SKIP_CALIBRATION", "").lower() != "true":
        capacities = calibrate(DEVICE_INFO["device"], KERNEL_THREADS, fault_state.slowdown)
    worker_state.set_parallel_info(
        device=DEVICE_INFO["device"],
        device_name=DEVICE_INFO["device_name"],
        capacity_ops_s=capacities.get("monte_carlo"),
        capacities=capacities or None,
        kernel_threads=KERNEL_THREADS,
        version=CAPS_VERSION,
        throttle=_throttle_label(),
    )
    caps = ", ".join(f"{k}={v:.3g} ops/s" for k, v in capacities.items()) or "skipped"
    print(f"[CALIBRATE] {WORKER_ID}: device={DEVICE_INFO['device']} ({DEVICE_INFO['device_name']}), "
          f"threads={KERNEL_THREADS}, capacity: {caps}, throttle: {_throttle_label()}")


def _check_token(token: Optional[str]) -> None:
    if CAPS_TOKEN and token != CAPS_TOKEN:
        raise HTTPException(status_code=401, detail="invalid or missing X-CAPS-Token")


@app.post("/execute_chunk")
async def execute_chunk(raw: Request, x_caps_token: Optional[str] = Header(None)):
    """Run one chunk of a registered workload in-process and return its partial result.

    Accepts JSON or the binary CAPS frame (common/wire.py) and answers in the
    same encoding the request used.
    """
    _check_token(x_caps_token)
    binary = raw.headers.get("content-type", "").startswith(wire.CONTENT_TYPE)
    try:
        body = await raw.body()
        payload = wire.unpack(body) if binary else json.loads(body)
        request = ChunkRequest(**payload)
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"invalid chunk request: {e}")
    if fault_state.latency_ms > 0:
        await asyncio.sleep(fault_state.latency_ms / 1000.0)
    if fault_state.take_failure():
        raise HTTPException(status_code=503, detail="worker down (injected fault)")

    from workloads import get_workload
    try:
        workload = get_workload(request.workload)
    except KeyError as e:
        raise HTTPException(status_code=400, detail=str(e))

    shared = shared_cache.put(request.shared) if request.shared else None
    needed_key = request.params.get("shared_key")
    if shared is None and needed_key is not None:
        shared = shared_cache.get(needed_key)
        if shared is None:
            raise HTTPException(status_code=409, detail="shared_missing")

    device = DEVICE_INFO["device"]
    worker_state.increment_queue_cost(0.0)
    try:
        async with chunk_lock:
            t_start = time.perf_counter()
            kernel = asyncio.ensure_future(asyncio.to_thread(
                run_with_slowdown,
                lambda: workload.run_chunk(request.params, device, KERNEL_THREADS, shared),
                lambda: fault_state.slowdown,
                lambda: fault_state.slowdown_since,
            ))
            # An injected crash fails the request at once (like a dropped connection)
            # instead of when the abandoned kernel eventually finishes.
            while not kernel.done():
                await asyncio.wait({kernel}, timeout=0.02)
                if not kernel.done() and fault_state.crashed_during(t_start):
                    raise HTTPException(status_code=503, detail="worker failed during chunk (injected fault); work lost")
            partial, compute_ms = kernel.result()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"chunk failed: {e}")
    finally:
        worker_state.decrement_queue_cost(0.0)
        worker_state.update_heartbeat()
    if fault_state.crashed_during(t_start):
        raise HTTPException(status_code=503, detail="worker failed during chunk (injected fault); work lost")

    result = ChunkResult(
        job_id=request.job_id, chunk_id=request.chunk_id, worker_id=WORKER_ID,
        partial=partial, compute_ms=compute_ms, ops=float(partial.get("ops", 0)),
        device=device, throttle=_throttle_label(),
    ).model_dump()
    if binary:
        return Response(content=wire.pack(result), media_type=wire.CONTENT_TYPE)
    return JSONResponse(content=wire.to_jsonable(result))


@app.post("/ping")
async def ping_payload(request: Request, x_caps_token: Optional[str] = Header(None)):
    """Bandwidth probe: receives a payload and reports its size (token-protected, Patch 3/7)."""
    _check_token(x_caps_token)
    body = await request.body()
    if fault_state.latency_ms > 0:
        await asyncio.sleep(fault_state.latency_ms / 1000.0)
    if fault_state.is_down():
        raise HTTPException(status_code=503, detail="worker down (injected fault)")
    return {"worker_id": WORKER_ID, "bytes": len(body), "t": time.time()}


@app.get("/ping")
async def ping():
    """Round-trip probe used by the coordinator to measure latency (includes injected latency)."""
    if fault_state.latency_ms > 0:
        await asyncio.sleep(fault_state.latency_ms / 1000.0)
    if fault_state.is_down():
        raise HTTPException(status_code=503, detail="worker down (injected fault)")
    return {"worker_id": WORKER_ID, "t": time.time()}


@app.post("/admin/fault")
async def inject_fault(fault: FaultRequest, x_caps_token: Optional[str] = Header(None)):
    """Change slowdown / latency / downtime mid-run (experiment E8). Reported in `throttle`."""
    _check_token(x_caps_token)
    if fault.reset:
        fault_state.reset()
    if fault.slowdown is not None:
        fault_state.set_slowdown(fault.slowdown)
    if fault.latency_ms is not None:
        fault_state.latency_ms = fault.latency_ms
    if fault.down_for_s is not None:
        fault_state.set_down(fault.down_for_s)
    if fault.fail_next is not None:
        fault_state.fail_next = fault.fail_next
    _refresh_parallel_info()
    return {"worker_id": WORKER_ID, "throttle": _throttle_label(),
            "slowdown": fault_state.slowdown, "latency_ms": fault_state.latency_ms,
            "down_for_s": max(0.0, fault_state.down_until - time.time())}


@app.post("/execute")
async def execute_code(
    request: ExecutionRequest,
    background_tasks: BackgroundTasks
):
    """
    Execute code in Docker container.
    
    This endpoint:
    1. Accepts job from scheduler
    2. Increments queue cost immediately
    3. Executes job in background
    4. Returns job_id for status polling
    """
    if not ENABLE_CODE_EXEC:
        raise HTTPException(status_code=403, detail="Code execution disabled on this worker (ENABLE_CODE_EXEC=false)")
    try:
        # Increment queue cost immediately
        worker_state.increment_queue_cost(request.estimated_cost_ms)
        
        print(f"[QUEUE] Received job {request.job_id} (estimated: {request.estimated_cost_ms}ms)")
        
        # Schedule background execution
        background_tasks.add_task(execute_job, request)
        
        return {
            "job_id": request.job_id,
            "status": "queued",
            "worker_id": WORKER_ID,
            "message": "Job accepted and queued for execution"
        }
    
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/status")
async def get_status():
    """
    Get current worker state.
    
    Called by scheduler to make routing decisions.
    """
    _refresh_parallel_info()  # down-time countdown in `throttle`
    state = worker_state.get_state()
    return state.model_dump()


@app.get("/job/{job_id}")
async def get_job_result(job_id: str):
    """
    Get execution result for a specific job.
    
    Args:
        job_id: Job identifier
    
    Returns:
        ExecutionResult if job is complete, or status if still running
    """
    if job_id in job_results:
        return job_results[job_id].model_dump()
    
    # Job not found in results - might still be running
    current_state = worker_state.get_state()
    
    if current_state.active_jobs > 0:
        return {
            "job_id": job_id,
            "status": "running",
            "message": "Job is currently executing"
        }
    
    raise HTTPException(status_code=404, detail=f"Job {job_id} not found")


@app.get("/health")
async def health_check():
    """
    Health check endpoint for load balancers and orchestrators.
    """
    state = worker_state.get_state()
    
    return HealthResponse(
        status="healthy" if state.is_healthy else "unhealthy",
        service=f"Worker ({WORKER_ID})",
        timestamp=datetime.now(timezone.utc),
        details={
            "worker_id": WORKER_ID,
            "queue_cost_ms": state.queue_cost_ms,
            "active_jobs": state.active_jobs,
            "cpu_util": state.cpu_util,
            "mem_util": state.mem_util
        }
    )


# ============================================================================
# Entry Point
# ============================================================================

if __name__ == "__main__":
    port = int(os.getenv("WORKER_PORT", 8001))
    host = os.getenv("WORKER_HOST", "0.0.0.0")
    
    print(f"[START] Starting worker on {host}:{port}")
    
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="info"
    )
