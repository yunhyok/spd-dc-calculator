"""CUDA V-cycle for oversized copper sheets. The outer CG and verification stay in float64."""

import numpy as np
from scipy.sparse.linalg import LinearOperator

from .network import superlu

# Only the preconditioner is single precision. The kernels use the CUDA runtime already
# shipped with cuDSS. Row absolute sums allow signed FEM edges in the Jacobi sweeps.
SOURCE = """
extern "C" __global__ void sweep(int n, const int *row, const int *col, const float *a,
                  const float *x, const float *b, float *diag, float *dest, int mode, float w, int wide) {
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    if (i >= n) return;
    float t = 0;
    if (mode == 0) {
        for (int j = row[i]; j < row[i+1]; ++j) t += fabsf(wide ? (float)((const double *)a)[j] : a[j]);
        diag[i] = 1.0f / t;
        return;
    }
    if (mode == 1) {
        dest[i] = w * diag[i] * b[i];
        return;
    }
    for (int j = row[i]; j < row[i+1]; ++j) t += (wide ? (float)((const double *)a)[j] : a[j]) * x[col[j]];
    if (mode == 2) dest[i] = x[i] + w * diag[i] * (b[i] - t);
    if (mode == 3) dest[i] = b[i] - t;
    if (mode == 4) dest[i] = t;
    if (mode == 5) dest[i] += t;
}

// Device-resident PCG. Only the preconditioned residual z and V-cycle are float.
extern "C" __global__ void pcg(int n, const int *row, const int *col, const double *a,
               double *x, double *r, double *p, double *q, float *z, double *partial,
               int mode, double alpha) {
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    double v = 0.0;
    if (i < n) {
        if (mode == 0) {
            x[i] = p[i] = 0.0;
            z[i] = (float) r[i];
        } else if (mode == 1) {
            v = r[i] * z[i];
        } else if (mode == 2) {
            p[i] = z[i] + alpha * p[i];
        } else if (mode == 3) {
            double t = 0.0;
            for (int j = row[i]; j < row[i+1]; ++j) t += a[j] * p[col[j]];
            q[i] = t;
            v = t * p[i];
        } else {
            x[i] += alpha * p[i];
            double t = r[i] - alpha * q[i];
            r[i] = t;
            z[i] = (float) t;
            v = t * t;
        }
    }
    if (mode == 0 || mode == 2) return;
    __shared__ double sums[8];
    int lane = threadIdx.x % 32;
    for (int d = 16; d > 0; d /= 2) v += __shfl_down_sync(0xffffffff, v, d);
    if (!lane) sums[threadIdx.x / 32] = v;
    __syncthreads();
    if (!threadIdx.x) {
        double sum = 0;
        for (int t = 0; t < 8; ++t) sum += sums[t];
        partial[blockIdx.x] = sum;
    }
}
"""


def _call(function, *args):
    code, *results = function(*args)
    if int(code):
        raise RuntimeError(f"{function.__name__} ({code})")
    return results[0] if results else None


def _storage(levels):
    """Bytes for the FP32 V-cycle alone and with FP64 CG on the device."""
    base = 8 * levels[-1].A.shape[0]
    for level in levels[:-1]:
        base += 20 * level.A.shape[0]
        for matrix in (level.A, level.R, level.P):
            base += 4 * (matrix.shape[0] + 1) + 8 * matrix.nnz
    fine = levels[0].A
    n = fine.shape[0]
    return base, base + 4 * fine.nnz + 24 * n + 8 * ((n + 255) // 256)


def cycle(levels, stack, log):
    """Load the hierarchy once in the calling thread, releasing even partial allocations on exit."""
    from cuda import core
    from cuda.bindings import driver

    gpu = core.Device(0)
    gpu.set_current()
    stream = gpu.default_stream
    budget = int(0.9 * _call(driver.cuMemGetInfo))
    minimum, full = _storage(levels)
    if minimum > budget:
        raise MemoryError("GPU 여유 메모리 부족")
    resident = full <= budget
    size = 0
    module = core.Program(SOURCE, "c++", core.ProgramOptions(arch=f"sm_{gpu.arch}")).compile("cubin")
    kernel = module.get_kernel("sweep")

    def allocate(length, data=None):
        nonlocal size
        nbytes = length * 4 if data is None else data.nbytes
        size += nbytes
        if size > budget:
            raise MemoryError("GPU 여유 메모리 부족")
        p = _call(driver.cuMemAlloc, nbytes)
        stack.callback(driver.cuMemFree, p)
        if data is not None:
            _call(driver.cuMemcpyHtoD, p, data.ctypes.data, nbytes)
        return np.uint64(int(p))

    def upload(matrix, wide=False):
        a = matrix.tocsr()
        if max(a.nnz, *a.shape) >= 2**31:
            raise OverflowError("GPU CSR 크기 초과")
        return (
            np.int32(a.shape[0]),
            allocate(0, np.ascontiguousarray(a.indptr, dtype=np.int32)),
            allocate(0, np.ascontiguousarray(a.indices, dtype=np.int32)),
            allocate(0, np.ascontiguousarray(a.data, dtype=np.float64 if wide else np.float32)),
        )

    def run(matrix, x, b, diag, out, mode, weight=0.0):
        config = core.LaunchConfig(grid=(int(matrix[0]) + 127) // 128, block=128)
        core.launch(
            stream,
            config,
            kernel,
            *matrix,
            x,
            b,
            diag,
            out,
            np.int32(mode),
            np.float32(weight),
            np.int32(resident and matrix is layers[0][0]),
        )

    layers = []
    for level in levels[:-1]:
        a = upload(level.A, resident and not layers)
        restrict, prolong = map(upload, (level.R, level.P))
        n = level.A.shape[0]
        # Between V-cycles the two FP32 buffers on the fine grid can hold the FP64 product Ap.
        x = allocate(2 * n)
        y = np.uint64(int(x) + n * 4)
        b, diag, z = [allocate(n) for _ in range(3)]
        layers.append((a, restrict, prolong, x, b, diag, y, z))
        run(a, x, b, diag, z, 0)
    factor = superlu(levels[-1].A)
    last = np.empty(levels[-1].A.shape[0], dtype=np.float32)
    rhs, solution = allocate(len(last)), allocate(len(last))
    stream.sync()
    log(
        f"GPU 다중격자 · 예상 할당 {(full if resident else minimum) / 2**30:.2f} GiB · CPU 배정밀도 검증"
    )

    def descend(i, b):
        if i == len(layers):
            stream.sync()
            _call(driver.cuMemcpyDtoH, last.ctypes.data, int(b), last.nbytes)
            v = factor.solve(last.astype(float)).astype(np.float32)
            _call(driver.cuMemcpyHtoD, int(solution), v.ctypes.data, v.nbytes)
            return solution
        a, restrict, prolong, x, _, diag, y, z = layers[i]
        # Forward and reverse weights form a symmetric two-step smoother.
        run(a, x, b, diag, x, 1, 1.2)
        run(a, x, b, diag, y, 2, 2.3)
        run(a, y, b, diag, z, 3)
        coarse = layers[i + 1][4] if i + 1 < len(layers) else rhs
        run(restrict, z, b, diag, coarse, 4)
        correction = descend(i + 1, coarse)
        run(prolong, correction, b, diag, y, 5)
        run(a, y, b, diag, x, 2, 2.3)
        run(a, x, b, diag, y, 2, 1.2)
        return y

    def apply(residual):
        host = np.ascontiguousarray(residual, dtype=np.float32)
        b = layers[0][4]
        _call(driver.cuMemcpyHtoD, int(b), host.ctypes.data, host.nbytes)
        x = descend(0, b)
        stream.sync()
        _call(driver.cuMemcpyDtoH, host.ctypes.data, int(x), host.nbytes)
        return host.astype(float)

    if not resident:
        log("GPU 다중격자 · CPU 배정밀도 CG")
        return LinearOperator(levels[0].A.shape, apply, dtype=float), None

    vectors = []

    def pcg(rhs, rtol, maxiter, monitor):
        rhs = np.ascontiguousarray(rhs, dtype=np.float64)
        n = rhs.size
        partial = np.empty((n + 255) // 256, dtype=np.float64)
        if not vectors:
            # A later call, for what an earlier one left of the residual, uses the same vectors.
            vectors.extend(allocate(2 * length) for length in (len(partial), n, n, n))
            log(f"GPU 배정밀도 PCG · 할당 {size / 2**30:.2f} GiB")
        out, x, r, p = vectors
        _call(driver.cuMemcpyHtoD, int(r), rhs.ctypes.data, rhs.nbytes)
        config = core.LaunchConfig(grid=partial.size, block=256)
        kernel = module.get_kernel("pcg")
        a, _, _, q, b, *_ = layers[0]

        def step(op, z, alpha=0.0):
            core.launch(stream, config, kernel, *a, x, r, p, q, z, out, np.int32(op), np.float64(alpha))
            if op in (0, 2):
                return
            stream.sync()
            _call(driver.cuMemcpyDtoH, partial.ctypes.data, int(out), partial.nbytes)
            total = partial.sum()
            if not np.isfinite(total) or total < 0 or (op != 4 and total == 0):
                raise ArithmeticError("GPU PCG 내적 범위 초과")
            return total

        norm = np.linalg.norm(rhs)
        if norm == 0:
            return np.zeros_like(rhs), 0
        step(0, b)
        old = None
        for _ in range(maxiter):
            z = descend(0, b)
            rho = step(1, z)
            step(2, z, rho / old if old is not None else 0.0)
            alpha = rho / step(3, z)
            relative = np.sqrt(step(4, b, alpha)) / norm
            monitor(relative)
            if relative <= rtol:
                result = np.empty_like(rhs)
                _call(driver.cuMemcpyDtoH, result.ctypes.data, int(x), result.nbytes)
                return result, 0
            old = rho
        return None, maxiter

    return None, pcg
